"""One private SQLite file per owner, one live job per channel."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS identity(owner INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS job(
    id INTEGER PRIMARY KEY, bot INTEGER NOT NULL, channel INTEGER NOT NULL,
    username TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
    kind TEXT NOT NULL, mode TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'scan',
    paused INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
    author TEXT, cursor TEXT, budget INTEGER NOT NULL, pages INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS live_channel ON job(channel) WHERE phase NOT IN ('done','cancel');
CREATE TABLE IF NOT EXISTS page(job INTEGER, cursor TEXT, PRIMARY KEY(job,cursor));
CREATE TABLE IF NOT EXISTS item(
    job INTEGER, post TEXT, stamp TEXT NOT NULL, body TEXT,
    state TEXT NOT NULL DEFAULT 'ready', receipt INTEGER, note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(job,post)
);
CREATE INDEX IF NOT EXISTS oldest ON item(job,state,stamp,length(post),post);
CREATE INDEX IF NOT EXISTS dedup ON item(post,state);
"""


class Store:
    def __init__(self, folder: Path, owner: int):
        self.path = folder / "archive.sqlite"
        with self.connect() as db:
            db.executescript(SCHEMA)
            row = db.execute("SELECT owner FROM identity").fetchone()
            if row and row["owner"] != owner:
                raise ValueError("该数据卷已绑定另一位所有者，请使用独立数据卷。")
            # executescript above commits the transaction opened by connect().
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO identity VALUES (?)", (owner,))
            columns = {c["name"] for c in db.execute("PRAGMA table_info(item)")}
            if "original" not in columns:
                db.execute("ALTER TABLE item ADD COLUMN original TEXT")
            if "receipt_parts" not in columns:
                db.execute("ALTER TABLE item ADD COLUMN receipt_parts TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS repost ON item(original,state)")
            # A crash after the network boundary can never prove non-delivery.
            db.execute("UPDATE item SET state='unknown',body=NULL,note='进程中断，请核对频道' WHERE state='sending'")
            db.execute("UPDATE job SET paused=1,note='付费额度已用完，请确认下一批' "
                       "WHERE phase='scan' AND mode='paid' AND budget<=0")

    @contextmanager
    def connect(self, *, write=True):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = lambda cur, row: dict(zip((c[0] for c in cur.description), row))
        try:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def create(self, draft, budget):
        with self.connect() as db:
            result = db.execute(
                "INSERT INTO job(bot,channel,username,start,end,kind,mode,budget) "
                "VALUES (:bot,:channel,:username,:start,:end,:kind,:mode,:budget)",
                dict(draft, budget=budget))
            return result.lastrowid

    def list(self, offset=0):
        with self.connect(write=False) as db:
            return db.execute("SELECT * FROM job ORDER BY id DESC LIMIT 7 OFFSET ?", (offset,)).fetchall()

    def get(self, key):
        with self.connect(write=False) as db:
            return db.execute("SELECT * FROM job WHERE id=?", (key,)).fetchone()

    def due(self):
        with self.connect(write=False) as db:
            return db.execute("SELECT id,channel,bot FROM job WHERE paused=0 AND phase IN ('scan','run') AND due<=?",
                              (time.time(),)).fetchall()

    def describe(self, key, offset=0):
        with self.connect(write=False) as db:
            stats = {r['state']: r['n'] for r in db.execute(
                "SELECT state,count(*) AS n FROM item WHERE job=? GROUP BY state", (key,))}
            logs = db.execute("SELECT post,state,note,receipt,receipt_parts,stamp,body FROM item WHERE job=? "
                              "ORDER BY stamp,length(post),post LIMIT 9 OFFSET ?", (key, offset)).fetchall()
            for row in logs:
                if row["receipt_parts"] is not None:
                    try:
                        row["receipt_parts"] = json.loads(row["receipt_parts"])
                    except (ValueError, TypeError, RecursionError):
                        row["receipt_parts"] = None
                        row["note"] = "回执明细无法读取，请核对频道"
            return stats, logs

    def action(self, key, verb, budget=0):
        with self.connect() as db:
            if verb == "cancel":
                db.execute("UPDATE job SET phase='cancel',cursor=NULL,note='' WHERE id=? AND phase!='done'", (key,))
                db.execute("UPDATE item SET state='cancel',body=NULL WHERE job=? AND state='ready'", (key,))
                db.execute("DELETE FROM page WHERE job=?", (key,))
            elif verb == "pause":
                db.execute("UPDATE job SET paused=1 WHERE id=? AND phase IN ('scan','run')", (key,))
            elif verb == "resume":
                db.execute("UPDATE job SET paused=0,note='' WHERE id=? AND phase IN ('scan','run') "
                           "AND (phase='run' OR mode='free' OR budget>0)", (key,))
            elif verb == "more":
                db.execute("UPDATE job SET budget=?,paused=0,note='' WHERE id=? AND phase='scan' "
                           "AND paused=1 AND mode='paid' AND budget=0", (budget, key))
            elif verb == "send":
                db.execute("UPDATE job SET phase='run',note='',due=0 WHERE id=? AND phase='preview' "
                           "AND EXISTS (SELECT 1 FROM item WHERE job=? AND state='ready')", (key, key))

    def defer(self, key, note, seconds=None):
        with self.connect() as db:
            db.execute("UPDATE job SET note=?,paused=max(paused,?),due=? WHERE id=? AND phase IN ('run','scan')",
                       (note, int(seconds is None), time.time() + (seconds or 0), key))

    def spend(self, key):
        with self.connect() as db:
            return db.execute("UPDATE job SET budget=budget-1 WHERE id=? AND mode='paid' "
                              "AND phase='scan' AND budget>0 AND paused=0", (key,)).rowcount

    def append(self, job, author, cursor, items, skipped):
        key = job["id"]
        with self.connect() as db:
            current = db.execute("SELECT * FROM job WHERE id=? AND phase='scan'", (key,)).fetchone()
            if not current:
                return
            if cursor:
                db.execute("INSERT INTO page VALUES (?,?)", (key, cursor))
            else:
                db.execute("DELETE FROM page WHERE job=?", (key,))
            for post, stamp, body, *metadata in items:
                original = metadata[0] if metadata else None
                # Free timelines sometimes identify a repost by the original ID.
                # Keep distinct official events, other authors and originals separate.
                duplicate = db.execute("""
                    SELECT 1 FROM item i JOIN job j ON j.id=i.job
                    WHERE j.channel=:channel AND i.state IN ('sent','unknown','sending')
                      AND (
                        (i.post=:post AND j.author=:author)
                        OR (i.post=:original AND j.author=:author AND
                            (i.original=i.post OR (i.original IS NULL AND j.mode='free')))
                        OR (i.original=:original AND j.author=:author AND :original=:post)
                      ) LIMIT 1
                """, dict(channel=job["channel"], post=post, author=author, original=original)).fetchone()
                db.execute("INSERT OR IGNORE INTO item(job,post,stamp,body,state,note,original) VALUES(?,?,?,?,?,?,?)",
                           (key, post, stamp, None if duplicate else body,
                            "skip" if duplicate else "ready", "已发或待核对" if duplicate else "", original))
            exhausted = cursor and job["mode"] == "paid" and current["budget"] == 0
            db.execute("UPDATE job SET cursor=?,author=?,pages=pages+1,skipped=skipped+?,phase=?,paused=?,note=? "
                       "WHERE id=?", (cursor, author, skipped, "scan" if cursor else "preview",
                                      int(bool(cursor and (exhausted or current["paused"]))),
                                      "请确认下一批付费扫描" if exhausted else "", key))

    def oldest(self, key):
        with self.connect() as db:
            # Only called by the next exclusive channel turn, after the prior
            # thread exited. A receipt write may have failed without a restart.
            db.execute("UPDATE item SET state='unknown',body=NULL,note='发送结果未保存，请核对频道' "
                       "WHERE job=? AND state='sending'", (key,))
            item = db.execute("SELECT * FROM item WHERE job=? AND state='ready' "
                              "ORDER BY stamp,length(post),post LIMIT 1", (key,)).fetchone()
            if not item:
                db.execute("UPDATE job SET phase='done',note=CASE WHEN EXISTS "
                           "(SELECT 1 FROM item WHERE job=? AND state='unknown') "
                           "THEN '有消息待人工核对，请查看日志' ELSE '' END WHERE id=? AND phase='run'", (key, key))
            return item

    def boundary(self, key, post):
        with self.connect() as db:
            return db.execute("UPDATE item SET state='sending' WHERE job=? AND post=? AND state IN ('ready','sending') "
                              "AND EXISTS (SELECT 1 FROM job WHERE id=? AND phase='run' AND paused=0)",
                              (key, post, key)).rowcount

    def receipt(self, key, post, receipt, parts=None):
        with self.connect() as db:
            previous = receipt if parts and len(parts) > 1 else None
            saved = db.execute("UPDATE item SET receipt=?,receipt_parts=? WHERE job=? AND post=? "
                               "AND state='sending' AND receipt IS ?",
                               (receipt, json.dumps(parts) if parts else None, key, post, previous))
            if not saved.rowcount:
                raise sqlite3.IntegrityError("archive receipt no longer owned")

    def finish(self, key, post, state, note, delay=0):
        with self.connect() as db:
            if state == "ready" and db.execute("SELECT 1 FROM job WHERE id=? AND phase='cancel'", (key,)).fetchone():
                state = "cancel"
            db.execute("UPDATE item SET state=?,note=?,body=CASE WHEN ?='ready' THEN body END "
                       "WHERE job=? AND post=? AND state IN ('sending','ready')", (state, note, state, key, post))
            db.execute("UPDATE job SET due=? WHERE id=? AND phase='run'", (time.time() + delay, key))
