"""自動強化ループの状態（SQLite、WALモード）。

台帳・実験・計測・出来事をここにまとめ、遷移は1つのトランザクションで記録する（PLAN.md「無人運転の堅牢性」）。
外側ループと内側ループが同時に書いても壊れないよう、書き込みは with db.tx(): の中で行う。
"""

import contextlib
import datetime
import json
import os
import sqlite3
import threading

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DB_PATH = os.environ.get("SHOGI_AUTOLOOP_DB", os.path.join(ROOT, "autoloop", "state", "loop.db"))
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS ideas (
    id INTEGER PRIMARY KEY,
    created TEXT NOT NULL,
    source_type TEXT NOT NULL,          -- web / self / user / bug
    source_name TEXT,                   -- 情報源の名前（採用率の集計に使う）
    source_url TEXT,
    title TEXT NOT NULL,
    claim TEXT,                         -- 何をどう変えて何Elo、という主張
    evidence TEXT,                      -- 根拠の強さ: verified / reported / hypothesis
    target TEXT,                        -- L0〜L5
    scale TEXT DEFAULT 'normal',        -- normal / large（プロジェクト枠）
    route TEXT DEFAULT 'normal',        -- normal / timepar / l0
    applicability TEXT,
    license TEXT,
    expected_elo REAL,
    confidence REAL,
    cost REAL,
    priority REAL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'new', -- new / in_progress / adopted / rejected / near_miss / retry / not_portable / manual / project
    retries INTEGER DEFAULT 0,
    fingerprint TEXT UNIQUE,            -- 重複を防ぐための要約キー
    payload TEXT                        -- そのほか（JSON）
);
CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,                -- 例 e0001
    idea_id INTEGER,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    node TEXT NOT NULL,                 -- いまいるノード
    base_champion TEXT,
    result TEXT,                        -- adopted / rejected / near_miss / not_portable / error
    reason TEXT,
    elo REAL,
    elo_low REAL,
    elo_high REAL,
    conservative_elo REAL,
    new_champion TEXT,
    data TEXT                           -- ノード間で受け渡す情報（JSON）
);
CREATE TABLE IF NOT EXISTS sources (
    name TEXT PRIMARY KEY,
    last_crawled TEXT,
    tried INTEGER DEFAULT 0,
    adopted INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS champions (
    version TEXT PRIMARY KEY,
    created TEXT NOT NULL,
    parent TEXT,
    experiment_id TEXT,
    conservative_elo REAL
);
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- yardstick / gauntlet / floodgate
    champion TEXT,
    opponent TEXT,
    games INTEGER,
    elo REAL, elo_low REAL, elo_high REAL,
    data TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT,
    data TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, idea_id INTEGER, created TEXT, updated TEXT,
    state TEXT, stage INTEGER, data TEXT
);
"""


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path=DB_PATH):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        if self.get("schema_version") is None:
            self.set("schema_version", SCHEMA_VERSION)

    @contextlib.contextmanager
    def tx(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def q(self, sql, *args):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    # --- kv ---
    def get(self, key, default=None):
        with self.lock:
            r = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, key, value):
        with self.lock:
            self.conn.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, json.dumps(value, ensure_ascii=False)))

    # --- 出来事 ---
    def event(self, kind, message, **data):
        with self.lock:
            self.conn.execute("INSERT INTO events(ts,kind,message,data) VALUES(?,?,?,?)",
                              (now(), kind, message, json.dumps(data, ensure_ascii=False) if data else None))

    # --- 実験 ---
    def experiment(self, eid):
        r = self.one("SELECT * FROM experiments WHERE id=?", eid)
        if r and r["data"]:
            r["data"] = json.loads(r["data"])
        return r

    def update_experiment(self, eid, **fields):
        if "data" in fields and not isinstance(fields["data"], str):
            fields["data"] = json.dumps(fields["data"], ensure_ascii=False)
        fields["updated"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE experiments SET {cols} WHERE id=?", (*fields.values(), eid))

    def new_experiment_id(self):
        n = self.one("SELECT COUNT(*) AS n FROM experiments")["n"]
        return f"e{n + 1:04d}"
