from pathlib import Path
import json
import sqlite3
import threading
import time

import pytest

from app.models import ChannelCreate
from app.storage import channel_directory, safe_channel_name
from app.store import Store


def test_existing_database_adds_unread_column_without_old_notifications(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.execute('''CREATE TABLE jobs (
            id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, video_id TEXT NOT NULL,
            title TEXT NOT NULL, format TEXT NOT NULL, resolution INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'completed', progress REAL NOT NULL DEFAULT 100,
            stage TEXT NOT NULL DEFAULT '', speed TEXT NOT NULL DEFAULT '', eta TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, finished_at REAL, error TEXT NOT NULL DEFAULT '',
            filepath TEXT NOT NULL DEFAULT '', UNIQUE(channel_id, video_id))''')
        db.execute("INSERT INTO jobs (channel_id,video_id,title,format,resolution,created_at) VALUES (1,'abcdefghijk','旧视频','mp4',1080,0)")

    store = Store(path)
    assert store.job(1)['unread'] == 0


def test_channel_names_flow_from_queue_to_directory(tmp_path):
    store = Store(tmp_path / 'test.db')
    cid = store.add_channels([ChannelCreate(url='@sample',name='测试频道 BLUE TV',initial_count=1)])[0]
    store.finish_scan(cid,[{'id':'abcdefghijk','title':'视频'}])
    job = store.claim_next_job()
    folder = channel_directory(tmp_path / 'downloads',job['channel_name'],job['channel_id'])
    assert folder.name == '测试频道 BLUE TV'
    (folder / 'video.mp4').write_bytes(b'video')
    assert channel_directory(tmp_path / 'downloads',job['channel_name'],cid) == folder
    assert (folder / 'video.mp4').read_bytes() == b'video'


@pytest.mark.parametrize('name', ['../../outside', 'CON', 'NUL.mp4', 'COM1', ' . ', 'a:b/c\\d*e?f', '频道' * 100])
def test_windows_names_stay_inside_root(tmp_path, name):
    folder = channel_directory(tmp_path, name, 1)
    assert folder.parent == tmp_path
    assert len(folder.name) <= 71
    assert folder.name not in ('CON', 'NUL.mp4', 'COM1', '.', '..')
    assert not any(c in folder.name for c in '<>:"/\\|?*')


def test_same_name_and_unowned_directory_are_not_merged(tmp_path):
    first = channel_directory(tmp_path, '同名频道', 1)
    second = channel_directory(tmp_path, '同名频道', 2)
    assert first.name == '同名频道'
    assert second.name == '同名频道 [2]'
    assert channel_directory(tmp_path, '同名频道', 2) == second
    (tmp_path / '已有文件夹').mkdir()
    assert channel_directory(tmp_path, '已有文件夹', 3).name == '已有文件夹 [3]'


def test_readded_channel_reuses_folder_by_stable_url(tmp_path):
    url = 'https://www.youtube.com/@same-channel'
    original = channel_directory(tmp_path, '同一频道', 4, url)
    assert channel_directory(tmp_path, '同一频道', 7, url) == original
    owner = json.loads((original / '.channel-keeper.json').read_text(encoding='utf-8'))
    assert owner == {'channel_id': 7, 'channel_key': url}

    other = channel_directory(tmp_path, '同一频道', 8,
                              'https://www.youtube.com/@different-channel')
    assert other.name == '同一频道 [8]'


def test_legacy_marker_is_upgraded_for_current_subscription(tmp_path):
    folder = channel_directory(tmp_path, '旧目录', 3)
    url = 'https://www.youtube.com/@legacy'
    assert channel_directory(tmp_path, '旧目录', 3, url) == folder
    owner = json.loads((folder / '.channel-keeper.json').read_text(encoding='utf-8'))
    assert owner == {'channel_id': 3, 'channel_key': url}


def test_concurrent_workers_use_one_channel_directory(tmp_path, monkeypatch):
    original_mkdir = Path.mkdir
    target = tmp_path / '并发频道'
    def delayed_mkdir(path, *args, **kwargs):
        result = original_mkdir(path, *args, **kwargs)
        if path == target:
            time.sleep(0.1)
        return result
    monkeypatch.setattr(Path, 'mkdir', delayed_mkdir)
    folders = []
    threads = [threading.Thread(target=lambda: folders.append(channel_directory(tmp_path, '并发频道', 7)))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert folders == [target] * 8
    assert not (tmp_path / '并发频道 [7]').exists()
