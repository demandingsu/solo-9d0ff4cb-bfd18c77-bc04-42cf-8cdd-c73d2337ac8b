"""赛前布点核对的 SQLite 留存：试走轮次、当前试走卡、已采纳（及退回留痕）补报。

所有函数都在调用方传入的事务连接上执行；提交/回滚由 ``db.connection()`` 负责，
与发证/验卡流程共用同一数据库与同一把进程锁。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

from . import db


# ---------------- 轮次 ----------------


def _row_to_round(row: sqlite3.Row) -> dict:
    return {
        "round_no": row["round_no"],
        "status": row["status"],
        "note": row["note"],
        "suspended_reason": row["suspended_reason"],
        "layout_snapshot": json.loads(row["layout_snapshot"]) if row["layout_snapshot"] else None,
        "last_result": json.loads(row["last_result_json"]) if row["last_result_json"] else None,
        "last_attempt": json.loads(row["last_attempt_json"]) if row["last_attempt_json"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_round(conn: sqlite3.Connection, round_no: int) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM recon_rounds WHERE round_no = ?", (round_no,)
    ).fetchone()
    return _row_to_round(row) if row else None


def current_round(conn: sqlite3.Connection) -> Optional[dict]:
    """当前受理轮 = 轮次号最大的一行（新一轮 AUTOINCREMENT 单调递增）。"""
    row = conn.execute("SELECT * FROM recon_rounds ORDER BY round_no DESC LIMIT 1").fetchone()
    return _row_to_round(row) if row else None


def list_rounds(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM recon_rounds ORDER BY round_no").fetchall()
    rounds = [_row_to_round(r) for r in rows]
    for r in rounds:
        r["original_card"] = bool(
            conn.execute(
                "SELECT 1 FROM trial_cards WHERE round_no=? AND route='original'",
                (r["round_no"],),
            ).fetchone()
        )
        r["detour_card"] = bool(
            conn.execute(
                "SELECT 1 FROM trial_cards WHERE round_no=? AND route='detour'",
                (r["round_no"],),
            ).fetchone()
        )
        r["adopted_report_count"] = conn.execute(
            "SELECT COUNT(*) AS n FROM site_reports WHERE round_no=? AND status='adopted'",
            (r["round_no"],),
        ).fetchone()["n"]
    return rounds


def create_round(conn: sqlite3.Connection, note: Optional[str] = None) -> dict:
    now = db.utc_now()
    cur = conn.execute(
        "INSERT INTO recon_rounds (status, note, created_at, updated_at) VALUES ('open', ?, ?, ?)",
        (note, now, now),
    )
    round_no = cur.lastrowid
    return get_round(conn, round_no)  # type: ignore[return-value]


def supersede_open_rounds(conn: sqlite3.Connection, keep_round_no: Optional[int] = None) -> None:
    """显式开新一轮时，把仍处于 open 的旧轮标记为 superseded（suspended 的保留停用态）。"""
    conn.execute(
        "UPDATE recon_rounds SET status='superseded', updated_at=? "
        "WHERE status='open' AND (? IS NULL OR round_no <> ?)",
        (db.utc_now(), keep_round_no, keep_round_no),
    )


def suspend_current_round(conn: sqlite3.Connection, reason: str) -> Optional[dict]:
    """分岔点或线路变更：停用当前轮。返回被停用的轮（没有轮次时返回 None）。"""
    current = current_round(conn)
    if current is None or current["status"] == "suspended":
        return current
    conn.execute(
        "UPDATE recon_rounds SET status='suspended', suspended_reason=?, updated_at=? WHERE round_no=?",
        (reason, db.utc_now(), current["round_no"]),
    )
    return get_round(conn, current["round_no"])


def snapshot_layout(conn: sqlite3.Connection, round_no: int, layout: dict) -> None:
    row = conn.execute(
        "SELECT layout_snapshot FROM recon_rounds WHERE round_no=?", (round_no,)
    ).fetchone()
    if row is not None and not row["layout_snapshot"]:
        conn.execute(
            "UPDATE recon_rounds SET layout_snapshot=?, updated_at=? WHERE round_no=?",
            (json.dumps(layout, ensure_ascii=False), db.utc_now(), round_no),
        )


def save_result(conn: sqlite3.Connection, round_no: int, result: dict) -> None:
    conn.execute(
        "UPDATE recon_rounds SET last_result_json=?, updated_at=? WHERE round_no=?",
        (json.dumps(result, ensure_ascii=False), db.utc_now(), round_no),
    )


def save_attempt(conn: sqlite3.Connection, round_no: int, attempt: dict) -> None:
    conn.execute(
        "UPDATE recon_rounds SET last_attempt_json=?, updated_at=? WHERE round_no=?",
        (json.dumps(attempt, ensure_ascii=False), db.utc_now(), round_no),
    )


# ---------------- 试走卡 ----------------


def _row_to_trial_card(row: sqlite3.Row) -> dict:
    records = json.loads(row["records"])
    return {
        "round_no": row["round_no"],
        "route": row["route"],
        "card_number": row["card_number"],
        "records": records,
        "punch_count": row["punch_count"],
        "submitted_at": row["submitted_at"],
    }


def upsert_trial_card(
    conn: sqlite3.Connection,
    round_no: int,
    route: str,
    card_number: Optional[str],
    records: list[dict],
) -> dict:
    """同一轮同一线路只保留最新一张试走卡（重交覆盖），记录保持卡内顺序。"""
    canonical = json.dumps(
        [{"point": int(r["point"]), "time": r.get("time")} for r in records],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    now = db.utc_now()
    conn.execute(
        """
        INSERT INTO trial_cards (round_no, route, card_number, records, punch_count, submitted_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(round_no, route) DO UPDATE SET
            card_number = excluded.card_number,
            records = excluded.records,
            punch_count = excluded.punch_count,
            submitted_at = excluded.submitted_at
        """,
        (round_no, route, card_number, canonical, len(records), now),
    )
    row = conn.execute(
        "SELECT * FROM trial_cards WHERE round_no=? AND route=?", (round_no, route)
    ).fetchone()
    return _row_to_trial_card(row)


def get_trial_card(conn: sqlite3.Connection, round_no: int, route: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM trial_cards WHERE round_no=? AND route=?", (round_no, route)
    ).fetchone()
    return _row_to_trial_card(row) if row else None


def list_trial_cards(conn: sqlite3.Connection, round_no: int) -> dict[str, Optional[dict]]:
    return {
        "original": get_trial_card(conn, round_no, "original"),
        "detour": get_trial_card(conn, round_no, "detour"),
    }


# ---------------- 现场抄号补报 ----------------


def _row_to_report(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "round_no": row["round_no"],
        "point": row["point"],
        "device_number": row["device_number"],
        "status": row["status"],
        "conflict_reason": row["conflict_reason"],
        "reporter": row["reporter"],
        "note": row["note"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
    }


def insert_report(
    conn: sqlite3.Connection,
    round_no: int,
    point: int,
    device_number: int,
    reporter: Optional[str] = None,
    note: Optional[str] = None,
) -> dict:
    now = db.utc_now()
    cur = conn.execute(
        """
        INSERT INTO site_reports (round_no, point, device_number, status, reporter, note, created_at)
        VALUES (?, ?, ?, 'adopted', ?, ?, ?)
        """,
        (round_no, int(point), int(device_number), reporter, note, now),
    )
    return get_report(conn, cur.lastrowid)  # type: ignore[return-value]


def get_report(conn: sqlite3.Connection, report_id: int) -> Optional[dict]:
    row = conn.execute("SELECT * FROM site_reports WHERE id=?", (report_id,)).fetchone()
    return _row_to_report(row) if row else None


def list_reports(
    conn: sqlite3.Connection, round_no: int, adopted_only: bool = False
) -> list[dict]:
    sql = "SELECT * FROM site_reports WHERE round_no=?"
    if adopted_only:
        sql += " AND status='adopted'"
    sql += " ORDER BY id"
    return [_row_to_report(r) for r in conn.execute(sql, (round_no,)).fetchall()]


def mark_report_rejected(conn: sqlite3.Connection, report_id: int, reason: str) -> None:
    conn.execute(
        "UPDATE site_reports SET status='rejected', conflict_reason=?, decided_at=? WHERE id=?",
        (reason, db.utc_now(), report_id),
    )


def delete_report(conn: sqlite3.Connection, report_id: int) -> Optional[dict]:
    report = get_report(conn, report_id)
    if report is None:
        return None
    conn.execute("DELETE FROM site_reports WHERE id=?", (report_id,))
    return report
