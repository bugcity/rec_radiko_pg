import requests
import xml.etree.ElementTree as ET
from datetime import datetime
from dataclasses import dataclass, replace
import shutil
import subprocess
from logging import getLogger
from pathlib import Path
from mutagen.mp4 import MP4, MP4Cover
from .audio_concatenator import AudioConcatenator
import jaconv
import re
import unicodedata


logger = getLogger(__name__)


def normalize_text(text: str) -> str:
    if not text:
        return ''
    text = unicodedata.normalize('NFKC', text)
    text = jaconv.z2h(text, kana=False, ascii=True, digit=True)
    text = text.lower()
    text = re.sub(r'\s+', '', text)
    text = re.sub(r'[!！?？・･:：\-ー~〜_/／\(\)\[\]【】「」『』<>＜＞☆★♪＊*\.、。,]', '', text)
    return text


def _episode_title(text: str) -> str:
    # Do not remove words, long-vowel marks, subtitles or episode numbers.
    text = unicodedata.normalize('NFKC', text).casefold()
    return re.sub(r'[\s!！?？・･:：～〜()\[\]【】「」『』]', '', text)


@dataclass
class Words:
    words: list
    stations: list


@dataclass
class Program:
    station: str
    radiko_title: str
    start_time: str
    end_time: str
    img: str
    pfm: str
    filename: str = ''
    artwork: str = ''
    album: str = ''
    artist: str = ''
    title: str = ''
    storage_dir: str = ''
    title_key: str = ''
    series_key: str = ''
    found_by: str = ''
    duration: int = 0
    filepath: str = ''
    preferred_stations: tuple[str, ...] = ()
    recording_key: str = ''


class Radiko:
    MULTI_PART_MAX_GAP_SECONDS = 10 * 60
    HTTP_TIMEOUT_SECONDS = 30
    DEFAULT_KEY_STRIP_REGEX = [
        r'第?\d+回$',
        r'\d+時台$',
        r'エンディング$',
    ]

    def __init__(self, rec_radiko_ts_sh: Path, radiko_email: str, radiko_pw: str, tmp_dir: Path, storage_dir: Path):
        self.rec_radiko_ts_sh = rec_radiko_ts_sh
        self.radiko_email = radiko_email
        self.radiko_pw = radiko_pw
        self.tmp_dir = tmp_dir
        self.storage_dir = storage_dir
        self.key_strip_regex = list(self.DEFAULT_KEY_STRIP_REGEX)
        self.fetch_errors: list[str] = []

    def _station_list(self, radio: list) -> list:
        stations = set()
        for pg in radio:
            if 'station' in pg:
                stations.add(pg['station'])
            if 'stations' in pg:
                stations.update(pg['stations'])
        return list(stations)

    def _normalize_text(self, text: str) -> str:
        return normalize_text(text)

    def _title_key(self, title: str) -> str:
        key = jaconv.z2h(title, kana=False, ascii=True, digit=True)
        for pattern in self.key_strip_regex:
            try:
                key = re.sub(pattern, '', key)
            except re.error:
                logger.warning(f'invalid regex in key_strip_regex: {pattern}')
        return key

    def _series_key(self, title: str) -> str:
        key = self._normalize_text(title)
        for pattern in self.key_strip_regex:
            try:
                key = re.sub(pattern, '', key)
            except re.error:
                logger.warning(f'invalid regex in key_strip_regex: {pattern}')
        return key

    def _key_strip_regex_config(self, radio: list) -> list[str]:
        for pg in radio:
            if 'key_strip_regex' in pg:
                return pg['key_strip_regex']
        return list(self.DEFAULT_KEY_STRIP_REGEX)

    def _title_matched(self, title: str, words: list[str], mode: str) -> bool:
        if mode == 'regex':
            for word in words:
                try:
                    if re.search(word, title, re.IGNORECASE):
                        return True
                except re.error:
                    logger.warning(f'invalid regex in words: {word}')
            return False

        normalized_title = self._normalize_text(title)
        for word in words:
            normalized_word = self._normalize_text(word)
            if not normalized_word:
                continue
            if mode == 'exact' and normalized_title == normalized_word:
                return True
            if mode == 'contains' and normalized_word in normalized_title:
                return True
            if mode == 'prefix' and normalized_title.startswith(normalized_word):
                return True
        return False

    def _replace_config(self, radio: list) -> dict:
        replace_config = {}
        for pg in radio:
            if 'words_by_mode' in pg:
                if 'replace' in pg:
                    replace_config = pg['replace']
                break
        return replace_config

    def _word_match_rules(self, cf: dict) -> list[tuple[str, str]]:
        rules = []
        # words_by_mode: {contains: [...], exact: [...]}
        for mode, words in cf.get('words_by_mode', {}).items():
            for word in words:
                rules.append((word, mode))

        return rules

    def _get_programs_xml(self, station: str) -> str:
        url = f'http://radiko.jp/v3/program/station/weekly/{station}.xml'
        response = requests.get(url, timeout=self.HTTP_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.text

    def _child_text(self, elem: ET.Element, tag: str) -> str:
        child = elem.find(tag)
        if child is None or child.text is None:
            return ''
        return child.text

    def _parse_programs_xml(self, xml: str, replace_config: dict) -> list[Program]:
        progs: list[Program] = []
        root = ET.fromstring(xml)
        station_elem = root.find('.//station')
        if station_elem is None:
            return progs
        station = station_elem.attrib.get('id', '')

        for prog in root.findall('.//prog'):
            ft = prog.attrib.get('ft')
            to = prog.attrib.get('to')
            if not ft or not to:
                continue
            title = self._child_text(prog, 'title')
            img = self._child_text(prog, 'img')
            pfm = self._child_text(prog, 'pfm')

            if not title:
                continue

            for key, value in replace_config.items():
                title = title.replace(key, value)

            title_key = self._title_key(title)

            ft_dt = datetime.strptime(ft, '%Y%m%d%H%M%S')
            to_dt = datetime.strptime(to, '%Y%m%d%H%M%S')
            duration = (to_dt - ft_dt).seconds

            progs.append(
                Program(
                    station=station,
                    radiko_title=title,
                    start_time=ft,
                    end_time=to,
                    img=img,
                    pfm=pfm.replace('\u3000', ' '),
                    title_key=title_key,
                    series_key=self._series_key(title),
                    duration=duration
                )
            )

        return progs

    def _replace_tag(self, pg: Program, start_time: datetime, init_val: str) -> str:

        val = datetime.strftime(start_time, init_val)

        val = val.replace('{pfm}', pg.pfm if pg.pfm else '')
        if pg.album:
            val = val.replace('{album}', pg.album)
        if pg.title:
            val = val.replace('{title}', pg.title)
        if pg.artist:
            val = val.replace('{artist}', pg.artist)
        return val

    def _recording_by_words(self, pg: Program, cf: dict) -> Program | None:
        start_time = datetime.strptime(pg.start_time, '%Y%m%d%H%M%S')
        rules = self._word_match_rules(cf)
        for word, mode in rules:
            if self._title_matched(pg.radiko_title, [word], mode) or self._title_matched(pg.pfm, [word], mode):
                base = replace(pg,
                    artist=pg.pfm,
                    album=pg.title_key,
                    title=pg.title_key,
                    storage_dir=pg.title_key,
                    found_by='words',
                )
                return replace(base,
                    filename=self._replace_tag(base, start_time, base.title_key + '_%Y%m%d') + '.m4a',
                )
        return None

    def _preferred_stations(self, pg: Program, radio: list) -> tuple[str, ...]:
        stations = set()
        for cf in radio:
            preferences = cf.get('preferred_station_by_word', {})
            if not preferences or pg.station not in cf.get('stations', []):
                continue
            for word, mode in self._word_match_rules(cf):
                preferred = preferences.get(word)
                if preferred and (self._title_matched(pg.radiko_title, [word], mode)
                                  or self._title_matched(pg.pfm, [word], mode)):
                    stations.add(preferred)
        return tuple(sorted(stations))

    def _recording_by_title(self, pg: Program, cf: dict) -> Program | None:
        start_time = datetime.strptime(pg.start_time, '%Y%m%d%H%M%S')
        weekdays = ['月曜日', '火曜日', '水曜日', '木曜日', '金曜日', '土曜日', '日曜日']

        if 'radiko_dayw' in cf:
            weekday_num = start_time.weekday()
            weekday = weekdays[weekday_num]
            same_weekday = (weekday == cf['radiko_dayw'])
        else:
            same_weekday = True

        station = cf['station']
        match_mode = cf.get('title_match_mode', 'prefix')
        match_titles = [cf['radiko_title']] + cf.get('radiko_aliases', [])
        if pg.station == station and self._title_matched(pg.radiko_title, match_titles, match_mode) and same_weekday:
            # artist/album を先に確定させる（storage_dir 等で {artist}/{album} を参照するため）
            base = replace(pg,
                artist=self._replace_tag(pg, start_time, cf['artist']),
                album=self._replace_tag(pg, start_time, cf['album']),
            )
            matched = replace(base,
                title=self._replace_tag(base, start_time, cf['title']),
                filename=self._replace_tag(base, start_time, cf['filename']) + '.m4a',
                storage_dir=self._replace_tag(base, start_time, cf['storage_dir']),
                series_key=self._series_key(cf.get('series_key', cf['radiko_title'])),
                found_by='title',
            )
            return matched
        return None

    def _filter_programs(self, programs: list, radio: list) -> dict:
        found_programs = {}
        for pg in programs:
            for cf in radio:
                if 'words_by_mode' in cf:
                    rec_pg = self._recording_by_words(pg, cf)
                elif 'station' in cf:
                    rec_pg = self._recording_by_title(pg, cf)
                else:
                    continue

                if rec_pg:
                    # 重複排除
                    key = '_'.join([rec_pg.station, rec_pg.radiko_title, rec_pg.start_time])
                    if key in found_programs:
                        if found_programs[key].found_by == 'words':
                            found_programs[key] = rec_pg
                    else:
                        found_programs[key] = rec_pg

        grouped = {}
        for title_key in sorted(found_programs.keys()):
            pg = found_programs[title_key]
            logger.info(f'{pg.found_by} {title_key}')
            day_key = (pg.series_key or pg.title_key) + pg.start_time[:8]
            pg = replace(pg, preferred_stations=self._preferred_stations(pg, radio))
            grouped.setdefault((day_key, pg.preferred_stations), []).append(pg)

        ret = {}
        for (day_key, preferred_stations), pgs in grouped.items():
            chunks = self._split_programs_by_gap(pgs)
            if not preferred_stations:
                chunks = [max(chunks, key=self._duration)]
            for chunk in chunks:
                key = (day_key, self._broadcast_key(chunk)) if preferred_stations else day_key
                ret[key] = chunk[0] if len(chunk) == 1 else chunk
        return ret

    def _duration(self, program: Program | list[Program]) -> int:
        if isinstance(program, list):
            return sum(pg.duration for pg in program)
        return program.duration

    def _program_start(self, program: Program | list[Program]) -> Program:
        if isinstance(program, list):
            return program[0]
        return program

    def _match_word_key(self, program: Program, word_rules: list[tuple[str, str]]) -> str:
        for word, mode in word_rules:
            if self._title_matched(program.radiko_title, [word], mode) or self._title_matched(program.pfm, [word], mode):
                return self._normalize_text(word)
        return ''

    def _dedupe_key(self, program: Program | list[Program], word_rules: list[tuple[str, str]]) -> str:
        # 同日かつ同一ワード(優先)または同一正規化タイトルを重複候補とする（異なる局・時間帯も含む）
        # series_keyはconfig定義値の可能性があるため、実際の放送タイトルで正規化する（安全側: タイトルが異なれば別扱い）
        p = self._program_start(program)
        word_key = self._match_word_key(p, word_rules)
        normalized_title = self._series_key(p.radiko_title)
        return f'{p.start_time[:8]}:{word_key if word_key else normalized_title}'

    def _broadcast_key(self, program: Program | list[Program]) -> tuple:
        parts = program if isinstance(program, list) else [program]
        return tuple((_episode_title(p.radiko_title), p.start_time, p.end_time) for p in parts)

    def _station_priority_programs(self, groups: dict) -> dict:
        selected = {}
        for identity, candidates in groups.items():
            preferred = {s for p in candidates for s in self._program_start(p).preferred_stations}
            if len(preferred) == 1:
                station = next(iter(preferred))
                # If the preferred feed is unavailable, keep an equivalent broadcast elsewhere.
                candidates = [min(candidates, key=lambda p: (
                    self._program_start(p).station != station,
                    -self._duration(p),
                    self._program_start(p).found_by != 'title',
                    self._program_start(p).station,
                ))]
            # Conflicting preferences are not enough reason to drop a candidate.
            for program in candidates:
                first = self._program_start(program)
                key = (first.station, identity)
                first.recording_key = '@episode:' + repr(key)
                selected[key] = program
        return selected

    def _split_programs_by_gap(self, programs: list[Program]) -> list[list[Program]]:
        if not programs:
            return []

        sorted_programs = sorted(programs, key=lambda pg: pg.start_time)
        chunks = [[sorted_programs[0]]]
        for pg in sorted_programs[1:]:
            prev = chunks[-1][-1]
            prev_end = datetime.strptime(prev.end_time, '%Y%m%d%H%M%S')
            current_start = datetime.strptime(pg.start_time, '%Y%m%d%H%M%S')
            gap = (current_start - prev_end).total_seconds()
            if 0 <= gap <= self.MULTI_PART_MAX_GAP_SECONDS:
                chunks[-1].append(pg)
            else:
                chunks.append([pg])
        return chunks

    def get_programs(self, radio: list) -> dict:
        self.key_strip_regex = self._key_strip_regex_config(radio)
        self.fetch_errors: list[str] = []
        replace_config = self._replace_config(radio)
        stations = self._station_list(radio)
        word_rules = []
        for cf in radio:
            if 'words_by_mode' in cf:
                word_rules.extend(self._word_match_rules(cf))
        programs = {}
        preferred_groups = {}
        for station in stations:
            try:
                xml = self._get_programs_xml(station)
                progs = self._parse_programs_xml(xml, replace_config)
            except requests.exceptions.RequestException as e:
                logger.error(f'[{station}] 番組表取得エラー: {e}')
                self.fetch_errors.append(f'[{station}] 番組表取得エラー: {e}')
                continue
            except ET.ParseError as e:
                logger.error(f'[{station}] XMLパースエラー: {e}')
                self.fetch_errors.append(f'[{station}] XMLパースエラー: {e}')
                continue
            progs = self._filter_programs(progs, radio)
            # 同日同番組が複数局にある場合、放送時間が長い方を採用（同じなら指定番組マッチを優先）
            for _, program in progs.items():
                if self._program_start(program).preferred_stations:
                    preferred_groups.setdefault(self._broadcast_key(program), []).append(program)
                    continue
                dedupe_key = self._dedupe_key(program, word_rules)
                if dedupe_key in programs:
                    program1 = programs[dedupe_key]
                    duration1 = self._duration(program1)
                    duration2 = self._duration(program)
                    if duration2 > duration1:
                        programs[dedupe_key] = program
                    elif duration2 == duration1:
                        existing_found_by = self._program_start(program1).found_by
                        new_found_by = self._program_start(program).found_by
                        if existing_found_by == 'words' and new_found_by == 'title':
                            programs[dedupe_key] = program
                else:
                    programs[dedupe_key] = program
        programs.update(self._station_priority_programs(preferred_groups))
        logger.info(f'found {len(programs)} programs')
        for program in programs.values():
            if isinstance(program, list):
                program = program[0]
            logger.info(f'{program.found_by} {program.station} {program.radiko_title} {program.start_time} {program.end_time}')
        return programs

    def _get_artwork(self, program: Program) -> bytes | None:
        # アートワークは付加情報なので、取得できなくても録音は続行する
        if not program.img:
            logger.warning(f'{program.radiko_title}: no artwork url')
            return None
        try:
            response = requests.get(program.img, timeout=self.HTTP_TIMEOUT_SECONDS)
        except requests.exceptions.RequestException as e:
            logger.warning(f'{program.radiko_title}: failed to download artwork: {e}')
            return None
        if response.status_code != 200:
            logger.warning(f'{program.radiko_title}: failed to download artwork. Status code: {response.status_code}')
            return None
        return response.content

    def _rec_radiko_ts_sh(self, program: Program) -> Path | None:
        url = f'https://radiko.jp/#!/ts/{program.station}/{program.start_time}'
        filepath = self.tmp_dir / program.filename
        param = [self.rec_radiko_ts_sh,
                 '-u', url,
                 '-o', filepath]
        if self.radiko_email and self.radiko_pw:
            param.extend(['-m', self.radiko_email, '-p', self.radiko_pw])

        logger.debug(self._mask_credentials(param))
        try:
            result = subprocess.run(
                param,
                capture_output=True,
                text=True,
                timeout=45 * 60,
            )
        except subprocess.TimeoutExpired:
            return None

        if result.returncode == 0:
            return filepath
        else:
            return None

    def _mask_credentials(self, param: list) -> list:
        masked = list(param)
        for i, value in enumerate(masked[:-1]):
            if value in ('-m', '-p'):
                masked[i + 1] = '***'
        return masked

    def _set_attr(self, program: Program, filepath: Path, artwork: bytes | None) -> None:

        mp4 = MP4(filepath)
        tags = mp4.tags
        if tags is None:
            mp4.add_tags()
            tags = mp4.tags
            if tags is None:
                raise RuntimeError(f'failed to create tags for {filepath}')
        prm = {
            '\xa9alb': program.album,
            '\xa9nam': program.title,
            '\xa9ART': program.artist}
        if artwork:
            prm['covr'] = [MP4Cover(artwork)]

        changed = False
        for name, value in prm.items():
            if tags.get(name, '') != value:
                tags[name] = value
                changed = True

        if changed:
            tags.save(filepath)

    def _mv_file(self, program: Program, src: Path) -> Path:
        dst = self.storage_dir / program.storage_dir / program.filename
        dst.parent.mkdir(parents=True, exist_ok=True)
        if program.recording_key:
            # Retained candidates can share a filename. Do not overwrite an existing recording.
            candidate = dst
            index = 0
            while True:
                try:
                    target = candidate.open('xb')
                    break
                except FileExistsError:
                    index += 1
                    suffix = f'_{program.station}_{program.start_time}' + (f'_{index}' if index > 1 else '')
                    candidate = dst.with_name(f'{dst.stem}{suffix}{dst.suffix}')
            try:
                with target, src.open('rb') as reader:
                    shutil.copyfileobj(reader, target)
            except BaseException:
                candidate.unlink(missing_ok=True)
                raise
            src.unlink()
            return candidate
        subprocess.run(['cp', str(src), str(dst)], check=True)
        src.unlink()
        return dst

    def _concatenate_m4a(self, files: list[Path], output_path: Path) -> None:
        ac = AudioConcatenator(output_path)
        for file in files:
            ac.add_file(file)
        ac.concatenate()

    def _record_one(self, program: Program) -> Path | None:
        logger.info(f'recording {program.radiko_title} ...')

        filepath = self._rec_radiko_ts_sh(program)
        if not filepath:
            logger.error(f'failed to record {program.radiko_title}')
            return None

        logger.info(f'recorded {program.radiko_title} at {filepath}')
        return filepath

    def record(self, program: Program | list[Program]) -> Program:
        target_program: Program
        recorded_filepath: Path
        artwork: bytes | None

        if isinstance(program, list):
            if not program:
                raise ValueError('program list is empty')

            target_program = program[0]
            artwork = self._get_artwork(target_program)
            concat_filepath: Path | None = None
            filepaths: list[Path] = []

            for index, pg in enumerate(program):
                part_filepath = self._record_one(pg)
                if part_filepath is None:
                    raise RuntimeError(f'{pg.radiko_title}: 録音でエラー')
                if concat_filepath is None:
                    concat_filepath = part_filepath
                new_filepath = part_filepath.with_suffix('.' + str(index) + '.m4a')
                if new_filepath.exists():
                    new_filepath.unlink()
                part_filepath.rename(new_filepath)
                filepaths.append(new_filepath)

            if concat_filepath is None:
                raise RuntimeError('failed to initialize concat filepath')

            logger.info(f'concatenating {len(filepaths)} files ...')
            try:
                self._concatenate_m4a(filepaths, concat_filepath)
            except Exception as e:
                raise RuntimeError(f'{target_program.radiko_title}: 結合でエラー') from e
            logger.info(f'concatenated {len(filepaths)} files to {concat_filepath}')
            for part_filepath in filepaths:
                part_filepath.unlink()
            recorded_filepath = concat_filepath
        else:
            target_program = program
            artwork = self._get_artwork(target_program)
            one_filepath = self._record_one(target_program)
            if one_filepath is None:
                raise RuntimeError(f'{target_program.radiko_title}: 録音でエラー')
            recorded_filepath = one_filepath

        try:
            self._set_attr(target_program, recorded_filepath, artwork)
        except Exception as e:
            raise RuntimeError(f'{target_program.radiko_title}: タグ設定でエラー') from e
        try:
            moved_filepath = self._mv_file(target_program, recorded_filepath)
        except Exception as e:
            raise RuntimeError(f'{target_program.radiko_title}: NAS移動でエラー') from e
        logger.info(f'file move to {moved_filepath}')
        target_program.filepath = str(moved_filepath)
        return target_program
