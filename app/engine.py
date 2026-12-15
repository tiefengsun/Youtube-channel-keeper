from collections import deque
from contextlib import contextmanager
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tempfile

from .storage import channel_directory
from .pot_provider import plugin_version, provider_status, refresh_provider_cache

log = logging.getLogger(__name__)


def cookies_rotated(value):
    return 'provided youtube account cookies are no longer valid' in str(value).lower()


def rate_limited(value):
    return bool(re.search(r'\bHTTP(?: Error| status(?: code)?)?[: ]+429\b|\b429[: ]+Too Many Requests\b',
                          str(value), re.IGNORECASE))


def extraction_error(stderr, fallback):
    detail = stderr.strip()
    if rate_limited(detail):
        return RuntimeError('YouTube 限流（HTTP 429），已暂停新请求')
    prefix = 'The provided YouTube account cookies are no longer valid.\n' if cookies_rotated(detail) else ''
    return RuntimeError(prefix + (detail[-1800:] or fallback))


def youtube_challenge_failed(value):
    value = str(value).lower()
    return any(marker in value for marker in (
        'challenge solving failed', 'signature extraction failed',
        'error solving n challenge', 'error solving sig challenge',
        'addondisposecallback is not a function'))


class Interrupted(Exception):
    pass


@contextmanager
def isolated_cookies(settings):
    # yt-dlp writes its cookie jar on exit. Give concurrent scan/download
    # processes separate copies and never modify the user's source file.
    if not settings.get('cookies_file'):
        yield settings
        return
    with tempfile.TemporaryDirectory(prefix='channel-keeper-cookies-') as folder:
        cookie_copy = Path(folder) / 'cookies.txt'
        shutil.copyfile(settings['cookies_file'], cookie_copy)
        yield {**settings, 'cookies_file': str(cookie_copy)}


def media_forbidden(value):
    value = str(value).lower()
    return 'http error 403' in value and any(marker in value for marker in (
        'unable to download video data', '[download]', 'fragment'))


def base_command(settings, *, player_client=None):
    args = [sys.executable, '-m', 'yt_dlp', '--ignore-config', '--encoding', 'utf-8',
            '--no-colors', '--socket-timeout', '30', '--retries', '3',
            '--extractor-retries', '2', '--js-runtimes', 'node']
    # Let yt-dlp track YouTube's changing client requirements. A fixed list
    # overrides newly supported clients even after updating yt-dlp.
    if player_client:
        args += ['--extractor-args', f'youtube:player_client={player_client}']
    if settings['proxy']:
        args += ['--proxy', settings['proxy']]
    if settings['cookies_file']:
        args += ['--cookies', settings['cookies_file']]
    return args


def download_command(job, settings, *, player_client=None):
    fmt = job['format']
    if job.get('kind') == 'manual':
        folder = Path(job['output_dir']).resolve()
        quality_suffix = '' if fmt in ('mp3', 'm4a') else f" [{job['resolution']}p]"
        output = f"%(title).120B [%(id)s]{quality_suffix}.%(ext)s"
    else:
        root = Path(settings['output_dir']).resolve()
        folder = channel_directory(root, job.get('channel_name'), job['channel_id'],
                                   job.get('channel_url', ''))
        output = '%(title).120B [%(id)s].%(ext)s'
    args = base_command(settings, player_client=player_client) + ['--no-playlist', '--no-simulate', '--newline', '--progress',
        '--continue', '--windows-filenames', '--trim-filenames', '180',
        '--paths', str(folder), '--output', output,
        '--progress-template', 'download:__PROGRESS__%(progress)j',
        '--print', 'after_move:__FILE__%(filepath)j']
    cap = f"[height<={job['resolution']}]" if job['resolution'] else ''
    if fmt in ('mp3', 'm4a'):
        args += ['-f', 'bestaudio/best', '-x', '--audio-format', fmt, '--audio-quality', '0']
    else:
        # Resolution is a ceiling, not an exact-match requirement. Select the
        # highest stream below it first, then prefer codecs/streams suited to
        # the requested output container. This avoids dropping from (for
        # example) 2160p to 1080p merely because 2160p is only offered as WebM.
        selector = f'bestvideo{cap}+bestaudio/best{cap}'
        sort = 'res,ext:mp4:m4a' if fmt == 'mp4' else 'res,ext:webm:webm' if fmt == 'webm' else 'res'
        args += ['-f', selector, '--format-sort-force', '-S', sort,
                 '--merge-output-format', fmt, '--remux-video', fmt]
    args += ['--', f"https://www.youtube.com/watch?v={job['video_id']}"]
    return args


def diagnostics():
    try:
        version = importlib.metadata.version('yt-dlp')
    except importlib.metadata.PackageNotFoundError:
        version = None
    try:
        ejs = importlib.metadata.version('yt-dlp-ejs')
    except importlib.metadata.PackageNotFoundError:
        ejs = None
    pot = provider_status()
    return {'python': sys.version.split()[0], 'yt_dlp': version, 'ejs': ejs,
            'ffmpeg': shutil.which('ffmpeg'), 'ffprobe': shutil.which('ffprobe'),
            'node': shutil.which('node'), 'pot_plugin': plugin_version(),
            'pot_provider': pot}


def kill_process(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
    else:
        import signal
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


class Engine:
    def __init__(self, store):
        self.store = store
        self.stop_event = threading.Event()
        self.actions = threading.RLock()
        self.threads = []
        self.active_jobs = {}

    def start(self):
        self.store.recover()
        tasks = [(self.scan_loop, (), f'scan_loop_{index + 1}') for index in range(2)]
        tasks += [(self.download_loop, (index,), f'download_loop_{index + 1}') for index in range(5)]
        for target, args, name in tasks:
            thread = threading.Thread(target=target, args=args, daemon=True, name=name)
            thread.start()
            self.threads.append(thread)

    def stop(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=20)

    def spawn(self, args, merge=False):
        return subprocess.Popen(args, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge else subprocess.PIPE,
            encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            start_new_session=os.name != 'nt')

    def scan_channel(self, channel, settings):
        with isolated_cookies(settings) as process_settings:
            return self._scan_channel(channel, process_settings)

    def inspect_video(self, url, settings):
        with isolated_cookies(settings) as process_settings:
            process = self.spawn(base_command(process_settings) + [
                '--dump-single-json', '--skip-download', '--no-playlist', '--', url])
            try:
                try:
                    stdout, stderr = process.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    raise RuntimeError('解析视频超过 2 分钟，请检查网络或代理')
                if process.returncode:
                    raise extraction_error(stderr, '视频信息解析失败')
                data = json.loads(stdout)
                if data.get('id') != url.rsplit('=', 1)[-1]:
                    raise RuntimeError('返回的视频信息与链接不一致')
                heights = sorted({f.get('height') for f in data.get('formats', [])
                    if isinstance(f, dict) and f.get('vcodec') not in (None, 'none')
                    and isinstance(f.get('height'), int) and 1 <= f['height'] <= 4320}, reverse=True)
                if not heights:
                    raise RuntimeError('未读取到可下载的视频画质，请确认视频可访问')
                quality_notice = ''
                if max(heights) <= 360:
                    pot = provider_status()
                    if not pot['ready']:
                        quality_notice = ('目前最高只解析到 360p，且 PO Token 服务未运行。请在偏好设置检查运行环境，'
                                          '安装组件并重启服务后重新解析。')
                    else:
                        quality_notice = ('PO Token 服务已工作，但 YouTube 仍只返回到 360p。该视频可能有年龄、地区、'
                                          '会员或 DRM 限制，也可能仍在处理高画质版本。')
                return {'url': url, 'video_id': data['id'], 'title': data.get('title') or data['id'],
                    'uploader': data.get('uploader') or data.get('channel') or '',
                    'duration': data.get('duration'), 'qualities': heights,
                    'quality_notice': quality_notice}
            finally:
                kill_process(process)

    def inspect_channel_page(self, url, settings, start=1, page_size=50, tab='videos'):
        if tab not in ('videos', 'shorts'):
            raise ValueError('频道栏目只支持普通视频或 Shorts')
        end = start + page_size
        with isolated_cookies(settings) as process_settings:
            args = base_command(process_settings) + ['--flat-playlist', '--dump-single-json',
                '--skip-download', '--playlist-items', f'{start}:{end}', '--', url + '/' + tab]
            process = self.spawn(args)
            try:
                try:
                    stdout, stderr = process.communicate(timeout=180)
                except subprocess.TimeoutExpired:
                    raise RuntimeError('频道视频列表解析超过 3 分钟，请检查网络或代理')
                if process.returncode:
                    raise extraction_error(stderr, '频道视频列表解析失败')
                data = json.loads(stdout)
                raw_entries = data.get('entries')
                if not isinstance(raw_entries, list):
                    raise RuntimeError('频道没有返回可读取的视频列表')
                has_more = len(raw_entries) > page_size
                entries = []
                for entry in raw_entries[:page_size]:
                    if not isinstance(entry, dict) or not re.fullmatch(
                            r'[A-Za-z0-9_-]{11}', str(entry.get('id') or '')):
                        continue
                    if entry.get('live_status') in ('is_upcoming', 'is_live', 'post_live'):
                        continue
                    entries.append({'id': entry['id'], 'title': entry.get('title') or entry['id'],
                        'duration': entry.get('duration'),
                        'timestamp': entry.get('timestamp') or entry.get('release_timestamp'),
                        'upload_date': entry.get('upload_date') or entry.get('release_date') or ''})
                name = data.get('channel') or data.get('uploader') or data.get('title') or url.rsplit('/', 1)[-1]
                return {'channel_name': str(name)[:200], 'entries': entries,
                        'next_start': end + 1, 'has_more': has_more}
            finally:
                kill_process(process)

    def inspect_playlist(self, url, settings):
        """Read the entire fixed playlist before allowing any jobs to be queued."""
        with isolated_cookies(settings) as process_settings:
            args = base_command(process_settings) + ['--flat-playlist', '--dump-single-json',
                '--skip-download', '--yes-playlist', '--no-lazy-playlist', '--abort-on-error', '--', url]
            process = self.spawn(args)
            started = time.monotonic()
            try:
                while True:
                    if self.stop_event.is_set():
                        raise Interrupted()
                    if time.monotonic() - started > 900:
                        raise RuntimeError('播放列表读取超过 15 分钟，请检查网络后重试；未创建下载任务')
                    try:
                        stdout, stderr = process.communicate(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if process.returncode:
                    raise extraction_error(stderr, '播放列表读取失败，未创建下载任务')
                data = json.loads(stdout)
                raw = data.get('entries')
                if not isinstance(raw, list) or any(not isinstance(e, dict) for e in raw):
                    raise RuntimeError('播放列表返回了不完整的视频列表，请重新读取')
                entries, known, skipped = [], set(), 0
                for entry in raw:
                    video_id = str(entry.get('id') or '')
                    if (not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id)
                            or entry.get('title') in ('[Deleted video]', '[Private video]')
                            or entry.get('live_status') in ('is_upcoming', 'is_live', 'post_live')):
                        skipped += 1
                        continue
                    if video_id in known:
                        continue
                    known.add(video_id)
                    entries.append({'id': video_id, 'title': entry.get('title') or video_id,
                        'duration': entry.get('duration'),
                        'timestamp': entry.get('timestamp') or entry.get('release_timestamp'),
                        'upload_date': entry.get('upload_date') or entry.get('release_date') or ''})
                return {'channel_name': str(data.get('title') or data.get('id') or '播放列表')[:200],
                        'entries': entries, 'next_start': 0, 'has_more': False,
                        'skipped_unavailable': skipped}
            finally:
                kill_process(process)

    def _scan_channel(self, channel, settings):
        args = base_command(settings) + ['--flat-playlist', '--dump-single-json',
            '--skip-download', '--no-lazy-playlist', '--abort-on-error']
        if channel['initialized'] and not channel.get('full_scan') and settings.get('scan_depth', 0):
            args += ['--playlist-items', f"1:{settings['scan_depth']}"]
        args += ['--', channel['url'] + '/' + channel['tab']]
        process = self.spawn(args)
        start = time.monotonic()
        try:
            while True:
                if self.stop_event.is_set():
                    raise Interrupted()
                if time.monotonic() - start > 900:
                    raise RuntimeError('频道扫描超过 15 分钟，请检查网络或代理')
                try:
                    stdout, stderr = process.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode:
                raise extraction_error(stderr, 'yt-dlp 扫描失败')
            data = json.loads(stdout)
            entries = data.get('entries')
            if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
                raise RuntimeError('频道返回了不完整的视频列表，未保存此次扫描')
            # An empty response can be a transient tab/parser failure. Never
            # initialize an empty baseline and accidentally backfill next time.
            if not entries and not channel['initialized']:
                raise RuntimeError('此栏目暂无可读取视频；尚未建立基线，下次会重试')
            return entries, data.get('channel') or data.get('uploader') or ''
        finally:
            kill_process(process)

    def scan_loop(self):
        while not self.stop_event.is_set():
            channel = None
            settings = {}
            try:
                with self.actions:
                    settings = self.store.settings()
                    if not settings['paused']:
                        channel = self.store.claim_scan(settings)
                if channel:
                    entries, name = self.scan_channel(channel, settings)
                    with self.actions:
                        self.store.finish_scan(channel['id'], entries, name)
            except Interrupted:
                if channel:
                    self.store.release_scan(channel['id'])
            except Exception as exc:
                log.warning('Channel scan failed: %s', self.safe_error(exc, settings))
                if channel:
                    try:
                        if rate_limited(exc):
                            self.store.rate_limited(settings['cooldown_minutes'], channel['id'])
                        else:
                            self.store.scan_error(channel['id'], self.safe_error(exc, settings))
                    except Exception:
                        log.exception('Could not record channel scan failure')
            self.stop_event.wait(1)

    def safe_error(self, exc, settings):
        value = str(exc)
        for field in ('proxy', 'cookies_file'):
            if settings.get(field):
                value = value.replace(settings[field], '<已隐藏配置>')
        hint = ''
        if cookies_rotated(value):
            return ('Cookies 已失效：YouTube 已轮换登录会话。请在 Chrome 无痕窗口登录 YouTube，'
                '在同一标签打开 youtube.com/robots.txt 后导出 youtube.com 的 cookies.txt，'
                '随即关闭无痕窗口并重新导入。导出后不要再次打开该无痕会话。')
        if 'confirm you' in value.lower() and 'bot' in value.lower():
            hint = 'YouTube 要求登录验证。请在偏好设置中填写有效的 Cookies 文件，检查网络后重试。\n'
        elif youtube_challenge_failed(value):
            return ('YouTube 播放器 JavaScript 校验失败，未能获取音视频格式；'
                    '这不表示源视频缺少所选分辨率。请在「偏好设置 → 运行环境」'
                    '升级 yt-dlp 与 YouTube EJS 后重试。')
        elif 'requested format is not available' in value.lower():
            hint = '该视频没有符合当前格式与分辨率上限的版本。可为后续视频调整频道设置；当前任务保留创建时的设置。\n'
        elif media_forbidden(value):
            hint = 'YouTube 拒绝了音视频请求（403）。请检查网络出口是否稳定；若持续失败，请检查运行环境与 Cookies。\n'
        return hint + value[-1600:]

    def download(self, job, settings):
        with isolated_cookies(settings) as process_settings:
            try:
                return self._download(job, process_settings)
            except RuntimeError as exc:
                if rate_limited(exc) or not media_forbidden(exc) or cookies_rotated(exc):
                    raise
                if self.stop_event.is_set():
                    raise Interrupted()
                # Re-extract fresh media URLs with a different client and a
                # fresh token, keeping authentication and the quality ceiling.
                # _download has already closed the previous child process.
                refreshed = refresh_provider_cache()
                log.warning('Media 403 for %s job %s video %s; retrying once with '
                            'mweb (token cache refreshed=%s)', job.get('kind', 'channel'),
                            job['id'], job['video_id'], refreshed)
                return self._download(job, process_settings, player_client='mweb')

    def get_job(self, job):
        return self.store.manual_job(job['id']) if job.get('kind') == 'manual' else self.store.job(job['id'])

    def update_job(self, job, **fields):
        if job.get('kind') == 'manual':
            self.store.update_manual_job(job['id'], **fields)
        else:
            self.store.update_job(job['id'], **fields)

    def _download(self, job, settings, *, player_client=None):
        deps = diagnostics()
        if not deps['ffmpeg'] or not deps['ffprobe']:
            raise RuntimeError('未找到 FFmpeg / ffprobe，请安装后重启工具，再重试任务')
        if not deps['node'] or not deps['ejs']:
            raise RuntimeError('缺少 Node.js 或 yt-dlp-ejs，请运行安装脚本补齐依赖')
        process = self.spawn(download_command(job, settings, player_client=player_client), merge=True)
        lines = queue.Queue()
        tail = deque(maxlen=12)
        rotated_warning = False
        challenge_warning = False

        def reader():
            try:
                for line in process.stdout:
                    lines.put(line.rstrip())
            finally:
                lines.put(None)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        start = time.monotonic()
        updated = 0
        filepath = ''
        cancel_event = self.active_jobs.get((job.get('kind', 'channel'), job['id']))
        try:
            while True:
                current = self.get_job(job)
                if self.stop_event.is_set() or (cancel_event and cancel_event.is_set()) or not current or current['status'] == 'cancelled':
                    raise Interrupted()
                if time.monotonic() - start > 43200:
                    raise RuntimeError('下载超过 12 小时，任务已中断，可手动重试')
                try:
                    line = lines.get(timeout=0.5)
                except queue.Empty:
                    continue
                if line is None:
                    break
                if line.startswith('__FILE__'):
                    filepath = json.loads(line[len('__FILE__'):])
                elif line.startswith('__PROGRESS__'):
                    if time.monotonic() - updated < 0.5:
                        continue
                    updated = time.monotonic()
                    try:
                        p = json.loads(line[len('__PROGRESS__'):])
                        total = p.get('total_bytes') or p.get('total_bytes_estimate') or 0
                        progress = min(99, 100 * (p.get('downloaded_bytes') or 0) / total) if total else 0
                        speed = f"{p['speed'] / 1048576:.1f} MB/s" if p.get('speed') else ''
                        eta = f"{int(p['eta'])} 秒" if p.get('eta') is not None else ''
                        self.update_job(job, progress=progress, speed=speed, eta=eta,
                            stage='合并 / 转封装' if p.get('status') == 'finished' else '下载音视频分段')
                    except (ValueError, TypeError, KeyError):
                        pass
                else:
                    if rate_limited(line):
                        raise RuntimeError('YouTube 限流（HTTP 429），已暂停新请求')
                    if cookies_rotated(line):
                        rotated_warning = True
                    if youtube_challenge_failed(line):
                        challenge_warning = True
                    tail.append(line)
            process.wait(timeout=30)
            if process.returncode:
                detail = '\n'.join(tail)[-1800:] or 'yt-dlp 下载失败'
                if rotated_warning:
                    detail = 'The provided YouTube account cookies are no longer valid.\n' + detail
                if challenge_warning:
                    detail = 'YouTube JavaScript challenge solving failed.\n' + detail
                raise RuntimeError(detail)
            result = Path(filepath).resolve() if filepath else None
            root = job['output_dir'] if job.get('kind') == 'manual' else settings['output_dir']
            if not result or not result.is_file() or not result.is_relative_to(Path(root).resolve()):
                raise RuntimeError('下载进程结束，但未找到最终文件，请查看下载目录并重试')
            return str(result)
        finally:
            kill_process(process)
            thread.join(timeout=3)
            process.stdout.close()

    def download_loop(self, worker_index=0):
        while not self.stop_event.is_set():
            job = None
            settings = {}
            try:
                with self.actions:
                    settings = self.store.settings()
                    if not settings['paused'] and worker_index < settings['concurrent_downloads']:
                        job = self.store.claim_next_job()
                        if job:
                            job.setdefault('kind', 'channel')
                            self.active_jobs[(job['kind'], job['id'])] = threading.Event()
                if job:
                    filepath = self.download(job, settings)
                    with self.actions:
                        current = self.get_job(job)
                        if current and current['status'] == 'downloading':
                            self.update_job(job, status='completed', unread=1, progress=100,
                                stage='已完成', filepath=filepath, finished_at=time.time(), speed='', eta='')
            except Interrupted:
                with self.actions:
                    if job and (current := self.get_job(job)) and current['status'] == 'downloading':
                        self.update_job(job, status='queued', stage='等待恢复', progress=0,
                                              attempts=max(0, job['attempts'] - 1))
            except Exception as exc:
                log.warning('Download failed (job=%s, video=%s): %s',
                            job['id'] if job else None, job['video_id'] if job else None,
                            self.safe_error(exc, settings))
                if job:
                    try:
                        with self.actions:
                            cooldown = self.store.rate_limited(settings['cooldown_minutes']) if rate_limited(exc) else 0
                            if (current := self.get_job(job)) and current['status'] == 'downloading':
                                error = self.safe_error(exc, settings)
                                invalid_cookies = error.startswith('Cookies 已失效')
                                retry = not invalid_cookies and job['attempts'] <= settings['retries']
                                self.update_job(job, status='retrying' if retry else 'failed',
                                    stage='等待自动重试' if retry else 'Cookies 已失效，等待重新导入' if invalid_cookies else '下载失败', speed='', eta='',
                                    available_at=max(cooldown, time.time() + min(3600, 60 * 2 ** (job['attempts'] - 1))),
                                    error=error)
                    except Exception:
                        log.exception('Could not record download failure')
            finally:
                with self.actions:
                    if job:
                        self.active_jobs.pop((job['kind'], job['id']), None)
            self.stop_event.wait(1)
