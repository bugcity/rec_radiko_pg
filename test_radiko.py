import unittest
import requests
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape
from radiko import Radiko, Program
from latest import Latest


def make_radiko() -> Radiko:
    return Radiko(Path('rec.sh'), '', '', Path('/tmp'), Path('/tmp/storage'))


def make_program(**kwargs) -> Program:
    defaults = dict(
        station='LFR',
        radiko_title='テスト番組',
        start_time='20260328100000',
        end_time='20260328120000',
        img='',
        pfm='テスト出演者',
        title_key='テスト番組',
        series_key='テスト番組',
        duration=7200,
    )
    defaults.update(kwargs)
    return Program(**defaults)


WORDS_CF = {
    'words_by_mode': {'contains': ['テスト']},
    'stations': ['LFR'],
}

TITLE_CF = {
    'station': 'LFR',
    'radiko_title': 'テスト番組',
    'title_match_mode': 'contains',
    'artist': 'テスト出演者',
    'album': 'テストアルバム',
    'title': '%Y-%m-%d',
    'filename': 'テスト番組_%Y%m%d',
    'storage_dir': '{album}/%Y',
    'series_key': 'テスト番組',
}


class TestRecordingByWords(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()

    def test_returns_copy_not_original(self):
        pg = make_program()
        result = self.r._recording_by_words(pg, WORDS_CF)
        self.assertIsNotNone(result)
        self.assertIsNot(result, pg)

    def test_does_not_mutate_original(self):
        pg = make_program()
        original_artist = pg.artist
        original_found_by = pg.found_by
        self.r._recording_by_words(pg, WORDS_CF)
        self.assertEqual(pg.artist, original_artist)
        self.assertEqual(pg.found_by, original_found_by)

    def test_found_by_words(self):
        pg = make_program()
        result = self.r._recording_by_words(pg, WORDS_CF)
        self.assertEqual(result.found_by, 'words')

    def test_filename_format(self):
        pg = make_program()
        result = self.r._recording_by_words(pg, WORDS_CF)
        self.assertEqual(result.filename, 'テスト番組_20260328.m4a')

    def test_no_match_returns_none(self):
        pg = make_program(radiko_title='全然違う番組', pfm='')
        result = self.r._recording_by_words(pg, WORDS_CF)
        self.assertIsNone(result)

    def test_pfm_match(self):
        pg = make_program(radiko_title='全然違う番組', pfm='テスト太郎')
        result = self.r._recording_by_words(pg, WORDS_CF)
        self.assertIsNotNone(result)
        self.assertEqual(result.found_by, 'words')


class TestRecordingByTitle(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()

    def test_returns_copy_not_original(self):
        pg = make_program()
        result = self.r._recording_by_title(pg, TITLE_CF)
        self.assertIsNotNone(result)
        self.assertIsNot(result, pg)

    def test_does_not_mutate_original(self):
        pg = make_program()
        original_album = pg.album
        self.r._recording_by_title(pg, TITLE_CF)
        self.assertEqual(pg.album, original_album)

    def test_found_by_title(self):
        pg = make_program()
        result = self.r._recording_by_title(pg, TITLE_CF)
        self.assertEqual(result.found_by, 'title')

    def test_album_tag_expanded_in_storage_dir(self):
        pg = make_program()
        result = self.r._recording_by_title(pg, TITLE_CF)
        # storage_dir: '{album}/%Y' → 'テストアルバム/2026'
        self.assertEqual(result.storage_dir, 'テストアルバム/2026')

    def test_artist_tag_expanded_in_storage_dir(self):
        cf = dict(TITLE_CF, storage_dir='{artist}/%Y')
        pg = make_program()
        result = self.r._recording_by_title(pg, cf)
        self.assertEqual(result.storage_dir, 'テスト出演者/2026')

    def test_station_mismatch_returns_none(self):
        pg = make_program(station='TBS')
        result = self.r._recording_by_title(pg, TITLE_CF)
        self.assertIsNone(result)

    def test_title_mismatch_returns_none(self):
        pg = make_program(radiko_title='全然違う番組')
        result = self.r._recording_by_title(pg, TITLE_CF)
        self.assertIsNone(result)


class TestFilterPrograms(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()

    def test_words_only_match(self):
        pg = make_program()
        result = self.r._filter_programs([pg], [WORDS_CF])
        self.assertEqual(len(result), 1)
        pg_out = list(result.values())[0]
        self.assertEqual(pg_out.found_by, 'words')

    def test_title_only_match(self):
        pg = make_program()
        result = self.r._filter_programs([pg], [TITLE_CF])
        self.assertEqual(len(result), 1)
        pg_out = list(result.values())[0]
        self.assertEqual(pg_out.found_by, 'title')

    def test_title_wins_over_words_when_both_match(self):
        pg = make_program()
        radio = [WORDS_CF, TITLE_CF]
        result = self.r._filter_programs([pg], radio)
        self.assertEqual(len(result), 1)
        pg_out = list(result.values())[0]
        self.assertEqual(pg_out.found_by, 'title')

    def test_title_wins_over_words_regardless_of_order(self):
        pg = make_program()
        radio = [TITLE_CF, WORDS_CF]
        result = self.r._filter_programs([pg], radio)
        self.assertEqual(len(result), 1)
        pg_out = list(result.values())[0]
        self.assertEqual(pg_out.found_by, 'title')

    def test_no_match_excluded(self):
        pg = make_program(radiko_title='全然違う番組', pfm='')
        result = self.r._filter_programs([pg], [WORDS_CF, TITLE_CF])
        self.assertEqual(len(result), 0)


class TestDedupeKey(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()

    def test_same_day_different_time_same_key(self):
        pg1 = make_program(station='LFR', start_time='20260328100000')
        pg2 = make_program(station='TBS', start_time='20260328150000')
        word_rules = [('テスト', 'contains')]
        key1 = self.r._dedupe_key(pg1, word_rules)
        key2 = self.r._dedupe_key(pg2, word_rules)
        self.assertEqual(key1, key2)

    def test_different_day_different_key(self):
        pg1 = make_program(start_time='20260328100000')
        pg2 = make_program(start_time='20260329100000')
        word_rules = [('テスト', 'contains')]
        key1 = self.r._dedupe_key(pg1, word_rules)
        key2 = self.r._dedupe_key(pg2, word_rules)
        self.assertNotEqual(key1, key2)

    def test_word_key_takes_priority_over_series_key(self):
        pg = make_program(series_key='別のキー')
        word_rules = [('テスト', 'contains')]
        key = self.r._dedupe_key(pg, word_rules)
        self.assertIn('テスト', key)
        self.assertNotIn('別のキー', key)

    def test_uses_radiko_title_not_series_key_when_no_word(self):
        pg = make_program(radiko_title='テスト番組', series_key='config定義キー')
        word_rules = []
        key = self.r._dedupe_key(pg, word_rules)
        # series_key ではなく _series_key(radiko_title) を使う
        expected_title = self.r._series_key('テスト番組')
        self.assertIn(expected_title, key)
        self.assertNotIn('config定義キー', key)


class TestGetProgramsDedup(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()

    def _make_filter_result(self, programs: list[Program]) -> dict:
        return {f'key_{i}': pg for i, pg in enumerate(programs)}

    def test_longer_duration_wins(self):
        pg_short = make_program(station='LFR', start_time='20260328100000',
                                end_time='20260328110000', duration=3600, found_by='words')
        pg_long = make_program(station='TBS', start_time='20260328150000',
                               end_time='20260328170000', duration=7200, found_by='words')
        word_rules = [('テスト', 'contains')]

        with patch.object(self.r, '_get_programs_xml', return_value=''), \
             patch.object(self.r, '_parse_programs_xml', return_value=[]):
            # 直接 dedup ロジックをシミュレート
            programs = {}
            for pg in [pg_short, pg_long]:
                key = self.r._dedupe_key(pg, word_rules)
                if key in programs:
                    d1 = self.r._duration(programs[key])
                    d2 = self.r._duration(pg)
                    if d2 > d1:
                        programs[key] = pg
                else:
                    programs[key] = pg

        self.assertEqual(len(programs), 1)
        self.assertEqual(list(programs.values())[0].duration, 7200)

    def test_same_duration_title_wins_over_words(self):
        pg_words = make_program(station='LFR', duration=3600, found_by='words')
        pg_title = make_program(station='TBS', duration=3600, found_by='title')
        word_rules = [('テスト', 'contains')]

        programs = {}
        for pg in [pg_words, pg_title]:
            key = self.r._dedupe_key(pg, word_rules)
            if key in programs:
                d1 = self.r._duration(programs[key])
                d2 = self.r._duration(pg)
                if d2 > d1:
                    programs[key] = pg
                elif d2 == d1:
                    existing_found_by = self.r._program_start(programs[key]).found_by
                    new_found_by = self.r._program_start(pg).found_by
                    if existing_found_by == 'words' and new_found_by == 'title':
                        programs[key] = pg
            else:
                programs[key] = pg

        self.assertEqual(list(programs.values())[0].found_by, 'title')


class TestWordStationPriority(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()
        self.rule = {
            'words_by_mode': {'contains': ['三四郎', '別の出演者']},
            'stations': ['LFR', 'OBC', 'TBS'],
            'preferred_station_by_word': {'三四郎': 'LFR'},
        }

    def plan(self, shows, *, preferred=True, extra=()):
        xml = {}
        for station, rows in shows.items():
            progs = ''.join(
                f'<prog ft="{start}" to="{end}"><title>{escape(title)}</title>'
                f'<pfm>{escape(pfm)}</pfm><img/></prog>'
                for title, start, end, pfm in rows
            )
            xml[station] = f'<radiko><station id="{station}">{progs}</station></radiko>'
        rule = dict(self.rule)
        if not preferred:
            rule.pop('preferred_station_by_word')
        with patch.object(self.r, '_get_programs_xml', side_effect=lambda s: xml.get(s, '<radiko/>')):
            return list(self.r.get_programs([rule, *extra]).values())

    def show(self, title='三四郎の番組', start='20270101000000', end='20270101043000', pfm='三四郎'):
        return (title, start, end, pfm)

    def test_preferred_station_wins_only_for_equivalent_broadcast(self):
        candidates = self.plan({'OBC': [self.show('三四郎の番組！ 第１回')],
                                'LFR': [self.show('三四郎の番組!第1回')]})
        self.assertEqual([p.station for p in candidates], ['LFR'])

    def test_different_names_or_airtimes_are_not_dropped(self):
        candidates = self.plan({'LFR': [self.show()], 'OBC': [self.show('新春の別番組')],
                                'TBS': [self.show(end='20270101040000')]})
        self.assertEqual({p.station for p in candidates}, {'LFR', 'OBC', 'TBS'})

    def test_distinct_episodes_of_same_title_on_same_station_are_retained(self):
        candidates = self.plan({'LFR': [self.show(), self.show(start='20270101150000', end='20270101160000')]})
        self.assertEqual({p.start_time for p in candidates}, {'20270101000000', '20270101150000'})

    def test_split_and_continuous_broadcasts_are_not_collapsed(self):
        candidates = self.plan({'LFR': [self.show(end='20270101020000'),
                                        self.show(start='20270101020000')],
                                'OBC': [self.show()]})
        parts = next(p for p in candidates if isinstance(p, list))
        self.assertEqual([p.station for p in parts], ['LFR', 'LFR'])
        self.assertEqual(next(p.station for p in candidates if isinstance(p, Program)), 'OBC')

    def test_identical_split_broadcast_prefers_lfr(self):
        rows = [self.show(end='20270101020000'), self.show(start='20270101020000')]
        candidates = self.plan({'LFR': rows, 'OBC': rows})
        self.assertEqual(len(candidates), 1)
        self.assertEqual([p.station for p in candidates[0]], ['LFR', 'LFR'])

    def test_absent_preference_does_not_drop_other_broadcasts(self):
        candidates = self.plan({'OBC': [self.show()], 'TBS': [self.show('別番組')]})
        self.assertEqual({p.station for p in candidates}, {'OBC', 'TBS'})

    def test_preferred_station_fetch_failure_leaves_other_station(self):
        radio = [self.rule]
        xml = ('<radiko><station id="OBC"><prog ft="20270101000000" to="20270101043000">'
               '<title>三四郎の番組</title><pfm>三四郎</pfm></prog></station></radiko>')
        def fetch(station):
            if station == 'LFR':
                raise requests.exceptions.Timeout('test timeout')
            return xml if station == 'OBC' else '<radiko/>'
        with patch.object(self.r, '_get_programs_xml', side_effect=fetch):
            candidates = list(self.r.get_programs(radio).values())
        self.assertEqual([p.station for p in candidates], ['OBC'])
        self.assertIn('LFR', self.r.fetch_errors[0])

    def test_unconfigured_word_preserves_existing_deduplication(self):
        candidates = self.plan({
            'LFR': [self.show('番組A', end='20270101030000', pfm='別の出演者')],
            'OBC': [self.show('番組B', pfm='別の出演者')],
        })
        self.assertEqual([p.station for p in candidates], ['OBC'])
        self.assertFalse(candidates[0].recording_key)

    def test_conflicting_priority_keeps_both_stations(self):
        self.rule['preferred_station_by_word']['別の出演者'] = 'OBC'
        rows = [self.show(pfm='三四郎、別の出演者')]
        candidates = self.plan({'LFR': rows, 'OBC': rows})
        self.assertEqual({p.station for p in candidates}, {'LFR', 'OBC'})

    def test_retained_candidates_have_independent_history_and_keep_both_files(self):
        candidates = self.plan({'LFR': [self.show()], 'OBC': [self.show(end='20270101040000')]})
        self.assertEqual(len(candidates), 2)
        first, other = candidates
        self.assertEqual(first.filename, other.filename)
        with TemporaryDirectory() as temp:
            path = Path(temp)
            history = Latest(path / 'history.yaml')
            history.set(first)
            history.save()
            history = Latest(path / 'history.yaml')
            self.assertEqual(history.get(first), first.start_time)
            self.assertEqual(history.get(other), '')
            self.r.storage_dir = path / 'recordings'
            src = path / 'first.m4a'
            src.write_bytes(b'first')
            dst = self.r._mv_file(first, src)
            src = path / 'second.m4a'
            src.write_bytes(b'second')
            second_dst = self.r._mv_file(other, src)
            self.assertNotEqual(dst, second_dst)
            self.assertEqual(dst.read_bytes(), b'first')
            self.assertEqual(second_dst.read_bytes(), b'second')


class TestGetProgramsErrorHandling(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()
        self.radio = [{'words_by_mode': {'contains': ['テスト']}, 'stations': ['LFR', 'TBS']}]

    def _station_xml(self, station: str) -> str:
        return f'''<radiko>
  <stations>
    <station id="{station}">
      <progs>
        <prog ft="20260328100000" to="20260328120000">
          <title>テスト番組</title>
          <img></img>
          <pfm>テスト出演者</pfm>
        </prog>
      </progs>
    </station>
  </stations>
</radiko>'''

    def test_skips_station_with_xml_parse_error(self):
        def fake_get_xml(station):
            if station == 'LFR':
                return '<radiko><stations>broken'
            return self._station_xml(station)

        with patch.object(self.r, '_get_programs_xml', side_effect=fake_get_xml):
            programs = self.r.get_programs(self.radio)

        self.assertEqual(len(self.r.fetch_errors), 1)
        self.assertIn('LFR', self.r.fetch_errors[0])
        self.assertIn('XMLパースエラー', self.r.fetch_errors[0])
        self.assertEqual(len(programs), 1)
        self.assertEqual(self.r._program_start(list(programs.values())[0]).station, 'TBS')

    def test_skips_station_with_request_exception(self):
        def fake_get_xml(station):
            if station == 'LFR':
                raise requests.exceptions.ContentDecodingError('decode failed')
            return self._station_xml(station)

        with patch.object(self.r, '_get_programs_xml', side_effect=fake_get_xml):
            programs = self.r.get_programs(self.radio)

        self.assertEqual(len(self.r.fetch_errors), 1)
        self.assertIn('LFR', self.r.fetch_errors[0])
        self.assertIn('番組表取得エラー', self.r.fetch_errors[0])
        self.assertEqual(len(programs), 1)
        self.assertEqual(self.r._program_start(list(programs.values())[0]).station, 'TBS')


class TestNetworkRobustness(unittest.TestCase):
    def setUp(self):
        self.r = make_radiko()

    def test_programs_xml_uses_timeout_and_raises_on_http_error(self):
        response = requests.Response()
        response.status_code = 503
        with patch('radiko.requests.get', return_value=response) as get:
            with self.assertRaises(requests.exceptions.HTTPError):
                self.r._get_programs_xml('LFR')
        self.assertIn('timeout', get.call_args.kwargs)

    def test_http_error_is_reported_as_fetch_error(self):
        radio = [{'words_by_mode': {'contains': ['テスト']}, 'stations': ['LFR']}]
        response = requests.Response()
        response.status_code = 503
        with patch('radiko.requests.get', return_value=response):
            programs = self.r.get_programs(radio)
        self.assertEqual(programs, {})
        self.assertIn('番組表取得エラー', self.r.fetch_errors[0])

    def test_artwork_empty_url_returns_none(self):
        with patch('radiko.requests.get') as get:
            self.assertIsNone(self.r._get_artwork(make_program(img='')))
        get.assert_not_called()

    def test_artwork_request_exception_returns_none(self):
        with patch('radiko.requests.get', side_effect=requests.exceptions.Timeout('t')):
            self.assertIsNone(self.r._get_artwork(make_program(img='http://example.invalid/a.jpg')))

    def test_artwork_non_200_returns_none(self):
        response = requests.Response()
        response.status_code = 404
        with patch('radiko.requests.get', return_value=response):
            self.assertIsNone(self.r._get_artwork(make_program(img='http://example.invalid/a.jpg')))

    def test_record_continues_without_artwork(self):
        pg = make_program(img='', filename='a.m4a')
        with patch.object(self.r, '_record_one', return_value=Path('/tmp/a.m4a')) as rec, \
                patch.object(self.r, '_set_attr') as set_attr, \
                patch.object(self.r, '_mv_file', return_value=Path('/tmp/storage/a.m4a')):
            result = self.r.record(pg)
        rec.assert_called_once()
        self.assertIsNone(set_attr.call_args.args[2])
        self.assertEqual(result.filepath, '/tmp/storage/a.m4a')

    def test_mask_credentials(self):
        param = ['rec.sh', '-u', 'url', '-o', 'out', '-m', 'user@example.com', '-p', 'secret']
        masked = self.r._mask_credentials(param)
        self.assertNotIn('user@example.com', masked)
        self.assertNotIn('secret', masked)
        self.assertEqual(param[-1], 'secret')

    def test_fetch_errors_initialized(self):
        self.assertEqual(self.r.fetch_errors, [])


if __name__ == '__main__':
    unittest.main()
