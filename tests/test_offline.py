import json
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import Element

from plex_attribution import PROJECT_CREDIT
from plex_auto import TOP, labels_for
from plex_auto_collections import _credit_new_collection, _sorted_order
from plex_csfd_config import approved_media_root, load_settings
from plex_poster_native import bulk_scope, bulk_thumb, bulk_usable_dimensions
import plex_poster_renderer
from plex_poster_renderer import _commands
from plex_tv_collections import sync_tv_collections


class SettingsTests(unittest.TestCase):
    def load(self, records):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            path.write_text(json.dumps({'libraries': records}), encoding='utf-8')
            return load_settings(path)

    def test_explicit_scoped_library(self):
        sections = self.load([{'id': '123', 'name': 'Example library', 'type': 'show',
                               'media_roots': ['/samples/series']}])
        self.assertEqual(sections['123']['media_roots'], ('/samples/series',))
        self.assertEqual(sections['123']['type'], 'show')

    def test_duplicate_libraries_are_rejected(self):
        example = {'id': '123', 'name': 'Example library', 'type': 'movie'}
        with self.assertRaises(ValueError):
            self.load([example, example])

    def test_config_and_mount_traversal_are_rejected(self):
        for path in ('/', '/config', '/config/media', 'relative', '/example/../config'):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    approved_media_root(path)


class PosterTests(unittest.TestCase):
    def test_episode_requires_an_exact_match(self):
        row = {'key': '234', 'section': '123', 'type': 'episode', 'score': 73}
        with self.assertRaises(ValueError):
            bulk_scope(row, True)
        row['verified_match'] = True
        self.assertEqual(bulk_scope(row, True), ('234', '123', 'episode', 73))

    def test_wide_episode_artwork_is_accepted(self):
        bulk_usable_dimensions('episode', 1600, 900)
        bulk_usable_dimensions('episode', 400, 225)
        with self.assertRaises(ValueError):
            bulk_usable_dimensions('movie', 1600, 900)

    def test_badge_placement_preserves_single_frame(self):
        command = _commands('a' * 64, '/config/test-stage', 'jpg', 1000, 1500, 448, 100)
        graph = command[command.index('-filter_complex') + 1]
        self.assertIn('overlay=x=33:y=33:', graph)
        self.assertEqual(command[command.index('-frames:v') + 1], '1')
        self.assertEqual(command[-1], 'pipe:1')

    def test_badge_is_rendered_into_top_left_corner(self):
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            self.skipTest('ffmpeg is required for an actual synthetic badge render')
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow is required for synthetic artwork')

        input_jpeg = BytesIO()
        Image.new('RGB', (400, 600), 'black').save(input_jpeg, format='JPEG')
        with TemporaryDirectory() as directory:
            config = Path(directory)
            Image.new('RGBA', (448, 100), 'red').save(config / '873.png')
            actual_run = subprocess.run

            def use_local_ffmpeg(command, **kwargs):
                args = command[command.index(plex_poster_renderer.TRANSCODER) + 1:]
                args = [str(config / arg.removeprefix('/config/')) if arg.startswith('/config/') else arg
                        for arg in args]
                return actual_run([ffmpeg, *args], **kwargs)

            with (patch.object(plex_poster_renderer, 'SPRITES', config),
                  patch.object(plex_poster_renderer, '_mounted_config', return_value=('synthetic', config)),
                  patch.object(plex_poster_renderer.subprocess, 'run', side_effect=use_local_ffmpeg)):
                rendered = plex_poster_renderer.render(input_jpeg.getvalue(), 'movie', 400, 600, 87.3, config)
        with Image.open(BytesIO(rendered)) as output:
            self.assertEqual(output.size, (400, 600))
            self.assertGreater(output.getpixel((40, 25))[0], 200)
            self.assertLess(max(output.getpixel((350, 520))), 10)

    def test_poster_requires_a_local_thumb_for_the_same_plex_id(self):
        self.assertEqual(bulk_thumb('9', '/library/metadata/9/thumb/123'), '/library/metadata/9/thumb/123')
        with self.assertRaises(ValueError):
            bulk_thumb('9', '/library/metadata/8/thumb/123')


class CollectionCreditTests(unittest.TestCase):
    def test_film_ranking_orders_scores_and_preserves_a_manual_member(self):
        films = {'7': Element('Video', title='Lower', summary='ČSFD: 79 %'),
                 '8': Element('Video', title='Manual'),
                 '9': Element('Video', title='Higher', summary='ČSFD: 80 %')}
        self.assertEqual(_sorted_order(['7', '8', '9'], films), (['9', '8', '7'], {'7', '9'}))
        self.assertNotIn(TOP, labels_for(79))
        self.assertIn(TOP, labels_for(80))

    def test_series_and_episode_rankings_are_separate_and_keep_decimals(self):
        shows = Element('MediaContainer')
        shows.append(Element('Directory', key='2', type='show'))
        rows = [
            {'key': '7', 'section': '2', 'type': 'show', 'title': 'Seriál', 'score': 95},
            {'key': '8', 'section': '2', 'type': 'episode', 'title': 'První', 'score_text': '79,9'},
            {'key': '9', 'section': '2', 'type': 'episode', 'title': 'Druhý', 'score_text': '80,1'},
        ]
        nodes = [Element('Directory', ratingKey='7', type='show', title='Seriál', summary='ČSFD: 95 %'),
                 Element('Video', ratingKey='8', type='episode', title='První', summary='ČSFD: 79,9 %'),
                 Element('Video', ratingKey='9', type='episode', title='Druhý', summary='ČSFD: 80,1 %')]
        api = Mock(return_value=shows)
        with (patch('plex_tv_collections._pages', side_effect=[[nodes[0]], nodes[1:]]),
              patch('plex_tv_collections.tv_smart', return_value={}),
              patch('plex_tv_collections.tv_rank', return_value={'order_verified': True}) as rank):
            result = sync_tv_collections(api, rows, include_episodes=True)
        self.assertEqual([entry['type'] for entry in result], ['show', 'episode'])
        self.assertEqual([call.args[2:4] for call in rank.call_args_list],
                         [('show', ['7']), ('episode', ['9', '8'])])

    def test_credit_preserves_existing_summary(self):
        api = Mock()
        _credit_new_collection(api, '123', '234', Element('Directory', summary='Existing description'))
        api.assert_not_called()

        _credit_new_collection(api, '123', '234', Element('Directory'))
        api.assert_called_once()
        request = urlsplit(api.call_args.args[0])
        self.assertEqual(request.path, '/library/sections/123/all')
        self.assertEqual(parse_qs(request.query), {
            'type': ['18'], 'id': ['234'], 'summary.value': [PROJECT_CREDIT], 'summary.locked': ['1'],
        })
        self.assertEqual(api.call_args.kwargs, {'method': 'PUT'})


if __name__ == '__main__':
    unittest.main()
