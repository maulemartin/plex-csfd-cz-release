import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import Element

from plex_attribution import PROJECT_CREDIT
from plex_auto_collections import _credit_new_collection
from plex_csfd_config import approved_media_root, load_settings
from plex_poster_native import bulk_scope, bulk_usable_dimensions
from plex_poster_renderer import _commands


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


class CollectionCreditTests(unittest.TestCase):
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
