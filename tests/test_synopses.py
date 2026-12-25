"""Exercise the synopsis policy with synthetic profiles and Plex items."""

from collections import defaultdict
from html import escape
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from xml.etree.ElementTree import Element, SubElement

from collect_csfd_tv import collect
from csfd_plot_local import primary_plot, selected_synopsis
from csfd_score import PublicIndex, verify_movie
from csfd_tv import TvIndex
import plex_all_videos
import plex_auto
from plex_auto import ScoreLookup


CZECH = 'Když se v městečku ztratí pošťák, dívka se rozhodne přijít záhadě na kloub.'
EPISODE_PLOT = 'Než se mistr vrátí domů, žáci připraví na zahradě nové překvapení.'
ENGLISH = 'A woman returns to her village and finds that the postman has been missing for days.'
SLOVAK = 'Keď sa po rokoch vráti do rodnej obce, začne hľadať svojho strateného brata.'
CUSTOM = 'Podzim na venkově.'
BASE = 'https://www.csfd.cz/film/'


def profile(csfd, title, *, kind='Movie', parent=None, plot=CZECH, lang=None, header=None):
    kind_label = {'Movie': 'film', 'TVSeries': 'seriál', 'TVEpisode': 'epizoda'}[kind]
    url = f'{BASE}{parent}/{csfd}/prehled/' if parent else f'{BASE}{csfd}/prehled/'
    recent = escape(json.dumps({'type': 'film', 'id': csfd, 'type_translation': kind_label,
                                'value': title, 'year': 2026}, ensure_ascii=False), quote=True)
    metadata = json.dumps({'@type': kind, 'name': title, 'dateCreated': '2026-01-03'}, ensure_ascii=False)
    language = f' lang="{lang}"' if lang else ''
    body = (f'<section class="body--plots"><div class="plot-full"{language}>'
            f'<p>{plot}<em class="span-more-small">(Testovací zdroj)</em></p></div></section>') if plot else ''
    return (f'<link rel="canonical" href="{url}"><main class="main-movie" data-recent-profile="{recent}">'
            f'<header class="film-header"><h1>{header or title}</h1></header>'
            f'<script type="application/ld+json">{metadata}</script>{body}</main>').encode()


class SynopsisTests(unittest.TestCase):
    def test_exact_czech_replaces_english_or_empty_body_only(self):
        plot = primary_plot(profile('123', 'Zkouška'), '123')
        self.assertEqual(plot['text'], CZECH)
        self.assertEqual(plot['credit'], ['Testovací zdroj'])
        self.assertEqual(selected_synopsis(ENGLISH, plot['text']), CZECH)
        self.assertEqual(selected_synopsis('', plot['text']), CZECH)
        self.assertEqual(selected_synopsis(CUSTOM, plot['text']), CUSTOM)

    def test_missing_english_slovak_and_ambiguous_sources_keep_english(self):
        for plot, lang in [(None, None), (ENGLISH, None), (SLOVAK, None), (CZECH, 'en')]:
            with self.subTest(plot=plot, lang=lang):
                self.assertIsNone(primary_plot(profile('123', 'Zkouška', plot=plot, lang=lang), '123'))
                self.assertEqual(selected_synopsis(ENGLISH, None), ENGLISH)
        html = profile('123', 'Zkouška').replace(
            b'</div></section>', b'</div><div class="plot-full"><p>Ambiguous</p></div></section>')
        self.assertIsNone(primary_plot(html, '123'))
        with self.assertRaises(ValueError):
            primary_plot(profile('123', 'Zkouška'), '124')

    def test_verified_film_can_supply_czech_even_without_score(self):
        record = {'key': '9', 'section': '3', 'title': 'Zkouška', 'year': '2026', 'guid': ['imdb://tt1234567']}
        url = f'{BASE}123/prehled/'
        index = PublicIndex({'tt1234567': '123'}, {}, {'123': ('tt1234567', '')})
        fetch = Mock(return_value=(profile('123', 'Zkouška'), url))
        result = verify_movie(record, {}, index, fetch=fetch, include_synopsis=True)
        self.assertEqual(result['outcome'], 'ověřeno')
        self.assertIsNone(result['score'])
        self.assertEqual(result['synopsis'], CZECH)
        plex = Mock()
        plex.host_call.return_value = fetch.return_value
        lookup = ScoreLookup(plex, True, 0)
        source = {'csfd': '123', 'guid': record['guid'], 'section': '3'}
        self.assertEqual(lookup.rating(record, {}, source, include_synopsis=True), (None, CZECH))
        self.assertEqual(lookup.rating({**record, 'title': 'Other film'}, {}, source, include_synopsis=True),
                         (None, None))

    def test_series_and_episode_require_separate_verified_profiles(self):
        show = {'key': '20', 'section': '3', 'type': 'show', 'title': 'Zkouška',
                'year': '2026', 'guid': ['imdb://tt1234567'], 'credits': {'directors': [], 'cast': []}}
        episode = {'key': '21', 'section': '3', 'type': 'episode', 'title': 'Příjezd',
                   'year': '2026', 'guid': [], 'parentIndex': '1', 'index': '2', 'grandparentRatingKey': '20'}
        root = f'{BASE}123/'
        listing = (f'<link rel="canonical" href="{root}epizody/">'
                   '<main class="main-movie" data-recent-profile=\'{"type":"film","id":"123",'
                   '"type_translation":"seriál"}\'></main>'
                   '<div class="movie-profile--tab-episodes"><table class="updated-box-table"><tr>'
                   f'<a class="film-title-name" href="{root}345/prehled/">Příjezd</a>'
                   '<span class="film-title-info"><span class="info">(S1E2)</span></span>'
                   '</tr></table></div>').encode()
        index = TvIndex({'imdb': {'tt1234567': {'123'}}},
                        {'123': {'imdb': {'tt1234567'}, 'tmdb': set(), 'tvdb': set()}})
        responses = {
            f'{root}prehled/': profile('123', 'Zkouška', kind='TVSeries'),
            f'{root}epizody/': listing,
            f'{root}345/prehled/': profile('345', 'Zkouška - Příjezd', kind='TVEpisode', parent='123',
                                          plot=EPISODE_PLOT, header='Příjezd (S1E2)'),
        }
        shows = {'20': show}
        episodes = defaultdict(list, {'20': [episode]})
        for episode_title, expected in [('Příjezd', EPISODE_PLOT), ('Jiný díl', None)]:
            with self.subTest(episode=episode_title):
                episode['title'] = episode_title
                synopses = {'20': None, '21': None}
                fetch = Mock(side_effect=responses.__getitem__)
                list(collect(shows, episodes, index, fetch=fetch, detail_budget=1,
                             synopses=synopses, synopsis_budget=1))
                self.assertEqual(synopses, {'20': CZECH, '21': expected})
                self.assertEqual(fetch.call_count, 3)

    def test_wide_automation_applies_only_supplied_csfd_synopsis(self):
        node = Element('Directory', type='show', ratingKey='20', title='Zkouška', summary=ENGLISH)
        items = {'20': ('3', 'show', node, ())}
        for source in (None, CZECH):
            with self.subTest(source=source):
                plex = Mock()
                plex.item.return_value = node
                with (patch.object(plex_all_videos, 'read_json', return_value={}),
                      patch.object(plex_all_videos, 'tv_lookup', return_value=({}, set(), {'20': source})),
                      patch.object(plex_all_videos, 'atomic'),
                      patch.object(plex_all_videos, 'log'),
                      patch.object(plex_all_videos, 'apply', return_value=True) as apply):
                    plex_all_videos.run_extra(plex, items, [('20', True, False)], {'entries': {}}, 'watch', 10)
                if source is None:
                    apply.assert_not_called()
                else:
                    self.assertEqual(apply.call_args.args[3], CZECH)

    def test_watch_processes_a_new_mkv_in_the_configured_library(self):
        film = Element('Video', type='movie', ratingKey='9', title='Zkouška',
                       year='2026', summary=ENGLISH, guid='plex://movie/test')
        media = SubElement(film, 'Media', id='1')
        SubElement(media, 'Part', id='2', file='/filmy/sample.mkv')
        plex = Mock()
        plex.movies.return_value = [film]
        plex.movie.return_value = film
        args = SimpleNamespace(mode='watch', apply=True, key=None, seed=False)
        verified = {**plex_auto.matched_record(film, '3'), 'csfd': '123',
                    'score': 87, 'url': f'{BASE}123/prehled/'}

        def persist_summary(plex, video, section, summary, score, entry):
            video.set('summary', summary)
            return True

        with TemporaryDirectory() as directory:
            state = Path(directory)
            source = state / 'sample.mkv'
            source.touch()
            old_timestamp = time.time() - 300
            os.utime(source, (old_timestamp, old_timestamp))
            mounts = {'/filmy': {'Type': 'bind', 'Source': directory}}
            with (patch.object(plex_auto, 'Plex', return_value=plex),
                  patch.object(plex_auto, 'STATE', state),
                  patch.object(plex_auto, 'SECTION_NAMES', {'3': 'Filmy'}),
                  patch.object(plex_auto.probe, 'mounts', mounts, create=True),
                  patch.object(plex_auto.probe, 'media_roots', {'3': ('/filmy',)}),
                  patch.object(ScoreLookup, 'rating', return_value=(verified, CZECH)),
                  patch.object(plex_auto, 'change', side_effect=persist_summary) as change,
                  patch.object(plex_auto, 'sync_collections') as sync_collections,
                  patch.object(plex_auto, 'log') as log):
                plex_auto.process(args)
            self.assertEqual(change.call_args.args[2:5], ('3', f'ČSFD: 87 %\n\n{CZECH}', 87))
            log.assert_any_call('upraveno', key='9', section='3', csfd=87, synopsis_csfd=True)
            sync_collections.assert_called_once()
            self.assertEqual(sync_collections.call_args.args[1],
                             [{'key': '9', 'section': '3', 'title': 'Zkouška', 'score': 87}])

    def test_episode_checks_czech_audio_in_its_own_library_location(self):
        episode = Element('Video', type='episode', ratingKey='21', librarySectionID='3')
        media = SubElement(episode, 'Media', id='1')
        part = SubElement(media, 'Part', id='2', file='/serialy/sample.mkv')
        SubElement(part, 'Stream', id='3', index='1', streamType='2', languageTag='cs')
        SubElement(part, 'Stream', id='4', index='2', streamType='3', languageTag='cs')
        tracks = [{'id': 1, 'type': 'audio', 'properties': {'language': 'cze'}},
                  {'id': 2, 'type': 'subtitles',
                   'properties': {'language': 'cze', 'tag_number_of_frames': '50'}}]
        mkv_data = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            'tracks': tracks, 'container': {'properties': {'duration': 600_000_000_000}},
        }))
        cues = {2: {'count': 50, 'duration_sec': 600, 'span_sec': 580, 'segments': 5}}

        with TemporaryDirectory() as directory:
            source = Path(directory) / 'sample.mkv'
            source.touch()
            old_timestamp = time.time() - 300
            os.utime(source, (old_timestamp, old_timestamp))
            mounts = {'/serialy': {'Type': 'bind', 'Source': directory}}
            tools = plex_all_videos.tools
            with (patch.object(tools, 'mounts', mounts, create=True),
                  patch.object(tools, 'mkvmerge', 'mkvmerge'),
                  patch.object(tools, 'collect_cues', return_value=cues),
                  patch('plex_video_languages.subprocess.run', return_value=mkv_data)):
                notes, signature, complete = plex_all_videos.classify(None, episode, '3', ('/serialy',), {})
                self.assertEqual(notes, ['Český zvuk', 'Úplné české titulky'])
                self.assertIsNotNone(signature)
                self.assertTrue(complete)

                part.set('file', '/serialy/not-yet-available.mkv')
                notes, signature, complete = plex_all_videos.classify(None, episode, '3', ('/serialy',), {})
                self.assertEqual(notes, [])
                self.assertIsNone(signature)
                self.assertFalse(complete)

    def test_legacy_translation_command_exits_before_reading_plan(self):
        tool = Path(__file__).resolve().parents[1] / 'plex_translate_existing.py'
        result = subprocess.run([sys.executable, '-B', tool, 'synthetic-plan.json'],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('Plány automatického překladu se již nepoužívají', result.stderr)


if __name__ == '__main__':
    unittest.main()
