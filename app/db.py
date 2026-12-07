"""SQLite 持久化：赛务设置、原卡、完赛证。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "race.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    fork_point INTEGER NOT NULL,
    original_route TEXT NOT NULL,   -- JSON 数组，分岔后原线点号序列
    detour_route TEXT NOT NULL,     -- JSON 数组，分岔后绕行线点号序列
    activation_time INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cards (
    card_number TEXT PRIMARY KEY,   -- 卡号
    records TEXT NOT NULL,          -- 原卡打卡记录（规范 JSON，保持卡内顺序）
    first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS certificates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cert_no TEXT NOT NULL UNIQUE,          -- 证号 CERT-0001 ...
    card_number TEXT NOT NULL UNIQUE REFERENCES cards(card_number),
    route_taken TEXT NOT NULL,             -- 发证时按哪条线验的：original / detour
    fork_time INTEGER NOT NULL,            -- 过岔时刻
    activation_time_used INTEGER NOT NULL, -- 发证生效时的启用时刻
    issued_at TEXT NOT NULL
);
-- 赛前布点核对：试走轮次（当前轮 = round_no 最大的一行）
CREATE TABLE IF NOT EXISTS recon_rounds (
    round_no INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL DEFAULT 'open',   -- open=受理中 / suspended=改线停用 / superseded=被新一轮取代
    note TEXT,
    suspended_reason TEXT,
    layout_snapshot TEXT,                  -- 该轮受理时的布点设置 JSON（审计/历史详情）
    last_result_json TEXT,                 -- 最近一次成功核对结论（无解时保留的“原核对”）
    last_attempt_json TEXT,                -- 最近一次求解尝试（含无解诊断）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- 当前轮每张线路各一张试走卡：(round_no, route) 唯一，重交即覆盖为最新卡
CREATE TABLE IF NOT EXISTS trial_cards (
    round_no INTEGER NOT NULL REFERENCES recon_rounds(round_no),
    route TEXT NOT NULL CHECK (route IN ('original', 'detour')),
    card_number TEXT,
    records TEXT NOT NULL,                 -- 试走卡打卡记录规范 JSON（保持卡内顺序）
    punch_count INTEGER NOT NULL,
    submitted_at TEXT NOT NULL,
    PRIMARY KEY (round_no, route)
);
-- 赛务按轮次/点位补报的现场抄号；提交即 adopted，若导致无解则改记 rejected（不计入核对）
CREATE TABLE IF NOT EXISTS site_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no INTEGER NOT NULL REFERENCES recon_rounds(round_no),
    point INTEGER NOT NULL,                -- 点位号（设计点号）
    device_number INTEGER NOT NULL,        -- 现场抄号（打卡器设备编号）
    status TEXT NOT NULL DEFAULT 'adopted', -- adopted=已采纳计入核对 / rejected=冲突退回留痕
    conflict_reason TEXT,
    reporter TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_site_reports_round ON site_reports(round_no);
CREATE INDEX IF NOT EXISTS idx_trial_cards_round ON trial_cards(round_no);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def db_path() -> str:
    return os.environ.get("RACE_DB_PATH", DEFAULT_DB_PATH)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def connection():
    """短事务连接：正常结束提交，异常回滚，始终关闭。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    path = db_path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with connection() as conn:
        conn.executescript(SCHEMA)


def canonical_records(records: list[dict]) -> str:
    """打卡记录的规范 JSON（保持卡内顺序），用于原卡留存与换卡比对。"""
    return json.dumps(
        [{"point": int(r["point"]), "time": int(r["time"])} for r in records],
        separators=(",", ":"),
    )


# ---------- 设置 ----------

def _row_to_settings(row: sqlite3.Row) -> dict:
    return {
        "fork_point": row["fork_point"],
        "original_route": json.loads(row["original_route"]),
        "detour_route": json.loads(row["detour_route"]),
        "activation_time": row["activation_time"],
        "updated_at": row["updated_at"],
    }


def get_settings(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    return _row_to_settings(row) if row else None


def save_settings(conn: sqlite3.Connection, settings: dict) -> None:
    conn.execute(
        """
        INSERT INTO settings (id, fork_point, original_route, detour_route, activation_time, updated_at)
        VALUES (1, :fork_point, :original_route, :detour_route, :activation_time, :updated_at)
        ON CONFLICT(id) DO UPDATE SET
            fork_point = excluded.fork_point,
            original_route = excluded.original_route,
            detour_route = excluded.detour_route,
            activation_time = excluded.activation_time,
            updated_at = excluded.updated_at
        """,
        {
            "fork_point": settings["fork_point"],
            "original_route": json.dumps(settings["original_route"]),
            "detour_route": json.dumps(settings["detour_route"]),
            "activation_time": settings["activation_time"],
            "updated_at": settings["updated_at"],
        },
    )


def update_activation_time(conn: sqlite3.Connection, activation_time: int) -> None:
    conn.execute(
        "UPDATE settings SET activation_time = ?, updated_at = ? WHERE id = 1",
        (activation_time, utc_now()),
    )


# ---------- 原卡 ----------

def _row_to_card(row: sqlite3.Row) -> dict:
    return {
        "card_number": row["card_number"],
        "records_json": row["records"],
        "records": json.loads(row["records"]),
        "first_seen_at": row["first_seen_at"],
    }


def get_card(conn: sqlite3.Connection, card_number: str) -> dict | None:
    row = conn.execute("SELECT * FROM cards WHERE card_number = ?", (card_number,)).fetchone()
    return _row_to_card(row) if row else None


def insert_card(conn: sqlite3.Connection, card_number: str, records: list[dict]) -> None:
    conn.execute(
        "INSERT INTO cards (card_number, records, first_seen_at) VALUES (?, ?, ?)",
        (card_number, canonical_records(records), utc_now()),
    )


# ---------- 完赛证 ----------

def _row_to_certificate(row: sqlite3.Row) -> dict:
    return {
        "cert_no": row["cert_no"],
        "card_number": row["card_number"],
        "route_taken": row["route_taken"],
        "fork_time": row["fork_time"],
        "activation_time_used": row["activation_time_used"],
        "issued_at": row["issued_at"],
    }


def count_certificates(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM certificates").fetchone()["n"]


def get_certificate_by_card(conn: sqlite3.Connection, card_number: str) -> dict | None:
    row = conn.execute("SELECT * FROM certificates WHERE card_number = ?", (card_number,)).fetchone()
    return _row_to_certificate(row) if row else None


def get_certificate_by_no(conn: sqlite3.Connection, cert_no: str) -> dict | None:
    row = conn.execute("SELECT * FROM certificates WHERE cert_no = ?", (cert_no,)).fetchone()
    return _row_to_certificate(row) if row else None


def list_certificates(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM certificates ORDER BY id").fetchall()
    return [_row_to_certificate(r) for r in rows]


def insert_certificate(
    conn: sqlite3.Connection,
    card_number: str,
    route_taken: str,
    fork_time: int,
    activation_time_used: int,
) -> dict:
    cur = conn.execute(
        """
        INSERT INTO certificates (cert_no, card_number, route_taken, fork_time, activation_time_used, issued_at)
        VALUES ('', ?, ?, ?, ?, ?)
        """,
        (card_number, route_taken, fork_time, activation_time_used, utc_now()),
    )
    cert_no = f"CERT-{cur.lastrowid:04d}"
    conn.execute("UPDATE certificates SET cert_no = ? WHERE id = ?", (cert_no, cur.lastrowid))
    return get_certificate_by_no(conn, cert_no)


def list_cert_cards(conn: sqlite3.Connection) -> list[tuple[str, list[dict]]]:
    """全部完赛证及其原卡记录：[(证号, 打卡记录), ...]，用于有效区间计算。"""
    rows = conn.execute(
        """
        SELECT c.cert_no AS cert_no, k.records AS records
        FROM certificates c JOIN cards k ON k.card_number = c.card_number
        ORDER BY c.id
        """
    ).fetchall()
    return [(r["cert_no"], json.loads(r["records"])) for r in rows]
