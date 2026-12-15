import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.engine import Engine, Interrupted, base_command, download_command, isolated_cookies
from app.main import InstanceLock, create_app
from app.models import ChannelCreate, ChannelEdit, Settings, channel_url
from app.store import Store


def videos(*ids):
    return [{'id': f'{n:011d}', 'title': f'视频 {n}'} for n in ids]


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / '测试数据' / 'keeper.sqlite3')


def add(store, initial=0):
    return store.add_channels([ChannelCreate(url='@sample', initial_count=initial)])[0]


def test_first_scan_is_baseline_then_only_new_videos(store):
    channel = add(store)
    assert store.finish_scan(channel, videos(3, 2, 1), '测试频道') == 0
    assert store.jobs() == []
    assert store.channel(channel)['name'] == '测试频道'
    assert store.finish_scan(channel, videos(5, 4, 3, 2, 1)) == 2
    assert store.finish_scan(channel, videos(5, 4, 3, 2, 1)) == 0
    assert {j['video_id'] for j in store.jobs()} == {'00000000005', '00000000004'}


def test_initial_latest_count_and_no_repeat(store):
    channel = add(store, 2)
    assert store.finish_scan(channel, videos(3, 2, 1)) == 2
    assert len(store.jobs()) == 2
    assert store.finish_scan(channel, videos(3, 2, 1)) == 0


def test_failed_scan_rolls_back_entire_baseline(store):
    channel = add(store, 2)
    with pytest.raises(ValueError):
        store.finish_scan(channel, videos(3, 2) + [{'id': 'invalid'}])
    store.scan_error(channel, '网络中断')
    assert not store.channel(channel)['initialized']
    assert store.channels()[0]['video_count'] == 0
    assert store.jobs() == []
    assert store.finish_scan(channel, videos(4, 3, 2)) == 2


def test_live_video_not_seen_until_publish(store):
    channel = add(store)
    upcoming = {'id':'abcdefghijk', 'title':'即将发布', 'live_status':'is_upcoming'}
    store.finish_scan(channel, videos(1) + [upcoming])
    store.finish_scan(channel, [dict(upcoming, live_status='not_live')] + videos(1))
    assert [j['video_id'] for j in store.jobs()] == ['abcdefghijk']


def test_recovery_and_disabled_channel(store):
    channel = add(store, 1)
    store.claim_scan()
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    assert job['attempts'] == 1
    store.recover()
    assert store.job(job['id'])['status'] == 'queued'
    assert store.job(job['id'])['attempts'] == 0
    store.update_channel(channel, ChannelEdit(name='sample',interval_minutes=60,format='mkv',resolution=720,enabled=False))
    assert store.claim_next_job() is None
    assert store.claim_scan() is None


def test_atomic_claim_prevents_duplicate_download(store):
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    results = []
    threads = [threading.Thread(target=lambda: results.append(store.claim_next_job())) for _ in range(8)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    assert sum(j is not None for j in results) == 1


def test_unread_downloads_roll_up_to_channel_and_can_be_cleared(store):
    channel = add(store, 2)
    store.finish_scan(channel, videos(2, 1))
    jobs = store.jobs()
    for job in jobs:
        store.update_job(job['id'], status='completed', unread=1)
    assert store.channels()[0]['unread_count'] == 2
    assert {job['unread'] for job in store.jobs()} == {1}

    assert store.mark_job_read(jobs[0]['id'])
    assert store.channels()[0]['unread_count'] == 1
    assert store.mark_channel_read(channel) == 1
    assert store.channels()[0]['unread_count'] == 0
    assert {job['unread'] for job in store.jobs()} == {0}


def test_oldest_eligible_job_claimed_across_both_queues(store):
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    manual_id = store.add_manual_job('abcdefghijk', '单条视频', '作者', 'mp4', 720, str(store.path.parent))
    with store.connect() as db:
        db.execute('UPDATE jobs SET created_at=100 WHERE channel_id=?', (channel,))
        db.execute('UPDATE manual_jobs SET created_at=200 WHERE id=?', (manual_id,))
    first = store.claim_next_job()
    second = store.claim_next_job()
    assert first['kind'] == 'channel'
    assert second['kind'] == 'manual'
    assert store.claim_next_job() is None


def test_batch_channel_jobs_use_manual_queue_and_skip_existing(store, tmp_path):
    entries = [{'id': 'abcdefghijk', 'title': '历史视频 1'},
               {'id': '12345678901', 'title': '历史视频 2'}]
    result = store.add_batch_channel_jobs(entries, '示例频道', 'mp4', 1080, str(tmp_path))
    assert result['added'] == 2
    jobs = store.manual_jobs()
    assert {job['source_type'] for job in jobs} == {'channel_batch'}
    assert {job['uploader'] for job in jobs} == {'示例频道'}
    duplicate = store.add_batch_channel_jobs(entries, '示例频道', 'mp4', 1080, str(tmp_path))
    assert duplicate == {'ids': [], 'added': 0, 'skipped': 2}


def test_scheduled_first_run_waits_then_can_be_changed_to_now(store):
    start_at = time.time() + 3600
    channel = store.add_channels([ChannelCreate(url='@scheduled',schedule_mode='scheduled',start_at=start_at)])[0]
    assert store.channel(channel)['next_scan'] == pytest.approx(start_at)
    assert store.claim_scan() is None
    store.update_channel(channel, ChannelEdit(name='scheduled',interval_minutes=60,format='mp4',
        resolution=1080,enabled=True,schedule_mode='now'))
    assert store.claim_scan()['id'] == channel


def test_edit_can_keep_or_replace_next_run(store):
    channel = add(store)
    with store.connect() as db:
        db.execute('UPDATE channels SET next_scan=? WHERE id=?',(time.time()+7200,channel))
    original = store.channel(channel)['next_scan']
    store.update_channel(channel, ChannelEdit(name='sample',interval_minutes=180,format='mkv',resolution=720,enabled=True))
    assert store.channel(channel)['next_scan'] == original
    scheduled = time.time() + 5400
    store.update_channel(channel, ChannelEdit(name='sample',interval_minutes=180,format='mkv',resolution=720,
        enabled=True,schedule_mode='scheduled',start_at=scheduled))
    assert store.channel(channel)['next_scan'] == pytest.approx(scheduled)


def test_rejects_invalid_scheduled_time():
    with pytest.raises(ValueError,match='请选择'):
        ChannelCreate(url='@sample',schedule_mode='scheduled')
    with pytest.raises(ValueError,match='不能早于'):
        ChannelCreate(url='@sample',schedule_mode='scheduled',start_at=time.time()-3600)


@pytest.mark.parametrize('bad', ['https://evil.com/@foo','http://youtube.com/@foo',
    'https://youtube.com/watch?v=abcdefghijk','https://youtube.com/playlist?list=x',
    'https://youtube.com.evil.com/@foo','https://user@youtube.com/@foo',
    'https://youtube.com/@foo%2F..%2Fwatch', 'file:///tmp/video', 'https://youtube.com:999/@foo'])
def test_reject_non_channel_urls(bad):
    with pytest.raises(ValueError): channel_url(bad)


@pytest.mark.parametrize('url', ['@sample','https://youtube.com/@sample/videos?view=0',
    'www.youtube.com/@sample', 'https://www.youtube.com/@sample/shorts'])
def test_normalize_channel_url(url):
    assert channel_url(url) == 'https://www.youtube.com/@sample'


@pytest.mark.parametrize('fmt', ['mp4','mkv','webm','mp3','m4a'])
def test_format_commands_and_strict_resolution(fmt, tmp_path):
    settings = Settings(output_dir=str(tmp_path / '中文目录')).model_dump()
    command = download_command({'channel_id':1,'format':fmt,'resolution':720,'video_id':'abcdefghijk'},settings)
    assert command[-1] == 'https://www.youtube.com/watch?v=abcdefghijk'
    selector = command[command.index('-f') + 1]
    if fmt in ('mp3','m4a'):
        assert command[command.index('--audio-format') + 1] == fmt
    else:
        assert selector == 'bestvideo[height<=720]+bestaudio/best[height<=720]'
        assert '--format-sort-force' in command
        sort = command[command.index('-S') + 1]
        assert sort.split(',')[0] == 'res'
        if fmt == 'mp4':
            assert 'ext:mp4:m4a' in sort
        elif fmt == 'webm':
            assert 'ext:webm:webm' in sort
        assert command[command.index('--remux-video') + 1] == fmt


def test_unlimited_resolution_has_no_height_filter(tmp_path):
    settings = Settings(output_dir=str(tmp_path)).model_dump()
    command = download_command(
        {'channel_id': 1, 'format': 'mp4', 'resolution': 0, 'video_id': 'abcdefghijk'}, settings)
    assert command[command.index('-f') + 1] == 'bestvideo+bestaudio/best'


def test_batch_audio_filename_does_not_claim_video_resolution(tmp_path):
    settings = Settings(manual_output_dir=str(tmp_path)).model_dump()
    command = download_command({'kind':'manual', 'output_dir':str(tmp_path), 'format':'mp3',
        'resolution':1080, 'video_id':'abcdefghijk'}, settings)
    output = command[command.index('--output') + 1]
    assert '[1080p]' not in output
    assert '[%(id)s]' in output


def test_channel_page_scan_requests_one_extra_entry_for_pagination(store, monkeypatch):
    captured = []
    payload = {'channel':'示例频道', 'entries':[
        {'id':f'{index:011d}', 'title':f'视频 {index}', 'duration':index}
        for index in range(51)]}

    class Process:
        returncode = 0
        def communicate(self, timeout=None):
            return json.dumps(payload), ''
        def poll(self):
            return 0

    engine = Engine(store)
    monkeypatch.setattr(engine, 'spawn', lambda args: captured.append(args) or Process())
    page = engine.inspect_channel_page('https://www.youtube.com/@sample', store.settings())
    assert captured[0][captured[0].index('--playlist-items') + 1] == '1:51'
    assert captured[0][-1] == 'https://www.youtube.com/@sample/videos'
    assert len(page['entries']) == 50
    assert page['has_more'] is True
    assert page['next_start'] == 52

    engine.inspect_channel_page('https://www.youtube.com/@sample', store.settings(), tab='shorts')
    assert captured[1][-1] == 'https://www.youtube.com/@sample/shorts'


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'api', run_engine=False)
    with TestClient(app, base_url='http://127.0.0.1:8765',
                    headers={'X-Local-Request':'1'}) as client:
        assert client.post('/api/auth/login', json={'username':'keeper','password':'keeper'}).status_code == 200
        yield client


def test_api_add_update_scan_remove_and_atomic_duplicates(client):
    response = client.post('/api/channels',json={'channels':[{'url':'@sample'}]})
    assert response.status_code == 201
    channel_id = response.json()['ids'][0]
    response = client.post('/api/channels',json={'channels':[{'url':'@other'},{'url':'@sample'}]})
    assert response.status_code == 409
    assert len(client.get('/api/state').json()['channels']) == 1
    response = client.put(f'/api/channels/{channel_id}',json={'name':'新备注','interval_minutes':30,'format':'mkv','resolution':2160,'enabled':True})
    assert response.status_code == 200
    assert client.post(f'/api/channels/{channel_id}/scan').status_code == 200
    assert client.delete(f'/api/channels/{channel_id}').status_code == 200
    assert client.get('/api/state').json()['channels'] == []


def test_batch_channel_scan_pagination_and_enqueue(client, tmp_path, monkeypatch):
    pages = iter([
        {'channel_name': '测试频道', 'entries': [{'id':'abcdefghijk','title':'第一条','duration':60,'timestamp':1,'upload_date':''}], 'next_start':52, 'has_more':True},
        {'channel_name': '测试频道', 'entries': [{'id':'12345678901','title':'第二条','duration':90,'timestamp':2,'upload_date':''}], 'next_start':103, 'has_more':False},
    ])
    calls = []
    monkeypatch.setattr(client.app.state.engine, 'inspect_channel_page',
                        lambda *args, **kwargs: calls.append((args, kwargs)) or next(pages))
    settings = client.app.state.store.settings()
    settings['manual_output_dir'] = str(tmp_path / '手动下载')
    client.app.state.store.save_settings(settings)

    first = client.post('/api/batch-channel/scan', json={'url':'@sample','tab':'shorts'})
    assert first.status_code == 200
    token = first.json()['token']
    assert first.json()['tab'] == 'shorts'
    assert calls[0][1]['tab'] == 'shorts'
    assert first.json()['loaded'] == 1 and first.json()['has_more'] is True
    more = client.post(f'/api/batch-channel/{token}/more')
    assert more.status_code == 200
    assert more.json()['tab'] == 'shorts'
    assert calls[1][1]['tab'] == 'shorts'
    assert more.json()['loaded'] == 2 and more.json()['has_more'] is False
    queued = client.post(f'/api/batch-channel/{token}/jobs', json={
        'video_ids':['abcdefghijk','12345678901'], 'format':'mp4', 'resolution':1080})
    assert queued.status_code == 201
    assert queued.json()['added'] == 2
    assert Path(queued.json()['output_dir']).name == '测试频道'
    jobs = client.get('/api/state').json()['manual_jobs']
    assert {job['source_type'] for job in jobs} == {'channel_batch'}


def test_batch_channel_last_page_stays_within_limit(client, monkeypatch):
    entries = [{'id': f'{index:011d}', 'title': '测试视频'} for index in range(5002)]
    pages = iter([
        {'channel_name': '测试频道', 'entries': entries[:50], 'next_start': 51, 'has_more': True},
        {'channel_name': '测试频道', 'entries': entries[4999:], 'next_start': 5050, 'has_more': True},
    ])
    monkeypatch.setattr(client.app.state.engine, 'inspect_channel_page',
                        lambda *args, **kwargs: next(pages))
    first = client.post('/api/batch-channel/scan', json={'url': '@sample'})
    token = first.json()['token']
    client.app.state.batch_channel_scans[token]['entries'] = entries[:4999]
    response = client.post(f'/api/batch-channel/{token}/more').json()
    assert response['entries'] == entries[4999:5000]
    assert response['loaded'] == 5000
    assert not response['has_more']


def test_batch_channel_rejects_video_outside_scan(client, monkeypatch):
    monkeypatch.setattr(client.app.state.engine, 'inspect_channel_page', lambda *args, **kwargs: {
        'channel_name':'测试频道', 'entries':[{'id':'abcdefghijk','title':'第一条'}],
        'next_start':52, 'has_more':False})
    token = client.post('/api/batch-channel/scan', json={'url':'@sample'}).json()['token']
    response = client.post(f'/api/batch-channel/{token}/jobs', json={
        'video_ids':['12345678901'], 'format':'mp4', 'resolution':1080})
    assert response.status_code == 400


def test_batch_channel_rejects_unknown_tab(client):
    response = client.post('/api/batch-channel/scan', json={'url':'@sample','tab':'streams'})
    assert response.status_code == 422


def test_local_request_protection(client):
    assert client.post('/api/scan',headers={'X-Local-Request':''}).status_code == 403
    assert client.post('/api/scan',headers={'Origin':'https://evil.example'}).status_code == 403
    assert client.get('/api/state',headers={'Host':'evil.example'}).status_code == 400
    assert client.get('/api/state',headers={'Sec-Fetch-Site':'cross-site'}).status_code == 403
    assert client.post('/api/scan',headers={'Origin':'http://127.0.0.1:8765'}).status_code == 200


def test_lan_mode_requires_authentication_on_pages_and_api(tmp_path, monkeypatch):
    monkeypatch.setenv('CHANNEL_KEEPER_LAN_IP', '10.168.165.219')
    app = create_app(tmp_path / 'lan', run_engine=False)
    with TestClient(app, base_url='http://10.168.165.219:8765', headers={'X-Local-Request':'1'}) as lan_client:
        assert lan_client.get('/api/health').json()['app_id'] == 'channel-keeper'
        assert lan_client.get('/', follow_redirects=False).status_code == 303
        assert lan_client.get('/login').status_code == 200
        assert lan_client.get('/api/state').status_code == 401
        assert 'WWW-Authenticate' not in lan_client.get('/api/state').headers
        assert lan_client.get('/api/state', headers={'Authorization': 'Basic invalid'}).status_code == 401
        assert lan_client.post('/api/auth/login', json={'username':'keeper','password':'wrong'}).status_code == 401
        assert lan_client.post('/api/auth/login', json={'username':'keeper','password':'keeper'}).status_code == 200
        assert lan_client.get('/').status_code == 200
        assert lan_client.get('/api/state').json()['auth'] == {'username': 'keeper', 'must_change': True}
        assert lan_client.post('/api/scan').status_code == 200
        assert lan_client.post('/api/scan', headers={'X-Local-Request':''}).status_code == 403
        assert lan_client.put('/api/auth', json={'username': 'keeper', 'current_password': 'bad',
            'new_password': 'new-password-123'}).status_code == 403
        assert lan_client.put('/api/auth', json={'username': 'new-admin', 'current_password': 'keeper',
            'new_password': 'short'}).status_code == 400
        changed = lan_client.put('/api/auth', json={'username': 'new-admin',
            'current_password': 'keeper', 'new_password': 'new-password-123'})
        assert changed.status_code == 200
        assert changed.json()['auth'] == {'username': 'new-admin', 'must_change': False}
        assert lan_client.get('/api/state').status_code == 401
        assert lan_client.post('/api/auth/login', json={'username':'new-admin','password':'new-password-123'}).status_code == 200
        assert lan_client.get('/api/state').status_code == 200
    restarted = create_app(tmp_path / 'lan', run_engine=False)
    with TestClient(restarted, base_url='http://10.168.165.219:8765', headers={'X-Local-Request':'1'}) as lan_client:
        assert lan_client.post('/api/auth/login', json={'username':'new-admin','password':'new-password-123'}).status_code == 200
        assert lan_client.get('/api/state').json()['auth']['must_change'] is False


def test_session_persists_across_app_restart_and_logout(client):
    token = client.cookies.get('keeper_session')
    assert token and client.app.state.store.session_valid(token)
    restarted = create_app(client.app.state.store.path.parent, run_engine=False)
    with TestClient(restarted, base_url='http://127.0.0.1:8765',
                    headers={'X-Local-Request':'1'}, cookies={'keeper_session':token}) as resumed:
        assert resumed.get('/api/state').status_code == 200
        assert resumed.post('/api/auth/logout').status_code == 200
        assert resumed.get('/api/state').status_code == 401
    assert not client.app.state.store.session_valid(token)


def test_login_rate_limit_and_cookie_flags(tmp_path):
    app = create_app(tmp_path / 'login', run_engine=False)
    with TestClient(app, base_url='http://127.0.0.1:8765', headers={'X-Local-Request':'1'}) as browser:
        assert browser.post('/api/auth/login', json={'username':'keeper','password':'keeper'},
                            headers={'X-Local-Request':''}).status_code == 403
        for username in ('中文账号', 'keeper', 'keeper', 'keeper', 'keeper'):
            assert browser.post('/api/auth/login', json={'username':username,'password':'wrong'}).status_code == 401
        assert browser.post('/api/auth/login', json={'username':'keeper','password':'keeper'}).status_code == 429
    second = create_app(tmp_path / 'second-login', run_engine=False)
    with TestClient(second, base_url='http://127.0.0.1:8765', headers={'X-Local-Request':'1'}) as browser:
        response = browser.post('/api/auth/login', json={'username':'keeper','password':'keeper'})
        assert response.status_code == 200
        cookie = response.headers['set-cookie'].lower()
        assert 'httponly' in cookie and 'samesite=lax' in cookie


def test_settings_validation_and_persistence(client, tmp_path):
    settings = client.get('/api/state').json()['settings']
    settings.update(output_dir=str(tmp_path / '下载'),proxy='http://127.0.0.1:7890')
    assert client.put('/api/settings',json=settings).status_code == 200
    assert client.get('/api/state').json()['settings']['proxy'] == settings['proxy']
    assert client.put('/api/settings',json={**settings,'proxy':'file:///etc/passwd'}).status_code == 422
    assert client.put('/api/settings',json={**settings,'cookies_file':str(tmp_path / 'missing.txt')}).status_code == 422
    assert client.put('/api/settings',json={**settings,'scan_depth':5001}).status_code == 422


def test_cookie_import_enables_managed_file_and_retries_auth_failure(client):
    store = client.app.state.store
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    store.update_job(job['id'],status='failed',error="Sign in to confirm you're not a bot")
    content = '# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PSID\tsecret\n.example.com\tTRUE\t/\tTRUE\t0\tSID\tleak\n'
    response = client.post('/api/settings/cookies/import',json={'filename':'cookies.txt','content':content})
    assert response.status_code == 200
    assert response.json()['kept'] == 1
    assert response.json()['retried_jobs'] == 1
    target = Path(store.settings()['cookies_file'])
    assert response.json()['cookies_file'] == str(target)
    assert target.name == 'youtube-cookies.txt' and target.is_file()
    assert 'secret' in target.read_text(encoding='utf-8')
    assert 'leak' not in target.read_text(encoding='utf-8')
    assert store.job(job['id'])['status'] == 'queued'


def test_rotated_cookies_stop_channel_scan_and_resume_after_import(store):
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    raw = "WARNING: The provided YouTube account cookies are no longer valid. They have likely been rotated in the browser."
    engine = Engine(store)
    message = engine.safe_error(RuntimeError(raw), store.settings())
    assert message.startswith('Cookies 已失效')
    assert '--no-warnings' not in base_command(store.settings())
    command = base_command(store.settings())
    assert '--extractor-args' not in command
    store.scan_error(channel, message)
    store.update_job(job['id'], status='failed', error=message)
    manual_id = store.add_manual_job('abcdefghijk', '标题', '作者', 'mp4', 720, str(store.path.parent))
    store.update_manual_job(manual_id, status='failed', error=message)
    assert store.channel(channel)['next_scan'] > time.time() + 3600 * 24 * 365
    assert store.claim_scan() is None
    assert store.retry_auth_failures() == 2
    assert store.job(job['id'])['status'] == 'queued'
    assert store.manual_job(manual_id)['status'] == 'queued'
    assert store.channel(channel)['next_scan'] == 0


def test_cancel_retry_and_active_process_race(client):
    store = client.app.state.store
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    engine = client.app.state.engine
    engine.active_jobs[('channel', job['id'])] = threading.Event()
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    assert engine.active_jobs[('channel', job['id'])].is_set()
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 409
    assert client.delete(f'/api/channels/{channel}').status_code == 409
    engine.active_jobs.clear()
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    assert store.job(job['id'])['attempts'] == 0
    assert store.job(job['id'])['status'] == 'queued'


def test_unread_api_clears_one_job_or_whole_channel(client):
    store = client.app.state.store
    channel = add(store, 2)
    store.finish_scan(channel, videos(2, 1))
    jobs = store.jobs()
    for job in jobs:
        store.update_job(job['id'], status='completed', unread=1)

    response = client.post(f"/api/jobs/{jobs[0]['id']}/read")
    assert response.status_code == 200
    assert store.job(jobs[0]['id'])['unread'] == 0
    assert store.channels()[0]['unread_count'] == 1

    response = client.post(f'/api/channels/{channel}/read')
    assert response.status_code == 200
    assert response.json()['cleared'] == 1
    assert store.channels()[0]['unread_count'] == 0
    assert client.post('/api/jobs/999999/read').status_code == 404
    assert client.post('/api/channels/999999/read').status_code == 404


def test_cancel_one_active_job_does_not_cancel_another(client):
    store = client.app.state.store
    channel = add(store, 2)
    store.finish_scan(channel, videos(2, 1))
    jobs = store.jobs()
    engine = client.app.state.engine
    first, second = jobs[0]['id'], jobs[1]['id']
    engine.active_jobs[('channel', first)] = threading.Event()
    engine.active_jobs[('channel', second)] = threading.Event()
    assert client.post(f'/api/jobs/{first}/cancel').status_code == 200
    assert engine.active_jobs[('channel', first)].is_set()
    assert not engine.active_jobs[('channel', second)].is_set()


def test_clear_finished_jobs_keeps_active_tasks_and_downloaded_files(client, tmp_path):
    store = client.app.state.store
    channel = add(store, 3)
    store.finish_scan(channel, videos(3, 2, 1))
    jobs = store.jobs()
    downloaded = tmp_path / '已下载.mp4'
    downloaded.write_bytes(b'video')
    store.update_job(jobs[0]['id'], status='completed', filepath=str(downloaded))
    store.update_job(jobs[1]['id'], status='failed', error='失败')
    manual_id = store.add_manual_job('abcdefghijk', '已取消任务', '作者', 'mp4', 720, str(tmp_path))
    active_manual_id = store.add_manual_job('lmnopqrstuv', '等待任务', '作者', 'mp4', 720, str(tmp_path))
    store.update_manual_job(manual_id, status='cancelled')

    response = client.delete('/api/jobs')

    assert response.status_code == 200
    assert response.json() == {'channel': 2, 'manual': 1, 'total': 3}
    assert [job['status'] for job in store.jobs()] == ['queued']
    assert [job['id'] for job in store.manual_jobs()] == [active_manual_id]
    assert downloaded.read_bytes() == b'video'


def test_open_completed_job_folder_uses_stored_filepath(client, tmp_path, monkeypatch):
    store = client.app.state.store
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    downloaded = tmp_path / '频道' / '视频.mp4'
    downloaded.parent.mkdir()
    downloaded.write_bytes(b'video')
    store.update_job(job['id'], status='completed', filepath=str(downloaded))
    opened = []
    monkeypatch.setattr('app.main.open_file_location', lambda path: opened.append(path))

    response = client.post(f"/api/jobs/{job['id']}/open-folder")

    assert response.status_code == 200
    assert opened == [str(downloaded)]


def test_open_job_folder_rejects_missing_file(client, tmp_path):
    store = client.app.state.store
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    store.update_job(job['id'], status='completed', filepath=str(tmp_path / 'missing.mp4'))
    assert client.post(f"/api/jobs/{job['id']}/open-folder").status_code == 404


def test_cannot_delete_scanning_channel(client):
    store = client.app.state.store
    channel = add(store)
    store.claim_scan()
    assert client.delete(f'/api/channels/{channel}').status_code == 409


def test_instance_lock(tmp_path):
    first = InstanceLock(tmp_path / 'instance.lock')
    second = InstanceLock(tmp_path / 'instance.lock')
    first.acquire()
    try:
        with pytest.raises(RuntimeError): second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


def test_real_subprocess_progress_and_final_file(store, tmp_path, monkeypatch):
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    job = store.claim_next_job()
    output = tmp_path / '视频.mp4'
    script = tmp_path / 'fake_downloader.py'
    script.write_text('import json\nfrom pathlib import Path\n'
        + f'path = {str(output)!r}\n'
        + 'print(\'__PROGRESS__\' + json.dumps({"total_bytes":100,"downloaded_bytes":50,"speed":1024,"eta":1}))\n'
        + 'Path(path).write_bytes(b"test video")\n'
        + 'print("__FILE__" + json.dumps(path))\n',encoding='utf-8')
    monkeypatch.setattr('app.engine.diagnostics',lambda:{'ffmpeg':True,'ffprobe':True,'node':True,'ejs':True})
    monkeypatch.setattr('app.engine.download_command',lambda *_, **kwargs:[sys.executable,'-u',str(script)])
    result = Engine(store).download(job,Settings(output_dir=str(tmp_path)).model_dump())
    assert Path(result) == output
    assert store.job(job['id'])['progress'] == 50


def test_scanner_rejects_partial_response(store, tmp_path, monkeypatch):
    channel_id = add(store)
    channel = store.channel(channel_id)
    engine = Engine(store)
    script = tmp_path / 'scan.py'
    script.write_text('print(\'{"entries":[null]}\')',encoding='utf-8')
    original_spawn = engine.spawn
    monkeypatch.setattr(engine,'spawn',lambda args:original_spawn([sys.executable,str(script)]))
    with pytest.raises(RuntimeError,match='不完整'):
        engine.scan_channel(channel,store.settings())
    assert not store.channel(channel_id)['initialized']


@pytest.mark.parametrize('initialized,full,depth,expected', [
    (False, False, 50, None), (True, False, 50, '1:50'),
    (True, False, 300, '1:300'), (True, True, 50, None), (True, False, 0, None),
])
def test_scan_depth_passes_playlist_limit(store, monkeypatch, initialized, full, depth, expected):
    engine = Engine(store)
    channel = store.channel(add(store))
    channel.update(initialized=initialized, full_scan=full)
    captured = []
    def fail_spawn(args):
        captured.extend(args)
        raise RuntimeError('测试命令')
    monkeypatch.setattr(engine, 'spawn', fail_spawn)
    with pytest.raises(RuntimeError, match='测试命令'):
        engine.scan_channel(channel, {**store.settings(), 'scan_depth':depth})
    if expected:
        assert captured[captured.index('--playlist-items') + 1] == expected
    else:
        assert '--playlist-items' not in captured


def test_scan_settings_upgrade_once_and_validate(client, tmp_path):
    store = client.app.state.store
    settings = store.settings()
    assert (settings['concurrent_scans'], settings['scan_interval_seconds'],
            settings['scan_depth'], settings['cooldown_minutes']) == (1, 15, 50, 15)
    with store.connect() as db:
        db.execute('UPDATE settings SET value=?', (json.dumps({'scan_depth': 0, 'paused': True}),))
    migrated = Store(store.path).settings()
    assert migrated['scan_depth'] == 50 and migrated['paused']
    migrated.update(scan_depth=0, concurrent_scans=2, scan_interval_seconds=40, cooldown_minutes=10,
                    output_dir=str(tmp_path), manual_output_dir=str(tmp_path))
    assert client.put('/api/settings', json=migrated).status_code == 200
    assert Store(store.path).settings() == migrated
    for key, invalid in [('concurrent_scans', 3), ('scan_interval_seconds', 0), ('cooldown_minutes', 61)]:
        assert client.put('/api/settings', json={**migrated, key: invalid}).status_code == 422


def test_scan_all_is_atomic_and_progress_survives_restart(client, monkeypatch):
    store = client.app.state.store
    ids = store.add_channels([ChannelCreate(url=f'@scan{i}') for i in range(4)])
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    assert client.post('/api/scan?full=true').json()['queued'] == 4
    assert client.post('/api/scan').status_code == 409
    first = store.claim_scan()
    assert first['full_scan'] and first['id'] == ids[0]
    now += 15
    assert store.claim_scan() is None
    store.finish_scan(ids[0], videos(1))
    assert client.post(f'/api/channels/{ids[0]}/scan').status_code == 409
    assert store.claim_scan()['id'] == ids[1]
    store = Store(store.path)
    store.recover()
    assert store.claim_scan() is None
    now += 15
    assert store.claim_scan()['full_scan']
    store.scan_error(ids[1], '测试失败')
    store.remove_channel(ids[2])
    status = client.get('/api/state').json()['scan']
    assert (status['remaining'], status['done'], status['failed']) == (1, 2, 1)
    now += 15
    assert store.claim_scan()['id'] == ids[3]
    store.finish_scan(ids[3], videos(1))
    assert store.scan_status()['remaining'] == 0
    assert client.post(f'/api/channels/{ids[0]}/scan').status_code == 200
    now += 15
    assert not store.claim_scan()['full_scan']


def test_selected_scan_is_atomic_and_only_queues_checked_channels(client):
    store = client.app.state.store
    ids = store.add_channels([ChannelCreate(url=f'@pick{i}') for i in range(3)])
    for cid in ids:
        store.finish_scan(cid, videos(1))
    for bad in [[], [ids[0], ids[0]], [0]]:
        assert client.post('/api/scan-plans', json={'channel_ids':bad}).status_code == 422
    assert client.post('/api/scan-plans', json={'channel_ids':[ids[0], 999]}).status_code == 409
    assert store.scan_status()['remaining'] == 0
    selected = [ids[0], ids[2]]
    response = client.post('/api/scan-plans', json={'channel_ids':selected})
    assert response.json() == {'queued': 2}
    assert {c['id'] for c in store.channels() if c['full_scan']} == set(selected)
    assert client.post('/api/scan-plans', json={'channel_ids':selected}).status_code == 409


@pytest.mark.parametrize('timing,days', [('once', 0), ('daily', 1), ('weekly', 7)])
def test_timed_scan_survives_restart_and_skips_missed_intervals(client, monkeypatch, timing, days):
    store = client.app.state.store
    ids = store.add_channels([ChannelCreate(url=f'@plan{i}') for i in range(2)])
    for cid in ids:
        store.finish_scan(cid, videos(1))
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    start = now + 600
    payload = dict(channel_ids=ids, timing=timing, start_at=start, full=False)
    assert client.post('/api/scan-plans', json={**payload, 'start_at': now-1}).status_code == 422
    plan_id = client.post('/api/scan-plans', json=payload).json()['id']
    assert client.get('/api/state').json()['scan_plans'][0]['channel_ids'] == ids
    store = Store(store.path)
    store.recover()
    assert store.claim_scan() is None
    store.update_channel(ids[1], ChannelEdit(name='paused', interval_minutes=60, format='mp4',
                                            resolution=720, enabled=False))
    now = start + 2 * days * 86400 + 10
    assert store.claim_scan({**store.settings(), 'paused': True}) is None
    assert store.scan_plans()[0]['next_run'] == start
    job = store.claim_scan()
    assert job['id'] == ids[0] and not job['full_scan']
    assert store.scan_status()['remaining'] == 1
    if days:
        assert store.scan_plans()[0]['next_run'] == start + 3 * days * 86400
        # Advancing several days also expires the original 24-hour login.
        assert client.post('/api/auth/login', json={'username':'keeper','password':'keeper'}).status_code == 200
        assert client.delete(f'/api/scan-plans/{plan_id}').status_code == 200
    assert store.scan_plans() == []
    assert client.delete(f'/api/scan-plans/{plan_id}').status_code == 404
    store.finish_scan(ids[0], videos(1))
    now += 30
    assert store.claim_scan() is None


def test_overlapping_plans_defer_during_cooldown_and_merge(client, monkeypatch):
    store = client.app.state.store
    cid = add(store)
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    for full in [False, True]:
        response = client.post('/api/scan-plans', json=dict(channel_ids=[cid], timing='once',
                                                         start_at=now+30, full=full))
        assert response.status_code == 201
    store.rate_limited(1)
    now += 31
    assert store.claim_scan() is None and len(store.scan_plans()) == 2
    now += 30
    assert store.claim_scan()['full_scan']
    assert store.scan_status()['remaining'] == 1
    assert store.scan_plans() == []


def test_automatic_scans_share_spacing_and_concurrency(store, monkeypatch):
    ids = store.add_channels([ChannelCreate(url=f'@scan{i}') for i in range(3)])
    store.save_settings({**store.settings(), 'concurrent_scans': 2})
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    assert store.claim_scan()['id'] == ids[0]
    now += 14
    assert store.claim_scan() is None
    now += 1
    assert store.claim_scan()['id'] == ids[1]
    now += 15
    assert store.claim_scan() is None
    store.finish_scan(ids[0], videos(1))
    assert store.claim_scan()['id'] == ids[2]


def test_429_blocks_new_work_and_preserves_scan(client, monkeypatch):
    store, engine = client.app.state.store, client.app.state.engine
    channel = add(store)
    store.request_scan(channel, full=True)
    store.add_manual_job('12345678901', 'video', '', 'mp4', 720, 'downloads')
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)

    def limited(*args):
        engine.stop_event.set()
        raise RuntimeError('HTTP Error 429: Too Many Requests')

    monkeypatch.setattr(engine, 'scan_channel', limited)
    engine.scan_loop()
    assert not store.channel(channel)['scanning']
    assert store.scan_status()['remaining'] == 1
    assert store.cooldown_until() == now + 900
    assert client.post('/api/scan').status_code == 429
    assert client.post('/api/manual/inspect', json={'url':'https://youtu.be/abcdefghijk'}).status_code == 429
    assert store.claim_next_job() is None and store.claim_scan() is None
    assert store.rate_limited(15) == now + 900
    store = Store(store.path)
    store.recover()
    for minutes in [30, 60, 60]:
        now = store.cooldown_until()
        assert store.rate_limited(15) == now + minutes * 60
    now = store.cooldown_until() + 3600
    assert store.claim_scan()['full_scan']
    assert store.claim_next_job()['kind'] == 'manual'
    assert store.rate_limited(15) == now + 900


@pytest.mark.parametrize('loop', ['scan', 'download'])
def test_transient_settings_error_does_not_kill_worker(store, monkeypatch, loop):
    engine = Engine(store)
    original = store.settings
    attempts = 0
    def flaky_settings():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError('数据库暂时不可用')
        engine.stop_event.set()
        return original()
    monkeypatch.setattr(store, 'settings', flaky_settings)
    if loop == 'scan':
        engine.scan_loop()
    else:
        engine.download_loop()
    assert attempts == 2


def test_worker_failure_backoff_and_retry_exhaustion(store, monkeypatch):
    channel = add(store, 1)
    store.finish_scan(channel,videos(1))
    engine = Engine(store)
    settings = store.settings(); settings['retries'] = 1; store.save_settings(settings)
    def fail(*args):
        engine.stop_event.set()
        raise RuntimeError('模拟网络故障')
    monkeypatch.setattr(engine,'download',fail)
    engine.download_loop()
    job = store.jobs()[0]
    assert job['status'] == 'retrying'
    assert job['available_at'] > time.time()
    store.update_job(job['id'],available_at=0)
    engine.stop_event.clear()
    engine.download_loop()
    assert store.job(job['id'])['status'] == 'failed'


def test_successful_subscription_download_is_marked_unread(store, tmp_path, monkeypatch):
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    engine = Engine(store)
    downloaded = tmp_path / 'downloaded.mp4'
    downloaded.write_bytes(b'video')

    def succeed(*args):
        engine.stop_event.set()
        return str(downloaded)

    monkeypatch.setattr(engine, 'download', succeed)
    engine.download_loop()
    job = store.jobs()[0]
    assert job['status'] == 'completed'
    assert job['unread'] == 1
    assert store.channels()[0]['unread_count'] == 1


@pytest.mark.parametrize('source,fmt', [('single', 'mp4'), ('channel_batch', 'mp3')])
def test_new_manual_downloads_are_unread_until_acknowledged(store, tmp_path, monkeypatch, source, fmt):
    video = {'id': '12345678901', 'title': '测试视频'}
    if source == 'single':
        job_id = store.add_manual_job(video['id'], video['title'], '频道', fmt, 720, str(tmp_path))
    else:
        batch = store.add_batch_channel_jobs([video], '频道', fmt, 0, str(tmp_path))
        job_id, = batch['ids']
    assert store.manual_job(job_id)['unread'] == 0
    engine = Engine(store)

    def finish(*args):
        engine.stop_event.set()
        return str(tmp_path / f'video.{fmt}')

    monkeypatch.setattr(engine, 'download', finish)
    engine.download_loop()
    job = store.manual_job(job_id)
    assert (job['status'], job['unread']) == ('completed', 1)
    store.mark_job_read(job_id, manual=True)
    assert Store(store.path).manual_job(job_id)['unread'] == 0


def test_worker_does_not_retry_rotated_cookies(store, monkeypatch):
    channel = add(store, 1)
    store.finish_scan(channel, videos(1))
    engine = Engine(store)
    def fail(*args):
        engine.stop_event.set()
        raise RuntimeError('The provided YouTube account cookies are no longer valid. They have likely been rotated in the browser.')
    monkeypatch.setattr(engine, 'download', fail)
    engine.download_loop()
    job = store.jobs()[0]
    assert job['status'] == 'failed'
    assert job['stage'] == 'Cookies 已失效，等待重新导入'
    assert job['error'].startswith('Cookies 已失效')


def test_download_concurrency_limit(store, tmp_path, monkeypatch):
    channel = add(store, 3)
    store.finish_scan(channel, videos(3, 2, 1))
    settings = store.settings()
    settings['concurrent_downloads'] = 2
    store.save_settings(settings)
    engine = Engine(store)
    current = 0
    highest = 0
    lock = threading.Lock()
    def fake_download(job, _settings):
        nonlocal current, highest
        with lock:
            current += 1
            highest = max(highest, current)
        time.sleep(0.2)
        with lock:
            current -= 1
        path = tmp_path / f"{job['video_id']}.mp4"
        path.write_bytes(b'video')
        return str(path)
    monkeypatch.setattr(engine, 'download', fake_download)
    engine.start()
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and store.stats()['completed'] < 3:
            time.sleep(0.05)
        assert store.stats()['completed'] == 3
        assert highest == 2
    finally:
        engine.stop()


def test_scheduler_end_to_end_with_fake_youtube(store, tmp_path, monkeypatch):
    store.save_settings({**store.settings(), 'scan_interval_seconds': 1})
    channel = add(store)
    engine = Engine(store)
    snapshot = videos(1)
    monkeypatch.setattr(engine,'scan_channel',lambda *_:(snapshot.copy(),'自动化频道'))
    def fake_download(job, settings):
        path = tmp_path / (job['video_id'] + '.mp4'); path.write_bytes(b'video'); return str(path)
    monkeypatch.setattr(engine,'download',fake_download)
    def wait_for(predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate(): return
            time.sleep(.05)
        pytest.fail('Timed out waiting for scheduler')
    engine.start()
    try:
        wait_for(lambda: store.channel(channel)['initialized'])
        assert store.jobs() == []
        snapshot.insert(0,videos(2)[0]); store.request_scan(channel)
        wait_for(lambda: store.stats()['completed'] == 1)
        store.request_scan(channel)
        wait_for(lambda: store.channel(channel)['next_scan'] > time.time())
        assert len(store.jobs()) == 1
    finally:
        engine.stop()


def test_page_and_assets(client):
    assert '频道收藏站' in client.get('/').text
    for path in ['/app.js','/style.css','/favicon.svg']:
        assert client.get(path).status_code == 200
    assert client.get('/').headers['content-security-policy'].startswith("default-src 'self'")


def test_runtime_check_and_upgrade_endpoints(client, monkeypatch):
    report = {'checked_at': 1, 'usable': True, 'missing': [], 'updates': [],
              'components': [], 'lookup_errors': []}
    monkeypatch.setattr('app.main.check_runtime_environment', lambda: report)
    monkeypatch.setattr('app.main.upgrade_runtime_components',
                        lambda: {'changed': False, 'message': '已是最新版本', 'environment': report})
    assert client.post('/api/runtime/check').json() == report
    response = client.post('/api/runtime/upgrade')
    assert response.status_code == 200
    assert response.json()['environment'] == report


def test_cookie_source_is_never_modified(tmp_path):
    source = tmp_path / 'cookies.txt'; source.write_text('# Netscape HTTP Cookie File\n')
    settings = Settings(cookies_file=str(source)).model_dump()
    with isolated_cookies(settings) as copied:
        copied_path = Path(copied['cookies_file'])
        assert copied_path != source
        copied_path.write_text('mutated by downloader')
    assert source.read_text() == '# Netscape HTTP Cookie File\n'
    assert not copied_path.exists()


def test_shutdown_callback(client):
    called = []
    client.app.state.request_shutdown = lambda: called.append(True)
    assert client.post('/api/shutdown').status_code == 200
    assert called == [True]


def test_shutdown_allows_marked_loopback_request_without_login(tmp_path):
    app = create_app(tmp_path / 'local-shutdown', run_engine=False)
    called = []
    app.state.request_shutdown = lambda: called.append(True)
    with TestClient(app, base_url='http://127.0.0.1:8765',
                    client=('127.0.0.1', 50000)) as local_client:
        assert local_client.post('/api/shutdown').status_code == 401
        assert local_client.post('/api/shutdown',
                                 headers={'X-Local-Request': '1'}).status_code == 200
    assert called == [True]


def test_shutdown_still_requires_login_for_non_loopback_client(tmp_path):
    app = create_app(tmp_path / 'remote-shutdown', run_engine=False)
    app.state.request_shutdown = lambda: None
    with TestClient(app, base_url='http://127.0.0.1:8765',
                    client=('192.168.1.20', 50000),
                    headers={'X-Local-Request': '1'}) as remote_client:
        assert remote_client.post('/api/shutdown').status_code == 401


def test_restart_callback_and_instance_id(client):
    called = []
    before = client.get('/api/state').json()['instance_id']
    assert client.get('/api/health').json()['instance_id'] == before
    assert client.post('/api/restart').status_code == 503
    client.app.state.request_restart = lambda: called.append(True)
    assert client.post('/api/restart').status_code == 200
    assert called == [True]
