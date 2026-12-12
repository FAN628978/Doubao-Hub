import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


def home():
    return Path(os.getenv("HUB_DATA", Path(__file__).parent / "state")).resolve()


@contextmanager
def db(write=False):
    conn = sqlite3.connect(home() / "hub.sqlite3", timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    finally:
        conn.close()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def event(c, category, subject, message):
    c.execute("INSERT INTO events(t,category,subject,message) VALUES(?,?,?,?)",
              (time.time() if subject.startswith("job_") else int(time.time()), category, subject, message))


def issue(c, role, name, value=None):
    if value is not None:
        raw = value
    elif role == "client":
        raw = f"ark-{uuid4()}-{secrets.token_hex(8)}"
    else:
        raw = secrets.token_urlsafe(32)
    c.execute("INSERT INTO keys VALUES(?,?,?,?)", (digest(raw), role, name, int(time.time())))
    if role == "client":
        c.execute("INSERT INTO billing_accounts(key_hash,name,created,balance) VALUES(?,?,?,0)",
                  (digest(raw), name, int(time.time())))
    return raw


def init():
    directory = home()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS keys(hash TEXT PRIMARY KEY,role TEXT,name TEXT,created INTEGER,
          UNIQUE(role,name));
        CREATE TABLE IF NOT EXISTS dispatch_settings(id INTEGER PRIMARY KEY CHECK(id=1),auto_dispatch INTEGER NOT NULL);
        INSERT OR IGNORE INTO dispatch_settings VALUES(1,1);
        CREATE TABLE IF NOT EXISTS nodes(id TEXT PRIMARY KEY,instance TEXT DEFAULT '',name TEXT DEFAULT '',
          seen INTEGER DEFAULT 0,paused INTEGER DEFAULT 0,capacity INTEGER DEFAULT 0,busy INTEGER DEFAULT 0,
          accepting INTEGER DEFAULT 0,accounts TEXT DEFAULT '[]',last_claim REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS node_requests(
          id INTEGER PRIMARY KEY AUTOINCREMENT,node TEXT NOT NULL,instance TEXT NOT NULL UNIQUE,
          name TEXT NOT NULL,requested INTEGER NOT NULL,rejected INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,idem TEXT UNIQUE NOT NULL,fp TEXT NOT NULL,
          fields TEXT NOT NULL,title TEXT,created REAL,duration INTEGER,status TEXT DEFAULT 'queued',
          node TEXT REFERENCES nodes(id),phase TEXT DEFAULT 'waiting',lease REAL DEFAULT 0,
          snapshot TEXT DEFAULT '{}',delivery TEXT DEFAULT '',settled INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS job_dispatch ON jobs(phase,created);
        CREATE INDEX IF NOT EXISTS node_work ON jobs(node,settled);
        CREATE TABLE IF NOT EXISTS billing_accounts(
          id INTEGER PRIMARY KEY, key_hash TEXT UNIQUE REFERENCES keys(hash) ON DELETE SET NULL,
          name TEXT NOT NULL, created INTEGER NOT NULL, balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0));
        CREATE TABLE IF NOT EXISTS billing_jobs(
          job TEXT PRIMARY KEY REFERENCES jobs(id), account INTEGER NOT NULL REFERENCES billing_accounts(id),
          seconds INTEGER NOT NULL CHECK(seconds>0), state TEXT NOT NULL DEFAULT 'charged',
          cancel_origin TEXT, protocol TEXT NOT NULL, request_key TEXT, request_hash TEXT,
          created INTEGER NOT NULL, updated INTEGER NOT NULL);
        CREATE UNIQUE INDEX IF NOT EXISTS billing_retry ON billing_jobs(account,request_key) WHERE request_key IS NOT NULL;
        CREATE INDEX IF NOT EXISTS billing_jobs_account ON billing_jobs(account,created);
        CREATE TABLE IF NOT EXISTS billing_adjustments(
          id INTEGER PRIMARY KEY, account INTEGER NOT NULL REFERENCES billing_accounts(id),
          request_id TEXT NOT NULL, delta INTEGER NOT NULL, balance INTEGER NOT NULL, note TEXT NOT NULL,
          created INTEGER NOT NULL, UNIQUE(account,request_id));
        CREATE TABLE IF NOT EXISTS seedance_tasks(
          id TEXT PRIMARY KEY, job TEXT NOT NULL UNIQUE REFERENCES jobs(id), owner TEXT NOT NULL,
          model TEXT NOT NULL, callback TEXT, base TEXT NOT NULL, download_key TEXT NOT NULL,
          status TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
          expires_after INTEGER NOT NULL, safety_identifier TEXT, error TEXT, hidden INTEGER NOT NULL DEFAULT 0,
          media_removed INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS seedance_owner ON seedance_tasks(owner,created);
        CREATE INDEX IF NOT EXISTS seedance_status ON seedance_tasks(status,updated);
        CREATE TABLE IF NOT EXISTS seedance_notifications(
          id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES seedance_tasks(id),
          body TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS seedance_pending ON seedance_notifications(task,id);
        CREATE TABLE IF NOT EXISTS assets(job TEXT REFERENCES jobs(id),seq INTEGER,field TEXT,mime TEXT,
          body BLOB,PRIMARY KEY(job,seq));
        CREATE TABLE IF NOT EXISTS commands(id INTEGER PRIMARY KEY,job TEXT REFERENCES jobs(id),
          action TEXT,state TEXT DEFAULT 'pending',code INTEGER,detail TEXT,created REAL);
        CREATE UNIQUE INDEX IF NOT EXISTS live_command ON commands(job)
          WHERE state IN ('pending','running');
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,t INTEGER,category TEXT,subject TEXT,message TEXT);
        CREATE INDEX IF NOT EXISTS events_by_subject ON events(subject,t,id);
        """)
    with db() as c:
        c.executescript((Path(__file__).parent / "migrations/002_platform.sql").read_text())
    with db(True) as c:
        c.execute("INSERT OR IGNORE INTO platform_settings VALUES('callback_master',?)", (secrets.token_hex(32),))
        c.execute("""INSERT INTO billing_accounts(key_hash,name,created,balance)
                     SELECT k.hash,k.name,k.created,0 FROM keys k WHERE k.role='client'
                     AND NOT EXISTS (SELECT 1 FROM billing_accounts a WHERE a.key_hash=k.hash)""")
        # Older Seedance rows use key names. Bind them once to the original issuance.
        c.execute("""UPDATE seedance_tasks SET owner=COALESCE(
                     (SELECT 'account:' || a.id FROM billing_accounts a WHERE a.key_hash IS NOT NULL
                      AND a.name=seedance_tasks.owner), 'legacy:' || owner) WHERE instr(owner,':')=0""")
        for table, additions in (
            ("generation_requests", {"parameter_sources": "TEXT", "reference_count": "INTEGER"}),
            ("nodes", {"deleted":"INTEGER NOT NULL DEFAULT 0", "priority":"INTEGER NOT NULL DEFAULT 0"}),
            ("jobs", {"target_node":"TEXT REFERENCES nodes(id)", "pin_order":"INTEGER NOT NULL DEFAULT 0",
                      "first_report":"REAL NOT NULL DEFAULT 0"}),
        ):
            columns = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for column, definition in additions.items():
                if column not in columns:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        c.execute("""UPDATE generation_requests SET reference_count=(SELECT count(*) FROM json_each(request,'$.content') e
                     WHERE json_extract(e.value,'$.type') IN ('image_url','video_url','audio_url'))
                     WHERE reference_count IS NULL""")
        c.execute("""CREATE TABLE IF NOT EXISTS video_thumbnails(
                     task TEXT PRIMARY KEY REFERENCES seedance_tasks(id), jpeg BLOB NOT NULL)""")
        job_columns = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
        if "video_delivered" not in job_columns:
            c.execute("ALTER TABLE jobs ADD COLUMN video_delivered INTEGER NOT NULL DEFAULT 0")
            c.execute("""UPDATE jobs SET video_delivered=1 WHERE node IS NOT NULL AND
                ((status='downloaded' AND delivery='delivered') OR id IN
                (SELECT subject FROM events WHERE category='状态' AND message='downloaded / delivered'))""")
            c.execute("CREATE INDEX delivered_videos_by_node ON jobs(node,duration) WHERE video_delivered=1")
        if "video_delivered_at" not in job_columns:
            c.execute("ALTER TABLE jobs ADD COLUMN video_delivered_at INTEGER")
            c.execute("""UPDATE jobs SET video_delivered_at=first_delivery.confirmed_at
                FROM (SELECT subject, MIN(t) AS confirmed_at FROM events
                      WHERE category='状态' AND message='downloaded / delivered' GROUP BY subject) first_delivery
                WHERE jobs.id=first_delivery.subject AND jobs.video_delivered=1""")
            c.execute("CREATE INDEX delivered_video_dates ON jobs(video_delivered_at,id) WHERE video_delivered_at IS NOT NULL")
        # Rebind never-started Seedance uploads to the worker result endpoint.
        c.execute("""UPDATE jobs SET fields=json_set(fields,'$.result_push_url',
                     replace(json_extract(fields,'$.result_push_url'),'/api/v1/doubao-results/','/worker/results/'))
                     WHERE phase IN ('waiting','offered') AND id IN (SELECT job FROM seedance_tasks)
                     AND json_extract(fields,'$.result_push_url') LIKE '%/api/v1/doubao-results/%'""")


def insert_job(c, jid, idem, fp, data, files):
    c.execute("INSERT INTO jobs(id,idem,fp,fields,title,created,duration) VALUES(?,?,?,?,?,?,?)",
              (jid, idem, fp, json.dumps(data), data["task_name"], time.time(), data["duration"]))
    c.executemany("INSERT INTO assets VALUES(?,?,?,?,?)",
                  [(jid, i, field, mime, body) for i, (field, mime, body) in enumerate(files)])
    event(c, "任务", jid, "已进入全局队列")
