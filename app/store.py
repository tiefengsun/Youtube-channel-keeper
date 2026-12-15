from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

from .models import Settings
from .auth import new_password_record, verify_password


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS admin_auth (
                    id INTEGER PRIMARY KEY CHECK(id=1), username TEXT NOT NULL,
                    salt BLOB NOT NULL, password_hash BLOB NOT NULL,
                    must_change INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS channels (
                    id INTEGER PRIMARY KEY, url TEXT NOT NULL, name TEXT NOT NULL,
                    interval_minutes INTEGER NOT NULL, format TEXT NOT NULL, resolution INTEGER NOT NULL,
                    tab TEXT NOT NULL, initial_count INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    initialized INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
                    last_scan REAL, next_scan REAL NOT NULL DEFAULT 0,
                    scanning INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
                    UNIQUE(url, tab)
                );
                CREATE TABLE IF NOT EXISTS videos (
                    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    video_id TEXT NOT NULL, title TEXT NOT NULL, discovered_at REAL NOT NULL,
                    PRIMARY KEY(channel_id, video_id)
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    video_id TEXT NOT NULL, title TEXT NOT NULL, format TEXT NOT NULL, resolution INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', progress REAL NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT '', speed TEXT NOT NULL DEFAULT '', eta TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, finished_at REAL, error TEXT NOT NULL DEFAULT '',
                    filepath TEXT NOT NULL DEFAULT '', unread INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(channel_id, video_id)
                );
                CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, available_at);
                CREATE TABLE IF NOT EXISTS manual_jobs (
                    id INTEGER PRIMARY KEY, video_id TEXT NOT NULL, title TEXT NOT NULL,
                    uploader TEXT NOT NULL DEFAULT '', format TEXT NOT NULL, resolution INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', progress REAL NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT '', speed TEXT NOT NULL DEFAULT '', eta TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, finished_at REAL, error TEXT NOT NULL DEFAULT '',
                    filepath TEXT NOT NULL DEFAULT '', output_dir TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'single', unread INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS manual_jobs_queue ON manual_jobs(status, available_at);
                CREATE TABLE IF NOT EXISTS scan_queue (
                    channel_id INTEGER PRIMARY KEY REFERENCES channels(id) ON DELETE CASCADE,
                    full_scan INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS scan_plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, next_run REAL NOT NULL,
                    timing TEXT NOT NULL, full_scan INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scan_targets (
                    plan_id INTEGER NOT NULL REFERENCES scan_plans(id) ON DELETE CASCADE,
                    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
                    PRIMARY KEY(plan_id, channel_id)
                );
                CREATE TABLE IF NOT EXISTS scheduler (
                    id INTEGER PRIMARY KEY CHECK(id=1), last_start REAL NOT NULL DEFAULT 0,
                    cooldown_until REAL NOT NULL DEFAULT 0, strikes INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
                    all_channels INTEGER NOT NULL DEFAULT 0, last_finish REAL NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO scheduler(id) VALUES (1);
            ''')
            db.execute('BEGIN IMMEDIATE')
            manual_columns = {row['name'] for row in db.execute('PRAGMA table_info(manual_jobs)')}
            if 'source_type' not in manual_columns:
                db.execute("ALTER TABLE manual_jobs ADD COLUMN source_type TEXT NOT NULL DEFAULT 'single'")
            if 'unread' not in manual_columns:
                db.execute('ALTER TABLE manual_jobs ADD COLUMN unread INTEGER NOT NULL DEFAULT 0')
                db.execute("""UPDATE manual_jobs SET unread=1
                    WHERE source_type='playlist_batch' AND status='completed'""")
            job_columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
            if 'unread' not in job_columns:
                db.execute('ALTER TABLE jobs ADD COLUMN unread INTEGER NOT NULL DEFAULT 0')
            db.execute('INSERT OR IGNORE INTO settings VALUES (1, ?)', (Settings().model_dump_json(),))
            saved = json.loads(db.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])
            if 'concurrent_scans' not in saved:
                # Upgrade the previous full-scan default once. Keep custom depth limits.
                if saved.get('scan_depth') == 0:
                    saved['scan_depth'] = Settings().scan_depth
                db.execute('UPDATE settings SET value=? WHERE id=1',
                           (json.dumps({**Settings().model_dump(), **saved}),))
            if not db.execute('SELECT 1 FROM admin_auth WHERE id=1').fetchone():
                salt, digest = new_password_record('keeper')
                db.execute('INSERT OR IGNORE INTO admin_auth VALUES (1, ?, ?, ?, 1)', ('keeper', salt, digest))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def settings(self):
        with self.connect() as db:
            return {**Settings().model_dump(), **json.loads(db.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])}

    def save_settings(self, settings):
        with self.connect() as db:
            db.execute('UPDATE settings SET value=? WHERE id=1', (json.dumps(settings),))

    def auth_info(self):
        with self.connect() as db:
            row = db.execute('SELECT username,must_change FROM admin_auth WHERE id=1').fetchone()
            return {'username': row['username'], 'must_change': bool(row['must_change'])}

    def verify_credentials(self, username, password):
        with self.connect() as db:
            row = db.execute('SELECT username,salt,password_hash FROM admin_auth WHERE id=1').fetchone()
        valid_password = verify_password(password, row['salt'], row['password_hash'])
        return secrets.compare_digest(username.encode('utf-8'), row['username'].encode('utf-8')) and valid_password

    def create_session(self):
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode('ascii')).hexdigest()
        with self.connect() as db:
            db.execute('DELETE FROM sessions WHERE expires_at<=?', (time.time(),))
            db.execute('INSERT INTO sessions VALUES (?,?)', (digest, time.time() + 86400))
        return token

    def session_valid(self, token):
        if not token or len(token) > 128:
            return False
        digest = hashlib.sha256(token.encode('utf-8')).hexdigest()
        with self.connect() as db:
            return db.execute('SELECT 1 FROM sessions WHERE token_hash=? AND expires_at>?',
                              (digest, time.time())).fetchone() is not None

    def revoke_session(self, token):
        if not token:
            return
        digest = hashlib.sha256(token.encode('utf-8')).hexdigest()
        with self.connect() as db:
            db.execute('DELETE FROM sessions WHERE token_hash=?', (digest,))

    def change_credentials(self, current_password, username, new_password):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM admin_auth WHERE id=1').fetchone()
            if not verify_password(current_password, row['salt'], row['password_hash']):
                return False
            if not new_password and username == row['username']:
                raise ValueError('请输入新用户名或新密码')
            salt, digest = (new_password_record(new_password) if new_password else
                            (row['salt'], row['password_hash']))
            db.execute('''UPDATE admin_auth SET username=?,salt=?,password_hash=?,must_change=? WHERE id=1''',
                       (username, salt, digest, 0 if new_password else row['must_change']))
            db.execute('DELETE FROM sessions')
            return True

    def channels(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute('''SELECT c.*, q.full_scan,
                (SELECT COUNT(*) FROM videos v WHERE v.channel_id=c.id) AS video_count,
                (SELECT COUNT(*) FROM jobs j WHERE j.channel_id=c.id
                    AND j.status='completed' AND j.unread=1) AS unread_count
                FROM channels c LEFT JOIN scan_queue q ON q.channel_id=c.id ORDER BY c.id DESC''')]

    def channel(self, channel_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM channels WHERE id=?', (channel_id,)).fetchone()
            return dict(row) if row else None

    def add_channels(self, channels):
        ids = []
        with self.connect() as db:
            for c in channels:
                cur = db.execute('''INSERT INTO channels
                    (url,name,interval_minutes,format,resolution,tab,initial_count,created_at,next_scan)
                    VALUES (?,?,?,?,?,?,?,?,?)''', (c.url, c.name.strip() or c.url.rsplit('/', 1)[-1],
                    c.interval_minutes, c.format, c.resolution, c.tab, c.initial_count, time.time(),
                    c.start_at if c.schedule_mode == 'scheduled' else 0))
                ids.append(cur.lastrowid)
        return ids

    def update_channel(self, channel_id, data):
        next_scan = ('next_scan' if data.schedule_mode == 'keep' else '?')
        next_value = data.start_at if data.schedule_mode == 'scheduled' else 0
        values = [data.name, data.interval_minutes, data.format, data.resolution, int(data.enabled)]
        if data.schedule_mode != 'keep':
            values.append(next_value)
        values.append(channel_id)
        with self.connect() as db:
            db.execute(f'''UPDATE channels SET name=?,interval_minutes=?,format=?,resolution=?,enabled=?,
                next_scan={next_scan} WHERE id=?''', values)
            if not data.enabled or data.schedule_mode == 'scheduled':
                db.execute('DELETE FROM scan_queue WHERE channel_id=? AND NOT EXISTS '
                           '(SELECT 1 FROM channels WHERE id=? AND scanning=1)', (channel_id, channel_id))

    def remove_channel(self, channel_id):
        with self.connect() as db:
            db.execute('DELETE FROM channels WHERE id=?', (channel_id,))
            db.execute('DELETE FROM scan_plans WHERE NOT EXISTS '
                       '(SELECT 1 FROM scan_targets WHERE plan_id=scan_plans.id)')

    def scan_plans(self):
        with self.connect() as db:
            plans = {}
            for row in db.execute('''SELECT p.*, t.channel_id FROM scan_plans p
                    JOIN scan_targets t ON t.plan_id=p.id ORDER BY p.next_run,p.id,t.channel_id'''):
                if row['id'] not in plans:
                    plans[row['id']] = dict(id=row['id'], next_run=row['next_run'],
                        timing=row['timing'], full=bool(row['full_scan']), channel_ids=[])
                plans[row['id']]['channel_ids'].append(row['channel_id'])
            return list(plans.values())

    def cancel_scan_plan(self, plan_id):
        with self.connect() as db:
            return db.execute('DELETE FROM scan_plans WHERE id=?', (plan_id,)).rowcount

    def submit_scan(self, data):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            enabled = {row[0] for row in db.execute('SELECT id FROM channels WHERE enabled=1')}
            if not enabled.issuperset(data.channel_ids):
                raise ValueError('所选频道已暂停或移除，请重新选择')
            if data.timing == 'now':
                if db.execute('SELECT 1 FROM scan_queue LIMIT 1').fetchone():
                    raise ValueError('请等待本轮扫描结束')
                db.execute('UPDATE scheduler SET done=0,failed=0,last_finish=0,all_channels=1')
                db.executemany('INSERT INTO scan_queue(channel_id,full_scan) VALUES (?,?)',
                               [(cid, data.full) for cid in data.channel_ids])
                return {'queued': len(data.channel_ids)}
            plan_id = db.execute('INSERT INTO scan_plans(next_run,timing,full_scan) VALUES (?,?,?)',
                                 (data.start_at, data.timing, data.full)).lastrowid
            db.executemany('INSERT INTO scan_targets(plan_id,channel_id) VALUES (?,?)',
                           [(plan_id, cid) for cid in data.channel_ids])
            return {'id': plan_id}

    @staticmethod
    def _enqueue_due_plans(db, now):
        # Move due plans and advance their clocks in the same transaction as the claim.
        plans = db.execute('SELECT * FROM scan_plans WHERE next_run<=?', (now,)).fetchall()
        if not plans:
            return
        db.execute('''INSERT INTO scan_queue(channel_id,full_scan)
            SELECT c.id,MAX(p.full_scan) FROM scan_plans p
            JOIN scan_targets t ON t.plan_id=p.id JOIN channels c ON c.id=t.channel_id
            WHERE p.next_run<=? AND c.enabled=1 GROUP BY c.id''', (now,))
        for plan in plans:
            if plan['timing'] == 'once':
                db.execute('DELETE FROM scan_plans WHERE id=?', (plan['id'],))
            else:
                period = 86400 if plan['timing'] == 'daily' else 7 * 86400
                skipped = int((now - plan['next_run']) // period)
                next_run = plan['next_run'] + (skipped + 1) * period
                db.execute('UPDATE scan_plans SET next_run=? WHERE id=?', (next_run, plan['id']))

    def scan_status(self):
        with self.connect() as db:
            return dict(db.execute('''SELECT s.*, (SELECT COUNT(*) FROM scan_queue) AS remaining,
                (SELECT COUNT(*) FROM channels WHERE scanning=1) AS running FROM scheduler s''').fetchone())

    def cooldown_until(self):
        with self.connect() as db:
            return db.execute('SELECT cooldown_until FROM scheduler').fetchone()[0]

    def rate_limited(self, minutes, channel_id=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            until, strikes = db.execute('SELECT cooldown_until,strikes FROM scheduler').fetchone()
            # Concurrent errors during one pause count as a single incident.
            if until <= now:
                if now - until >= 3600:
                    strikes = 0
                until = now + min(60, minutes * 2 ** min(strikes, 6)) * 60
                db.execute('UPDATE scheduler SET cooldown_until=?,strikes=?', (until, strikes + 1))
            if channel_id is not None:
                db.execute("UPDATE channels SET scanning=0,error='YouTube 限流（HTTP 429），等待重试' WHERE id=?",
                           (channel_id,))
                db.execute('DELETE FROM scan_queue WHERE channel_id IN (SELECT id FROM channels WHERE enabled=0 AND scanning=0)')
            return until

    def release_scan(self, channel_id):
        with self.connect() as db:
            db.execute('UPDATE channels SET scanning=0 WHERE id=?', (channel_id,))
            db.execute('DELETE FROM scan_queue WHERE channel_id IN (SELECT id FROM channels WHERE enabled=0 AND scanning=0)')

    def request_scan(self, channel_id=None, *, full=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            busy = db.execute('SELECT 1 FROM scan_queue LIMIT 1').fetchone()
            if busy and (channel_id is None or db.execute('SELECT all_channels FROM scheduler').fetchone()[0]):
                return None
            if not busy:
                db.execute('UPDATE scheduler SET done=0,failed=0,last_finish=0,all_channels=?',
                           (channel_id is None,))
            if channel_id is None:
                result = db.execute('INSERT INTO scan_queue SELECT id,? FROM channels WHERE enabled=1', (full,))
                db.execute('UPDATE channels SET next_scan=0 WHERE enabled=1')
            else:
                result = db.execute('''INSERT OR IGNORE INTO scan_queue
                    SELECT id,? FROM channels WHERE id=? AND enabled=1 AND scanning=0''', (full, channel_id))
                if result.rowcount:
                    db.execute('UPDATE channels SET next_scan=0 WHERE id=?', (channel_id,))
            return result.rowcount

    def claim_scan(self, settings=None):
        settings = settings or self.settings()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            schedule = db.execute('SELECT * FROM scheduler').fetchone()
            if (settings['paused'] or schedule['cooldown_until'] > now
                    or now - schedule['last_start'] < settings['scan_interval_seconds']
                    or db.execute('SELECT COUNT(*) FROM channels WHERE scanning=1').fetchone()[0]
                    >= settings['concurrent_scans']):
                return None
            if not db.execute('SELECT 1 FROM scan_queue LIMIT 1').fetchone():
                self._enqueue_due_plans(db, now)
                db.execute('''INSERT OR IGNORE INTO scan_queue(channel_id) SELECT id FROM channels
                    WHERE enabled=1 AND scanning=0 AND next_scan<=?''', (now,))
                if not db.execute('SELECT 1 FROM scan_queue LIMIT 1').fetchone():
                    return None
                db.execute('UPDATE scheduler SET done=0,failed=0,last_finish=0,all_channels=0')
            row = db.execute('''SELECT c.*,q.full_scan FROM channels c JOIN scan_queue q ON q.channel_id=c.id
                WHERE c.enabled=1 AND c.scanning=0 ORDER BY c.next_scan,c.id LIMIT 1''').fetchone()
            if row:
                db.execute('UPDATE channels SET scanning=1 WHERE id=?', (row['id'],))
                db.execute('UPDATE scheduler SET last_start=?', (now,))
            return dict(row) if row else None

    @staticmethod
    def _complete_scan(db, channel_id, failed=False):
        if db.execute('DELETE FROM scan_queue WHERE channel_id=?', (channel_id,)).rowcount:
            db.execute('UPDATE scheduler SET done=done+1,failed=failed+?,last_finish=?', (failed, time.time()))

    def finish_scan(self, channel_id, entries, channel_name=''):
        now = time.time()
        added = 0
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            channel = db.execute('SELECT * FROM channels WHERE id=?', (channel_id,)).fetchone()
            if not channel:
                return 0
            eligible = []
            for entry in entries:
                video_id = entry.get('id', '')
                if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
                    raise ValueError('频道列表包含无效视频 ID，未保存此次扫描')
                if entry.get('live_status') in ('is_live', 'is_upcoming', 'post_live'):
                    continue
                eligible.append(entry)
            initial_ids = {e['id'] for e in eligible[:channel['initial_count']]}
            for entry in eligible:
                title = entry.get('title') or entry['id']
                cur = db.execute('INSERT OR IGNORE INTO videos VALUES (?,?,?,?)',
                                 (channel_id, entry['id'], title, now))
                if cur.rowcount and (channel['initialized'] or entry['id'] in initial_ids):
                    db.execute('''INSERT OR IGNORE INTO jobs
                        (channel_id,video_id,title,format,resolution,created_at) VALUES (?,?,?,?,?,?)''',
                        (channel_id, entry['id'], title, channel['format'], channel['resolution'], now))
                    added += 1
            name = channel['name']
            if not channel['initialized'] and name == channel['url'].rsplit('/', 1)[-1] and channel_name:
                name = channel_name[:120]
            db.execute('''UPDATE channels SET initialized=1,scanning=0,error='',last_scan=?,next_scan=?,name=?
                WHERE id=?''', (now, now + channel['interval_minutes'] * 60, name, channel_id))
            self._complete_scan(db, channel_id)
        return added

    def scan_error(self, channel_id, error):
        with self.connect() as db:
            self._complete_scan(db, channel_id, failed=True)
            if error.startswith('Cookies 已失效'):
                db.execute('UPDATE channels SET scanning=0,error=?,next_scan=? WHERE id=?',
                           (error[-2000:], 32503680000, channel_id))
            else:
                db.execute('''UPDATE channels SET scanning=0,error=?,next_scan=? + MIN(interval_minutes,15)*60
                    WHERE id=?''', (error[-2000:], time.time(), channel_id))

    def jobs(self, limit=300):
        with self.connect() as db:
            return [dict(r) for r in db.execute('''SELECT j.*,c.name AS channel_name FROM jobs j
                JOIN channels c ON c.id=j.channel_id
                ORDER BY CASE WHEN j.status='downloading' THEN 0 ELSE 1 END,j.id DESC LIMIT ?''', (limit,))]

    def job(self, job_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            return dict(row) if row else None

    def update_job(self, job_id, **fields):
        allowed = {'status', 'progress', 'stage', 'speed', 'eta', 'available_at', 'finished_at', 'error', 'filepath', 'attempts', 'unread'}
        if not fields or not fields.keys() <= allowed:
            raise ValueError('Invalid job fields')
        with self.connect() as db:
            db.execute(f"UPDATE jobs SET {','.join(k+'=?' for k in fields)} WHERE id=?",
                       (*fields.values(), job_id))

    def mark_job_read(self, job_id, *, manual=False):
        table = 'manual_jobs' if manual else 'jobs'
        with self.connect() as db:
            result = db.execute(f'UPDATE {table} SET unread=0 WHERE id=?', (job_id,))
            return result.rowcount > 0

    def mark_channel_read(self, channel_id):
        with self.connect() as db:
            result = db.execute('UPDATE jobs SET unread=0 WHERE channel_id=? AND unread=1',
                                (channel_id,))
            return result.rowcount

    def manual_jobs(self, limit=300):
        with self.connect() as db:
            return [dict(r) for r in db.execute('''SELECT * FROM manual_jobs
                ORDER BY CASE WHEN status='downloading' THEN 0 ELSE 1 END,id DESC LIMIT ?''', (limit,))]

    def manual_job(self, job_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM manual_jobs WHERE id=?', (job_id,)).fetchone()
            return dict(row) if row else None

    def clear_finished_jobs(self):
        """Remove terminal task records while keeping queued and running work intact."""
        terminal = ('completed', 'failed', 'cancelled')
        placeholders = ','.join('?' for _ in terminal)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            channel = db.execute(
                f'DELETE FROM jobs WHERE status IN ({placeholders})', terminal)
            manual = db.execute(
                f'DELETE FROM manual_jobs WHERE status IN ({placeholders})', terminal)
            return {'channel': channel.rowcount, 'manual': manual.rowcount,
                    'total': channel.rowcount + manual.rowcount}

    def add_manual_job(self, video_id, title, uploader, fmt, resolution, output_dir):
        with self.connect() as db:
            cur = db.execute('''INSERT INTO manual_jobs
                (video_id,title,uploader,format,resolution,created_at,output_dir)
                VALUES (?,?,?,?,?,?,?)''', (video_id, title[:500], uploader[:200], fmt,
                    resolution, time.time(), output_dir))
            return cur.lastrowid

    def add_batch_channel_jobs(self, entries, uploader, fmt, resolution, output_dir,
                               source_type='channel_batch'):
        added = []
        skipped = 0
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for index, entry in enumerate(entries):
                exists = db.execute('''SELECT 1 FROM manual_jobs WHERE video_id=?
                    AND status IN ('queued','retrying','downloading','completed') LIMIT 1''',
                    (entry['id'],)).fetchone()
                if exists:
                    skipped += 1
                    continue
                cur = db.execute('''INSERT INTO manual_jobs
                    (video_id,title,uploader,format,resolution,created_at,output_dir,source_type)
                    VALUES (?,?,?,?,?,?,?,?)''',
                    (entry['id'], entry['title'][:500], uploader[:200], fmt,
                     resolution, now + index * 0.000001, output_dir, source_type))
                added.append(cur.lastrowid)
        return {'ids': added, 'added': len(added), 'skipped': skipped}

    def claim_next_job(self):
        """Claim the oldest eligible manual or channel job in one transaction."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            if db.execute('SELECT cooldown_until FROM scheduler').fetchone()[0] > now:
                return None
            manual = db.execute('''SELECT * FROM manual_jobs WHERE status IN ('queued','retrying')
                AND available_at<=? ORDER BY created_at,id LIMIT 1''', (now,)).fetchone()
            channel = db.execute('''SELECT j.*,c.name AS channel_name,c.url AS channel_url FROM jobs j
                JOIN channels c ON c.id=j.channel_id WHERE j.status IN ('queued','retrying')
                AND j.available_at<=? AND c.enabled=1 ORDER BY j.created_at,j.id LIMIT 1''', (now,)).fetchone()
            if manual is None and channel is None:
                return None
            if manual is not None and (channel is None or (manual['created_at'], manual['id']) <=
                                       (channel['created_at'], channel['id'])):
                db.execute("UPDATE manual_jobs SET status='downloading',attempts=attempts+1,error='',stage='正在解析',progress=0 WHERE id=?", (manual['id'],))
                job = dict(manual)
                job['kind'] = 'manual'
            else:
                db.execute("UPDATE jobs SET status='downloading',attempts=attempts+1,error='',stage='正在解析',progress=0 WHERE id=?", (channel['id'],))
                job = dict(channel)
                job['kind'] = 'channel'
            job['attempts'] += 1
            return job

    def update_manual_job(self, job_id, **fields):
        allowed = {'status', 'progress', 'stage', 'speed', 'eta', 'available_at', 'finished_at', 'error', 'filepath', 'attempts', 'unread'}
        if not fields or not fields.keys() <= allowed:
            raise ValueError('Invalid job fields')
        with self.connect() as db:
            db.execute(f"UPDATE manual_jobs SET {','.join(k+'=?' for k in fields)} WHERE id=?",
                       (*fields.values(), job_id))

    def retry_auth_failures(self):
        with self.connect() as db:
            job_cursor = db.execute('''UPDATE jobs SET status='queued',attempts=0,available_at=0,
                error='',progress=0,stage='Cookies 已更新，等待重试',speed='',eta=''
                WHERE status IN ('failed','retrying') AND
                (error LIKE '%confirm you%bot%' OR error LIKE '%要求登录验证%' OR error LIKE 'Cookies 已失效%')''')
            manual_cursor = db.execute('''UPDATE manual_jobs SET status='queued',attempts=0,available_at=0,
                error='',progress=0,stage='Cookies 已更新，等待重试',speed='',eta=''
                WHERE status IN ('failed','retrying') AND
                (error LIKE '%confirm you%bot%' OR error LIKE '%要求登录验证%' OR error LIKE 'Cookies 已失效%')''')
            db.execute('''UPDATE channels SET next_scan=0,error=''
                WHERE enabled=1 AND (error LIKE '%confirm you%bot%' OR error LIKE '%要求登录验证%' OR error LIKE 'Cookies 已失效%')''')
            return job_cursor.rowcount + manual_cursor.rowcount

    def stats(self):
        with self.connect() as db:
            counts = dict(db.execute('SELECT status,COUNT(*) FROM jobs GROUP BY status').fetchall())
            for status, count in db.execute('SELECT status,COUNT(*) FROM manual_jobs GROUP BY status'):
                counts[status] = counts.get(status, 0) + count
            return {'channels': db.execute('SELECT COUNT(*) FROM channels').fetchone()[0],
                    'completed': counts.get('completed', 0),
                    'pending': sum(counts.get(s, 0) for s in ('queued', 'retrying', 'downloading')),
                    'failed': counts.get('failed', 0)}

    def recover(self):
        with self.connect() as db:
            db.execute('UPDATE channels SET scanning=0')
            db.execute('DELETE FROM scan_queue WHERE channel_id IN (SELECT id FROM channels WHERE enabled=0)')
            db.execute("UPDATE jobs SET status='queued',progress=0,stage='重启后恢复',attempts=MAX(0,attempts-1) WHERE status='downloading'")
            db.execute("UPDATE manual_jobs SET status='queued',progress=0,stage='重启后恢复',attempts=MAX(0,attempts-1) WHERE status='downloading'")
