import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.engine import Engine, Interrupted
from app.main import create_app
from app.models import BatchChannelScan, ChannelCreate, playlist_url
from app.store import Store


PLAYLIST = 'PLabcdefghijk1234567890'
URL = 'https://www.youtube.com/playlist?list=' + PLAYLIST


@pytest.mark.parametrize('url', [URL, 'youtube.com/playlist?list=' + PLAYLIST,
    'https://m.youtube.com/watch?v=abcdefghijk&list=' + PLAYLIST + '&index=2',
    'https://youtu.be/abcdefghijk?list=' + PLAYLIST])
def test_playlist_url_is_canonical(url):
    assert playlist_url(url) == URL
    assert BatchChannelScan(url=url, source='playlist').url == URL


def test_playlist_does_not_inherit_previous_shorts_tab():
    assert BatchChannelScan(url=URL, source='playlist', tab='shorts').tab == 'videos'


@pytest.mark.parametrize('url', [
    'https://evil.example/playlist?list=' + PLAYLIST,
    'http://youtube.com/playlist?list=' + PLAYLIST,
    'https://youtube.com.evil.example/playlist?list=' + PLAYLIST,
    'https://name@youtube.com/playlist?list=' + PLAYLIST,
    'https://youtube.com:8888/playlist?list=' + PLAYLIST,
    'https://youtube.com/playlist?list=' + PLAYLIST + '&list=PLother123456',
    'https://youtube.com/playlist?list=../../secrets',
    'https://youtube.com/@channel?list=' + PLAYLIST,
    'https://youtube.com/playlist?list=RDabcdefghijk',
    'https://youtube.com/watch?v=abcdefghijk',
])
def test_playlist_url_rejects_invalid_sources(url):
    with pytest.raises(ValueError):
        playlist_url(url)


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'data', run_engine=False)
    with TestClient(app, base_url='http://127.0.0.1:8765',
                    headers={'X-Local-Request': '1'}) as client:
        assert client.post('/api/auth/login', json={'username':'keeper', 'password':'keeper'}).status_code == 200
        settings = app.state.store.settings()
        settings['manual_output_dir'] = str(tmp_path / 'downloads')
        app.state.store.save_settings(settings)
        yield client


def fake_playlist(count=205):
    return {'channel_name': '我的播放列表', 'entries': [
        {'id': f'{i:011d}', 'title': f'视频 {i}'} for i in range(count)],
        'next_start': 0, 'has_more': False, 'skipped_unavailable': 2}


def scan(client, monkeypatch, count=205):
    calls = []
    monkeypatch.setattr(client.app.state.engine, 'inspect_playlist',
                        lambda url, settings: calls.append(url) or fake_playlist(count))
    response = client.post('/api/batch-channel/scan', json={'url':URL, 'source':'playlist'})
    assert response.status_code == 200
    assert calls == [URL]
    assert response.json()['source'] == 'playlist'
    assert response.json()['has_more'] is False
    assert response.json()['skipped_unavailable'] == 2
    return response.json()['token']


def test_all_playlist_entries_are_queued_with_deduplication(client, monkeypatch):
    token = scan(client, monkeypatch)
    endpoint = f'/api/batch-channel/{token}/jobs'
    result = client.post(endpoint, json={'all_videos':True, 'format':'mkv', 'resolution':1440})
    assert result.status_code == 201
    assert result.json()['added'] == 205  # Includes entries beyond the 200-row UI limit.
    assert Path(result.json()['output_dir']).name == '我的播放列表'
    store = client.app.state.store
    with store.connect() as db:
        jobs = list(db.execute('select * from manual_jobs order by id'))
    assert len(jobs) == 205
    assert all(j['source_type'] == 'playlist_batch' and j['resolution'] == 1440
               and j['format'] == 'mkv' for j in jobs)
    again = client.post(endpoint, json={'all_videos':True})
    assert again.json()['added'] == 0 and again.json()['skipped'] == 205
    assert store.channels() == []


def test_whole_playlist_is_not_capped_at_channel_scan_limit(client, monkeypatch):
    token = scan(client, monkeypatch, count=5001)
    result = client.post(f'/api/batch-channel/{token}/jobs', json={'all_videos':True})
    assert result.status_code == 201 and result.json()['added'] == 5001


def test_playlist_completion_and_read_are_independent_of_subscription(client, monkeypatch):
    store, engine = client.app.state.store, client.app.state.engine
    token = scan(client, monkeypatch, 1)
    queued = client.post(f'/api/batch-channel/{token}/jobs', json={'all_videos': True})
    job_id, = queued.json()['ids']
    assert store.manual_job(job_id)['unread'] == 0

    def finish(*args):
        engine.stop_event.set()
        return 'video.mp4'

    monkeypatch.setattr(engine, 'download', finish)
    engine.download_loop()
    job = client.get('/api/state').json()['manual_jobs'][0]
    assert (job['status'], job['unread']) == ('completed', 1)

    channel, = store.add_channels([ChannelCreate(url='@sample', initial_count=1)])
    store.finish_scan(channel, [{'id': '12345678901', 'title': '订阅视频'}])
    assert store.jobs()[0]['id'] == job_id
    store.update_job(job_id, status='completed', unread=1)
    assert client.post(f'/api/manual/jobs/{job_id}/read').status_code == 200
    assert client.post('/api/manual/jobs/999/read').status_code == 404
    assert store.job(job_id)['unread'] == 1
    assert Store(store.path).manual_job(job_id)['unread'] == 0


def test_existing_completed_playlist_jobs_get_a_reminder_once(tmp_path):
    store = Store(tmp_path / 'legacy.db')
    with store.connect() as db:
        db.execute('ALTER TABLE manual_jobs DROP COLUMN unread')
        for i, (source, status) in enumerate([
            ('playlist_batch', 'completed'), ('playlist_batch', 'queued'),
            ('playlist_batch', 'failed'), ('channel_batch', 'completed'), ('single', 'completed'),
        ], start=1):
            db.execute("""INSERT INTO manual_jobs
                (id,video_id,title,format,resolution,created_at,output_dir,source_type,status)
                VALUES (?,?,'video','mp4',1080,0,'downloads',?,?)""", (i, str(i), source, status))
    store = Store(store.path)
    assert {job['id'] for job in store.manual_jobs() if job['unread']} == {1}
    store.mark_job_read(1, manual=True)
    assert Store(store.path).manual_job(1)['unread'] == 0


def test_playlist_selection_must_belong_to_scan(client, monkeypatch):
    token = scan(client, monkeypatch, 2)
    endpoint = f'/api/batch-channel/{token}/jobs'
    assert client.post(endpoint, json={'video_ids':['abcdefghijk']}).status_code == 400
    assert client.post(endpoint, json={}).status_code == 422
    assert client.post(endpoint, json={'all_videos':True, 'video_ids':['00000000000']}).status_code == 422
    response = client.post(endpoint, json={'video_ids':['00000000001'], 'format':'mp3', 'resolution':0})
    assert response.status_code == 201 and response.json()['added'] == 1


def test_playlist_scan_is_session_bound_and_expires(client, monkeypatch):
    token = scan(client, monkeypatch, 1)
    endpoint = f'/api/batch-channel/{token}/jobs'
    other = client.app.state.store.create_session()
    with TestClient(client.app, base_url='http://127.0.0.1:8765',
                    headers={'X-Local-Request':'1'}, cookies={'keeper_session':other}) as browser:
        assert browser.post(endpoint, json={'all_videos':True}).status_code == 404
    client.app.state.batch_channel_scans[token]['updated_at'] = time.time() - 1801
    assert client.post(endpoint, json={'all_videos':True}).status_code == 404


def test_empty_or_failed_playlist_does_not_create_jobs(client, monkeypatch):
    token = scan(client, monkeypatch, 0)
    assert client.post(f'/api/batch-channel/{token}/jobs', json={'all_videos':True}).status_code == 400
    def fail(*args):
        raise RuntimeError('网络读取失败')
    monkeypatch.setattr(client.app.state.engine, 'inspect_playlist', fail)
    assert client.post('/api/batch-channel/scan', json={'url':URL, 'source':'playlist'}).status_code == 400
    assert client.app.state.store.manual_jobs() == []
    assert client.app.state.batch_channel_scans[token]['entries'] == []


def test_channel_scan_cannot_claim_whole_playlist(client, monkeypatch):
    monkeypatch.setattr(client.app.state.engine, 'inspect_channel_page',
                        lambda *args, **kwargs: fake_playlist(2))
    token = client.post('/api/batch-channel/scan', json={'url':'@sample'}).json()['token']
    assert client.post(f'/api/batch-channel/{token}/jobs', json={'all_videos':True}).status_code == 400


def test_playlist_parser_reads_entire_list_and_filters_placeholders(tmp_path, monkeypatch):
    script = tmp_path / 'playlist.py'
    data = {'title':'列表 <测试>', 'entries': [
        {'id':'abcdefghijk','title':'视频 1'}, {'id':'abcdefghijk','title':'重复视频'},
        {'id':'12345678901','title':'视频 2'},
        {'id':'00000000000','title':'[Deleted video]'},
        {'id':'00000000001','title':'[Private video]'},
        {'id':'00000000002','title':'直播','live_status':'is_live'}]}
    script.write_text('print(' + repr(json.dumps(data)) + ')', encoding='utf-8')
    engine, calls = Engine(None), []
    original = engine.spawn
    def spawn(args):
        calls.append(args)
        return original([sys.executable, str(script)])
    monkeypatch.setattr(engine, 'spawn', spawn)
    result = engine.inspect_playlist(URL, {'proxy':'', 'cookies_file':''})
    assert [e['id'] for e in result['entries']] == ['abcdefghijk', '12345678901']
    assert result['skipped_unavailable'] == 3
    assert '--playlist-items' not in calls[0] and '--yes-playlist' in calls[0]
    assert calls[0][-1] == URL and result['has_more'] is False


def test_partial_playlist_and_stop_are_not_accepted(tmp_path, monkeypatch):
    script = tmp_path / 'incomplete.py'
    script.write_text("print('{\"entries\":[null]}')", encoding='utf-8')
    engine = Engine(None)
    original = engine.spawn
    monkeypatch.setattr(engine, 'spawn', lambda args: original([sys.executable,str(script)]))
    with pytest.raises(RuntimeError, match='不完整'):
        engine.inspect_playlist(URL, {'proxy':'', 'cookies_file':''})
    engine.stop_event.set()
    with pytest.raises(Interrupted):
        engine.inspect_playlist(URL, {'proxy':'', 'cookies_file':''})
