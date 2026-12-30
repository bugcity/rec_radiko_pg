"""サービス設定（service.yaml）。

認証情報は環境変数でも渡せる（環境変数が優先）。
  RADIKO_EMAIL / RADIKO_PW / SMTP_PASSWORD / SLACK_WEBHOOK_URL / API_TOKEN
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_KEY_STRIP_REGEX = [r'第?\d+回$', r'\d+時台$', r'エンディング$']
# 同じ放送回が複数局にあるときの代表局の順位（ルールの preferred_stations の次に見る）。既定は関東のキー局
DEFAULT_STATION_PRIORITY = ['LFR', 'TBS', 'QRR', 'FMT', 'FMJ']


@dataclass
class EmailConfig:
    smtp_host: str = 'smtp.gmail.com'
    smtp_port: int = 587
    sender: str = ''
    password: str = ''
    receiver: str = ''


@dataclass
class SlackConfig:
    webhook_url: str = ''


@dataclass
class NotifyConfig:
    method: str = 'none'          # none | email | slack
    on_success: bool = False      # 録音成功を通知するか
    on_failure: bool = True       # 録音失敗・番組表の取得エラーを通知するか
    email: EmailConfig = field(default_factory=EmailConfig)
    slack: SlackConfig = field(default_factory=SlackConfig)


@dataclass
class FetchConfig:
    stations: list[str] | str = 'all'   # 'all' または局コードのリスト
    interval_minutes: int = 360
    request_interval_seconds: float = 0.5
    timeout_seconds: int = 30


@dataclass
class RecordingConfig:
    start_delay_minutes: int = 5           # 放送終了から何分後に録音を始めるか
    timefree_days: int = 7                 # タイムフリーで聴ける期間（放送開始から）
    deadline_margin_minutes: int = 60      # 聴取期限のこの分だけ前を再試行の締め切りにする
    retry_intervals_minutes: list[int] = field(default_factory=lambda: [10, 30, 60, 180, 360])
    timeout_minutes: int = 45
    multi_part_max_gap_minutes: int = 10


@dataclass
class HistoryConfig:
    retention_days: int = 365


@dataclass
class DedupeConfig:
    """録音後の内容による集約（同じ放送回を別の局・別の時間で録ったものを1つにする）。"""
    enabled: bool = True
    action: str = 'move'                   # move: 重複を quarantine_dir へ移す / report: 判定を履歴に残すだけ
    window_days: int = 7                   # 放送開始がこの日数以内の、別の局の録音と比べる
    compare_seconds: int = 180             # 先頭から比べる長さ
    max_offset_seconds: int = 60           # 局ごとの開始のずれとして探す幅
    max_ber: float = 0.35                  # 全体のビット誤り率がこれ以下（補助。主な基準は一致ブロック率）
    block_ber: float = 0.30                # 約3秒のブロックの一致とみなすビット誤り率
    min_match_ratio: float = 0.7           # 一致ブロックの割合がこれ以上
    min_overlap_seconds: int = 90          # 比べられた長さがこれ以上
    max_duration_diff_seconds: int = 120   # 録音の長さの差がこれ以下
    quarantine_dir: Path = Path('./service_data/duplicates')
    quarantine_days: int = 30              # 移した重複をこの日数後に削除する。0 なら削除しない


@dataclass
class ServerConfig:
    host: str = '0.0.0.0'
    port: int = 8765
    api_token: str = ''                    # 空なら認証なし（LAN 内のみ前提）
    allow_networks: list[str] = field(default_factory=lambda: [
        '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '::1/128', 'fc00::/7', 'fe80::/10',
    ])


@dataclass
class Config:
    db_path: Path = Path('./service_data/service.db')
    vacuum_free_ratio: float = 0.25        # 履歴の整理のとき、DB の空きページの割合がこれを超えていたら VACUUM する
    storage_dir: Path = Path('./storage')
    tmp_dir: Path = Path('./service_data/tmp')
    rec_radiko_ts_sh: Path = Path('../rec_radiko_ts/rec_radiko_ts.sh')
    radiko_email: str = ''
    radiko_pw: str = ''
    timezone: str = 'Asia/Tokyo'
    scheduler_interval_seconds: int = 60
    favorites: list[str] = field(default_factory=list)
    key_strip_regex: list[str] = field(default_factory=lambda: list(DEFAULT_KEY_STRIP_REGEX))
    station_priority: list[str] = field(default_factory=lambda: list(DEFAULT_STATION_PRIORITY))
    recommend_exclude_words: list[str] = field(default_factory=list)
    title_replace: dict[str, str] = field(default_factory=dict)
    fetch: FetchConfig = field(default_factory=FetchConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    dedupe: DedupeConfig = field(default_factory=DedupeConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    server: ServerConfig = field(default_factory=ServerConfig)


def _build(cls, data: dict | None):
    data = dict(data or {})
    kwargs = {}
    for name, f in cls.__dataclass_fields__.items():
        if name not in data:
            continue
        value = data.pop(name)
        sub = {
            'fetch': FetchConfig, 'recording': RecordingConfig, 'history': HistoryConfig, 'dedupe': DedupeConfig,
            'notify': NotifyConfig, 'server': ServerConfig, 'email': EmailConfig, 'slack': SlackConfig,
        }.get(name)
        if sub is not None and isinstance(value, dict):
            value = _build(sub, value)
        elif value is None:
            continue
        elif f.type == 'Path':
            value = Path(value)
        kwargs[name] = value
    if data:
        raise ValueError(f'{cls.__name__}: 未知の設定 {sorted(data)}')
    return cls(**kwargs)


def load(path: Path | None = None, env: dict | None = None) -> Config:
    env = os.environ if env is None else env
    data = {}
    if path is not None and Path(path).exists():
        with open(path, encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
    cfg = _build(Config, data)
    base = Path(path).resolve().parent if path is not None else Path.cwd()
    for name in ('db_path', 'storage_dir', 'tmp_dir', 'rec_radiko_ts_sh'):
        p = getattr(cfg, name)
        if not p.is_absolute():
            setattr(cfg, name, (base / p).resolve())
    if not cfg.dedupe.quarantine_dir.is_absolute():
        cfg.dedupe.quarantine_dir = (base / cfg.dedupe.quarantine_dir).resolve()
    cfg.radiko_email = env.get('RADIKO_EMAIL', cfg.radiko_email) or ''
    cfg.radiko_pw = env.get('RADIKO_PW', cfg.radiko_pw) or ''
    cfg.notify.email.password = env.get('SMTP_PASSWORD', cfg.notify.email.password) or ''
    cfg.notify.slack.webhook_url = env.get('SLACK_WEBHOOK_URL', cfg.notify.slack.webhook_url) or ''
    cfg.server.api_token = env.get('API_TOKEN', cfg.server.api_token) or ''
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    if not isinstance(cfg.station_priority, list) or not all(isinstance(x, str) for x in cfg.station_priority):
        raise ValueError('station_priority は局コードのリスト')
    words = cfg.recommend_exclude_words
    if not isinstance(words, list) or not all(isinstance(x, str) for x in words):
        raise ValueError('recommend_exclude_words は文字列のリスト')
    for pattern in cfg.key_strip_regex:
        re.compile(pattern)
    if cfg.notify.method not in ('none', 'email', 'slack'):
        raise ValueError(f'notify.method は none / email / slack: {cfg.notify.method}')
    r = cfg.vacuum_free_ratio
    if isinstance(r, bool) or not isinstance(r, (int, float)) or not 0 < r <= 1:
        raise ValueError('vacuum_free_ratio は 0 より大きく 1 以下（1 なら VACUUM しない）')
    if cfg.history.retention_days < 1:
        raise ValueError('history.retention_days は 1 以上')
    if cfg.dedupe.action not in ('move', 'report'):
        raise ValueError(f'dedupe.action は move / report: {cfg.dedupe.action}')
    if cfg.dedupe.quarantine_days < 0:
        raise ValueError('dedupe.quarantine_days は 0 以上')
    if not cfg.recording.retry_intervals_minutes:
        raise ValueError('recording.retry_intervals_minutes は1つ以上')
