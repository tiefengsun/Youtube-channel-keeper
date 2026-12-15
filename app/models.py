from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit
import re
import time

from pydantic import BaseModel, Field, field_validator, model_validator


Format = Literal['mp4', 'mkv', 'webm', 'mp3', 'm4a']
Resolution = Literal[0, 360, 480, 720, 1080, 1440, 2160]


def channel_url(value: str) -> str:
    value = value.strip()
    if value.startswith('@'):
        value = 'https://www.youtube.com/' + value
    elif value.startswith(('youtube.com/', 'www.youtube.com/')):
        value = 'https://' + value
    parts = urlsplit(value)
    if (parts.scheme != 'https' or parts.hostname not in ('youtube.com', 'www.youtube.com')
            or parts.username or parts.password or parts.port not in (None, 443)):
        raise ValueError('请填写 https://www.youtube.com/@频道名 或频道链接')
    path = unquote(parts.path).rstrip('/')
    path = re.sub(r'/(videos|shorts|streams|featured)$', '', path)
    if not re.fullmatch(r'/(@[^/\s?#\\%]+|channel/UC[\w-]{22}|c/[\w.\-]+|user/[\w.\-]+)', path):
        raise ValueError('只支持 YouTube 频道链接或 @频道名，不支持单个视频和播放列表')
    return 'https://www.youtube.com' + path


def video_url(value: str) -> str:
    from urllib.parse import parse_qs
    parts = urlsplit(value.strip())
    if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError('请填写 HTTPS YouTube 视频链接')
    if parts.hostname in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
        if parts.path == '/watch':
            video_id = parse_qs(parts.query).get('v', [''])[0]
        elif parts.path.startswith(('/shorts/', '/live/')):
            video_id = parts.path.split('/')[2]
        else:
            video_id = ''
    elif parts.hostname == 'youtu.be':
        video_id = parts.path.strip('/')
    else:
        video_id = ''
    if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
        raise ValueError('只支持单条 YouTube 视频链接，不支持频道或播放列表')
    return 'https://www.youtube.com/watch?v=' + video_id


class ManualInspect(BaseModel):
    url: str
    _url = field_validator('url')(video_url)


class ManualDownload(BaseModel):
    url: str
    format: Literal['mp4', 'mkv', 'webm'] = 'mp4'
    resolution: int = Field(ge=1, le=4320)
    _url = field_validator('url')(video_url)


def playlist_url(value: str) -> str:
    value = value.strip()
    if value.startswith(('youtube.com/', 'www.youtube.com/', 'm.youtube.com/', 'youtu.be/')):
        value = 'https://' + value
    parts = urlsplit(value)
    if (parts.scheme != 'https' or parts.hostname not in
            ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be')
            or parts.username or parts.password or parts.port not in (None, 443)):
        raise ValueError('请填写 YouTube 播放列表链接')
    if parts.hostname == 'youtu.be':
        valid_path = bool(re.fullmatch(r'/[A-Za-z0-9_-]{11}', parts.path))
    else:
        valid_path = parts.path in ('/playlist', '/watch')
    ids = parse_qs(parts.query).get('list', [])
    if not valid_path or len(ids) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{10,100}', ids[0]):
        raise ValueError('链接中需要包含有效的 list 播放列表编号')
    if ids[0].startswith('RD'):
        raise ValueError('不支持动态合辑（Mix），请使用固定播放列表链接')
    return 'https://www.youtube.com/playlist?list=' + ids[0]


class BatchChannelScan(BaseModel):
    url: str
    tab: Literal['videos', 'shorts'] = 'videos'
    source: Literal['channel', 'playlist'] = 'channel'

    @model_validator(mode='after')
    def normalize_source(self):
        self.url = playlist_url(self.url) if self.source == 'playlist' else channel_url(self.url)
        if self.source == 'playlist':
            self.tab = 'videos'
        return self


class BatchChannelDownload(BaseModel):
    video_ids: list[str] = Field(default_factory=list, max_length=5000)
    all_videos: bool = False
    format: Format = 'mp4'
    resolution: Resolution = 1080

    @model_validator(mode='after')
    def selection(self):
        if self.all_videos and self.video_ids:
            raise ValueError('全部下载与选择视频不能同时指定')
        if not self.all_videos and not self.video_ids:
            raise ValueError('请选择视频或下载整个播放列表')
        return self

    @field_validator('video_ids')
    @classmethod
    def valid_video_ids(cls, values):
        if len(values) != len(set(values)):
            raise ValueError('所选视频中存在重复项')
        if any(not re.fullmatch(r'[A-Za-z0-9_-]{11}', value) for value in values):
            raise ValueError('所选视频编号无效，请重新扫描频道')
        return values


class ChannelCreate(BaseModel):
    url: str
    name: str = Field(default='', max_length=120)
    interval_minutes: int = Field(default=60, ge=5, le=10080)
    format: Format = 'mp4'
    resolution: Resolution = 1080
    tab: Literal['videos', 'shorts'] = 'videos'
    initial_count: int = Field(default=0, ge=0, le=500)
    schedule_mode: Literal['now', 'scheduled'] = 'now'
    start_at: float | None = None

    _url = field_validator('url')(channel_url)

    @model_validator(mode='after')
    def schedule(self):
        validate_schedule(self.schedule_mode, self.start_at)
        return self


class ChannelEdit(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    interval_minutes: int = Field(ge=5, le=10080)
    format: Format
    resolution: Resolution
    enabled: bool
    schedule_mode: Literal['keep', 'now', 'scheduled'] = 'keep'
    start_at: float | None = None

    @model_validator(mode='after')
    def schedule(self):
        validate_schedule(self.schedule_mode, self.start_at)
        return self


def validate_schedule(mode, start_at):
    if mode == 'scheduled':
        if start_at is None:
            raise ValueError('请选择首次或下次运行时间')
        if start_at < time.time() - 30:
            raise ValueError('指定运行时间不能早于当前时间')
        if start_at > time.time() + 366 * 24 * 3600:
            raise ValueError('指定运行时间不能超过一年')


class SubscriptionScan(BaseModel):
    channel_ids: list[int] = Field(min_length=1)
    full: bool = True
    timing: Literal['now', 'once', 'daily', 'weekly'] = 'now'
    start_at: float | None = Field(default=None, allow_inf_nan=False)

    @model_validator(mode='after')
    def validate_request(self):
        if min(self.channel_ids) < 1 or len(set(self.channel_ids)) != len(self.channel_ids):
            raise ValueError('频道编号无效或重复')
        if self.timing == 'now':
            if self.start_at is not None:
                raise ValueError('立即扫描无需设置时间')
        elif self.start_at is None or self.start_at <= time.time():
            raise ValueError('请选择未来的扫描时间')
        else:
            validate_schedule('scheduled', self.start_at)
        return self


class CookieImport(BaseModel):
    filename: str = Field(default='cookies.txt', max_length=255)
    content: str = Field(min_length=1, max_length=2_000_000)


class Settings(BaseModel):
    output_dir: str = str(Path(__file__).resolve().parents[1] / 'downloads')
    manual_output_dir: str = str(Path(__file__).resolve().parents[1] / 'manual-downloads')
    proxy: str = ''
    cookies_file: str = ''
    retries: int = Field(default=3, ge=0, le=10)
    concurrent_downloads: int = Field(default=1, ge=1, le=5)
    scan_depth: int = Field(default=50, ge=0, le=5000)
    concurrent_scans: int = Field(default=1, ge=1, le=2)
    scan_interval_seconds: int = Field(default=15, ge=1, le=600)
    cooldown_minutes: int = Field(default=15, ge=1, le=60)
    paused: bool = False

    @field_validator('output_dir', 'manual_output_dir')
    @classmethod
    def output_path(cls, value):
        if not value.strip() or '\x00' in value:
            raise ValueError('下载目录不能为空')
        return str(Path(value.strip()).expanduser().resolve())

    @field_validator('proxy')
    @classmethod
    def proxy_url(cls, value):
        value = value.strip()
        if value:
            p = urlsplit(value)
            if p.scheme not in ('http', 'https', 'socks5', 'socks5h') or not p.hostname:
                raise ValueError('代理示例：http://127.0.0.1:7890')
            _ = p.port
        return value

    @field_validator('cookies_file')
    @classmethod
    def cookie_path(cls, value):
        value = value.strip()
        if value and not Path(value).expanduser().is_file():
            raise ValueError('Cookies 文件不存在，请提供 Netscape 格式文件的完整路径')
        return str(Path(value).expanduser().resolve()) if value else ''
