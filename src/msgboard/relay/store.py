"""One local SQLite journal; input and its fetch cursor commit together."""

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
 board TEXT NOT NULL, principal INTEGER NOT NULL, handle TEXT NOT NULL, token TEXT NOT NULL,
 adapter TEXT NOT NULL, session TEXT NOT NULL, listens TEXT NOT NULL, wake TEXT NOT NULL,
 cursor INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1, generation INTEGER NOT NULL DEFAULT 1,
 enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'listening',
 last_poll REAL, last_delivered REAL, last_handled REAL, last_response REAL,
 delivered_total INTEGER NOT NULL DEFAULT 0, handled_total INTEGER NOT NULL DEFAULT 0,
 poll_retry REAL NOT NULL DEFAULT 0, poll_failures INTEGER NOT NULL DEFAULT 0,
 error TEXT, UNIQUE(board, principal)
);
CREATE TABLE IF NOT EXISTS deliveries (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
 agent TEXT NOT NULL REFERENCES agents(id), message_id INTEGER NOT NULL, message TEXT NOT NULL,
 state TEXT NOT NULL, adapter TEXT, session TEXT, queued_at REAL NOT NULL,
 accepted_at REAL, dispatched_at REAL, handled_at REAL, attempts INTEGER NOT NULL DEFAULT 0,
 retry_at REAL NOT NULL DEFAULT 0, error TEXT, evidence TEXT, UNIQUE(agent, message_id)
);
CREATE INDEX IF NOT EXISTS delivery_agent_state ON deliveries(agent,state,seq);
CREATE INDEX IF NOT EXISTS delivery_state ON deliveries(state);
CREATE TABLE IF NOT EXISTS outbox (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
 agent TEXT NOT NULL REFERENCES agents(id), request_key TEXT NOT NULL, digest TEXT NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', board_message_id INTEGER,
 posted_at REAL, retry_at REAL NOT NULL DEFAULT 0, error TEXT, UNIQUE(agent, request_key)
);
CREATE INDEX IF NOT EXISTS pending_outbox ON outbox(agent,state,seq);
CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, digest TEXT NOT NULL, agent TEXT NOT NULL REFERENCES agents(id));
CREATE TABLE IF NOT EXISTS migration_imports (key TEXT PRIMARY KEY, digest TEXT NOT NULL, agent TEXT NOT NULL REFERENCES agents(id));
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL,
 kind TEXT NOT NULL, delivery TEXT, at REAL NOT NULL);
"""


def private_file(path: Path, value: str | None = None) -> str:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = os.read(fd, 4096).decode().strip()
        if not data:
            data = value or secrets.token_urlsafe(32)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, (data + "\n").encode())
            os.ftruncate(fd, len((data + "\n").encode()))
            os.fsync(fd)
        return data
    finally:
        os.close(fd)


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Store:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder).expanduser().absolute()
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.folder.is_symlink():
            raise ValueError("Use a real local directory for relay state.")
        self.folder.chmod(0o700)
        self.lock_fd = os.open(
            self.folder / "relay.lock",
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd)
            raise RuntimeError("A relay already owns this data directory.") from None
        self.mutex = threading.RLock()
        try:
            self.admin = private_file(self.folder / "manage.token")
            self.observe = private_file(self.folder / "observe.token")
            self.seed = private_file(self.folder / "worker.key")
            (self.folder / "workers").mkdir(mode=0o700, exist_ok=True)
            path = self.folder / "relay.db"
            if path.is_symlink():
                raise ValueError("Relay database must not be a symlink.")
            self.db = sqlite3.connect(
                path, isolation_level=None, check_same_thread=False, timeout=10
            )
            path.chmod(0o600)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript(SCHEMA)
            if "legacy_wake" not in {r[1] for r in self.db.execute("PRAGMA table_info(agents)")}:
                self.db.execute("ALTER TABLE agents ADD COLUMN legacy_wake TEXT")
            if "strict_scope" not in {r[1] for r in self.db.execute("PRAGMA table_info(agents)")}:
                self.db.execute("ALTER TABLE agents ADD COLUMN strict_scope INTEGER NOT NULL DEFAULT 0")
            with self.write() as db:
                columns = {r[1] for r in db.execute("PRAGMA table_info(deliveries)")}
                if "dispatched_at" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN dispatched_at REAL")
                if "mention" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN mention INTEGER NOT NULL DEFAULT 0")
                    for row in db.execute("SELECT d.id,d.message,a.principal FROM deliveries d JOIN agents a ON a.id=d.agent").fetchall():
                        source = json.loads(row["message"])
                        named = source.get("reason") in ("mention", "dm") and any(isinstance(p, dict) and p.get("id") == row["principal"] for p in source.get("mentions") or ())
                        db.execute("UPDATE deliveries SET mention=? WHERE id=?", (named, row["id"]))
                if "steering" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN steering INTEGER NOT NULL DEFAULT 0")
                if "submission_started" not in columns:
                    db.execute("ALTER TABLE deliveries ADD COLUMN submission_started INTEGER NOT NULL DEFAULT 0")
                    # Older dispatching rows may already have reached a bridge.
                    db.execute("UPDATE deliveries SET submission_started=1 WHERE state='dispatching'")
                db.execute("DROP INDEX IF EXISTS session_lease")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ordinary_session_lease ON deliveries(adapter,session) WHERE steering=0 AND state IN ('dispatching','accepted','uncertain')")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS mention_preparation ON deliveries(adapter,session) WHERE steering=1 AND state='dispatching'")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS session_submit ON deliveries(adapter,session) WHERE submission_started=1 AND state IN ('dispatching','uncertain')")
                for row in db.execute(
                    "SELECT id,agent,adapter,submission_started FROM deliveries WHERE state='dispatching'"
                ).fetchall():
                    state = "uncertain" if row["submission_started"] and row["adapter"] != "pull" else "queued"
                    db.execute(
                        "UPDATE deliveries SET state=?,error='interrupted_submission' WHERE id=?",
                        (state, row["id"]),
                    )
                    self.event(db, row["agent"], "delivery_recovered", row["id"])
                db.execute("UPDATE outbox SET state='queued' WHERE state='posting'")
            for row in self.db.execute("SELECT * FROM agents"):
                self.worker_file(row)
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            os.close(self.lock_fd)
            raise

    @contextmanager
    def write(self):
        with self.mutex:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            else:
                self.db.execute("COMMIT")

    def rows(self, sql, params=()):
        with self.mutex:
            return self.db.execute(sql, params).fetchall()

    def worker_token(self, row):
        message = f"{row['id']}:{row['generation']}".encode()
        return (
            "rw_"
            + row["id"]
            + ":"
            + hmac.new(self.seed.encode(), message, hashlib.sha256).hexdigest()
        )

    def worker_file(self, row):
        path = self.folder / "workers" / (row["id"] + ".token")
        value = self.worker_token(row)
        if (
            path.exists()
            and not path.is_symlink()
            and path.read_text().strip() == value
        ):
            path.chmod(0o600)
            return str(path)
        fd, temporary = tempfile.mkstemp(dir=self.folder / "workers")
        try:
            os.write(fd, (value + "\n").encode())
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temporary, path)
        finally:
            if fd is not None:
                os.close(fd)
            if os.path.exists(temporary):
                os.unlink(temporary)
        return str(path)

    def event(self, db, agent, kind, delivery=None):
        db.execute(
            "INSERT INTO events(agent,kind,delivery,at) VALUES(?,?,?,?)",
            (agent, kind, delivery, time.time()),
        )
        db.execute(
            "DELETE FROM events WHERE id <= (SELECT COALESCE(MAX(id),0)-10000 FROM events)"
        )

    def close(self):
        self.db.close()
        os.close(self.lock_fd)
