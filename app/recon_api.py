"""布点核对 API：赛前两轮试走卡、轮次管理、现场抄号补报与逐点结论。

状态机与事务约定
----------------
- 轮次 ``recon_rounds``：``open``（受理中）/ ``suspended``（分岔点或线路变更被停用）/
  ``superseded``（显式开新一轮后旧轮）。当前轮始终是 round_no 最大的一行。
- 提交单张试走卡或一次交两卡后，若两卡齐备则立即求解：
  - 有解：更新该轮“最近成功结论”，返回核对总览；
  - 无解：试走卡照常 SQLite 留存，但不更新成功结论；请求在事务提交后返回 409，
    响应里带无解诊断与 ``retained_check``（上一套保留的核对结论，可能为 null）。
- 补报提交即 ``adopted`` 并计入本轮全部已采纳补报；若因此无解，该补报改记
  ``rejected`` 留痕（不计入核对），同样 409 退回并保留原核对。
- 当前轮因改线被 ``suspended`` 后：补报一律 409；不带 round_no 交试走卡会自动
  开新一轮（重新试走受理）；显式指定旧轮号则按 `round_not_current` 退回，
  试走卡与补报都只受理当前 ``open`` 轮。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, status

from . import db, reconcile, recon_store
from .schemas import (
    RoundCreateIn,
    SiteReportIn,
    TrialCardIn,
    TrialWalkIn,
)
from .state import STATE_LOCK

router = APIRouter(prefix="/api/reconciliation", tags=["布点核对"])
# 与主契约等价的短路径别名，便于现场脚本/外部系统按不同命名接入
alias_router = APIRouter(tags=["布点核对"])


# ---------------- 通用装配 ----------------


def _settings_or_409(conn) -> dict:
    settings = db.get_settings(conn)
    if settings is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "settings_not_configured", "message": "赛务尚未录入分岔设置，无法布点核对"},
        )
    return settings


def _card_records(payload_records) -> list[dict]:
    return [{"point": p.point, "time": p.time} for p in payload_records]


def _round_brief(row: dict) -> dict:
    return {
        "round_no": row["round_no"],
        "status": row["status"],
        "note": row["note"],
        "suspended_reason": row["suspended_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_overview(conn, round_no: int, settings: Optional[dict] = None) -> dict:
    """组装某轮的核对总览：轮态、两卡、全部补报、保留结论、最近尝试与派生状态。"""
    row = recon_store.get_round(conn, round_no)
    if row is None:
        raise HTTPException(status_code=404, detail={"error": "round_not_found", "round_no": round_no})
    if settings is None:
        settings = db.get_settings(conn)

    cards = recon_store.list_trial_cards(conn, round_no)
    reports = recon_store.list_reports(conn, round_no)
    adopted = [r for r in reports if r["status"] == "adopted"]
    pair_complete = cards["original"] is not None and cards["detour"] is not None

    fingerprint = None
    if settings is not None and pair_complete:
        fingerprint = reconcile.input_fingerprint(
            settings,
            cards["original"]["records"],  # type: ignore[index]
            cards["detour"]["records"],  # type: ignore[index]
            adopted,
        )

    last_result = row["last_result"]
    check_fresh = bool(
        last_result is not None
        and fingerprint is not None
        and last_result.get("input_fingerprint") == fingerprint
    )

    if row["status"] == "suspended":
        state = "suspended"
    elif not pair_complete:
        state = "collecting"
    elif check_fresh:
        state = "ready"
    elif last_result is not None:
        # 有上一套成功结论，但当前卡/补报输入已变化且最近一次求解未产出新结论
        state = "retained"
    elif row["last_attempt"] is not None and not row["last_attempt"].get("solvable", True):
        state = "no_solution"
    else:
        state = "collecting"

    distinct = reconcile.distinct_points(settings) if settings else []
    return {
        "round": _round_brief(row),
        "state": state,
        "settings": settings,
        "layout": {
            "fork_point": settings["fork_point"] if settings else None,
            "original_route": settings["original_route"] if settings else None,
            "detour_route": settings["detour_route"] if settings else None,
            "distinct_points": distinct,
            "point_count": len(distinct),
            "max_distinct_points": reconcile.MAX_DISTINCT_POINTS,
        },
        "cards": cards,
        "pair_complete": pair_complete,
        "reports": reports,
        "adopted_reports": [
            {"id": r["id"], "point": r["point"], "device_number": r["device_number"]} for r in adopted
        ],
        "check": last_result,
        "check_fresh": check_fresh,
        "last_attempt": row["last_attempt"],
    }


def evaluate_round(conn, round_no: int, settings: dict) -> Optional[dict]:
    """两卡齐备时求解并持久化尝试/成功结论；卡不齐返回 None。"""
    cards = recon_store.list_trial_cards(conn, round_no)
    if cards["original"] is None or cards["detour"] is None:
        return None
    adopted = recon_store.list_reports(conn, round_no, adopted_only=True)
    result = reconcile.check_deployment(
        settings,
        cards["original"]["records"],
        cards["detour"]["records"],
        adopted,
    )
    result["round_no"] = round_no
    result["generated_at"] = db.utc_now()
    if result["solvable"]:
        recon_store.save_result(conn, round_no, result)
    recon_store.save_attempt(conn, round_no, result)
    return result


def _conflict_detail(
    round_no: int,
    attempt: dict,
    retained_check: Optional[dict],
    *,
    action: str,
    extra: Optional[dict] = None,
) -> dict:
    detail = {
        "error": "reconciliation_no_solution",
        "action": action,
        "round_no": round_no,
        "reason": attempt.get("reason"),
        "message": attempt.get("message"),
        "conflicts": attempt.get("conflicts", []),
        "diagnostics": attempt.get("diagnostics"),
        "retained_check": retained_check,
        "retained_message": "本次提交无解已退回，继续保留上一套核对结论",
    }
    if extra:
        detail.update(extra)
    return detail


def _resolve_round_for_card(conn, round_no: Optional[int]) -> dict:
    """试走卡受理轮：显式轮号必须是当前 open 轮；省略时取当前轮，停用则自动开新一轮。"""
    latest = recon_store.current_round(conn)
    if round_no is not None:
        row = recon_store.get_round(conn, round_no)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": "round_not_found", "round_no": round_no},
            )
        if latest is None or row["round_no"] != latest["round_no"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "round_not_current",
                    "message": f"轮次 {round_no} 不是当前受理轮（当前为 {latest['round_no'] if latest else None}）；新一轮试走受理后只收新轮补报/试走卡",
                    "current_round_no": latest["round_no"] if latest else None,
                },
            )
        if row["status"] != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "round_suspended",
                    "message": f"当前轮 {round_no} 已因分岔点或线路变更停用，请重新试走（提交试走卡时省略 round_no 即可自动开新一轮）",
                    "status": row["status"],
                    "suspended_reason": row["suspended_reason"],
                },
            )
        return row
    if latest is None:
        return recon_store.create_round(conn, note="首次赛前试走")
    if latest["status"] == "suspended":
        return recon_store.create_round(conn, note="分岔点/线路变更后重新试走，自动开新一轮")
    if latest["status"] == "superseded":
        return recon_store.create_round(conn, note="新一轮试走")
    return latest


def _resolve_round_for_report(conn, round_no: Optional[int]) -> dict:
    """补报只收当前 open 轮：旧轮、停用轮一律退回。"""
    latest = recon_store.current_round(conn)
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "no_active_round", "message": "尚未受理任何试走轮次，请先提交试走卡"},
        )
    target_no = round_no if round_no is not None else latest["round_no"]
    row = recon_store.get_round(conn, target_no)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "round_not_found", "round_no": target_no},
        )
    if row["round_no"] != latest["round_no"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "round_not_current",
                "message": f"新一轮试走已受理（当前轮 {latest['round_no']}），不再接收旧轮 {target_no} 的补报",
                "current_round_no": latest["round_no"],
            },
        )
    if row["status"] != "open":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "round_suspended",
                "message": f"当前轮 {target_no} 已因分岔点或线路变更停用，等重新试走后再收补报、出结论",
                "suspended_reason": row["suspended_reason"],
            },
        )
    return row


# ---------------- 查询 ----------------


@router.get("", summary="当前轮布点核对总览（轮态/两卡/补报/保留结论）", tags=["布点核对-查询"])
def get_overview():
    with db.connection() as conn:
        settings = _settings_or_409(conn)
        current = recon_store.current_round(conn)
        if current is None:
            return {
                "round": None,
                "state": "no_round",
                "settings": settings,
                "layout": {
                    "fork_point": settings["fork_point"],
                    "original_route": settings["original_route"],
                    "detour_route": settings["detour_route"],
                    "distinct_points": reconcile.distinct_points(settings),
                    "point_count": len(reconcile.distinct_points(settings)),
                    "max_distinct_points": reconcile.MAX_DISTINCT_POINTS,
                },
                "cards": {"original": None, "detour": None},
                "pair_complete": False,
                "reports": [],
                "adopted_reports": [],
                "check": None,
                "check_fresh": False,
                "last_attempt": None,
            }
        return build_overview(conn, current["round_no"], settings)


@router.get("/rounds", summary="列出全部试走轮次", tags=["布点核对-轮次"])
def list_rounds():
    with db.connection() as conn:
        return {"rounds": recon_store.list_rounds(conn)}


@router.get("/rounds/{round_no}", summary="查看某轮详情（含试走卡、补报与结论留档）", tags=["布点核对-轮次"])
def get_round_detail(round_no: int):
    with db.connection() as conn:
        row = recon_store.get_round(conn, round_no)
        if row is None:
            raise HTTPException(
                status_code=404, detail={"error": "round_not_found", "round_no": round_no}
            )
        cards = recon_store.list_trial_cards(conn, round_no)
        reports = recon_store.list_reports(conn, round_no)
        return {
            "round": _round_brief(row),
            "layout_snapshot": row["layout_snapshot"],
            "cards": cards,
            "reports": reports,
            "check": row["last_result"],
            "last_attempt": row["last_attempt"],
        }


@router.get("/reports", summary="列出补报（默认当前轮，可按 round_no 查）", tags=["布点核对-补报"])
def list_reports(round_no: Optional[int] = None):
    with db.connection() as conn:
        if round_no is None:
            current = recon_store.current_round(conn)
            if current is None:
                return {"round_no": None, "reports": []}
            round_no = current["round_no"]
        if recon_store.get_round(conn, round_no) is None:
            raise HTTPException(
                status_code=404, detail={"error": "round_not_found", "round_no": round_no}
            )
        return {"round_no": round_no, "reports": recon_store.list_reports(conn, round_no)}


@router.post("/check", summary="对当前轮立即重新核对并出结论（无解 409，保留原核对）", tags=["布点核对-核对"])
def run_check():
    conflict: Optional[dict] = None
    body: Optional[dict] = None
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        current = recon_store.current_round(conn)
        if current is None:
            raise HTTPException(
                status_code=409,
                detail={"error": "no_active_round", "message": "尚未受理试走卡，无法核对"},
            )
        rn = current["round_no"]
        if current["status"] == "suspended":
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "round_suspended",
                    "message": "当前轮因分岔点或线路变更已停用，请重新试走",
                    "suspended_reason": current["suspended_reason"],
                },
            )
        attempt = evaluate_round(conn, rn, settings)
        if attempt is None:
            raise HTTPException(
                status_code=409,
                detail={"error": "cards_incomplete", "message": "原线与绕行线试走卡须各交一张"},
            )
        retained = recon_store.get_round(conn, rn)["last_result"]
        if not attempt["solvable"]:
            conflict = _conflict_detail(rn, attempt, retained, action="check")
        else:
            body = {"round_no": rn, "reconciliation": attempt}
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
    return body


# ---------------- 提交试走卡 ----------------


@router.post(
    "/trial-cards",
    summary="提交一张试走卡（原线/绕行线各一张，每张最多 80 笔，按卡内顺序匹配）",
    tags=["布点核对-试走卡"],
)
def submit_trial_card(payload: TrialCardIn):
    conflict: Optional[dict] = None
    body: Optional[dict] = None
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        round_row = _resolve_round_for_card(conn, payload.round_no)
        rn = round_row["round_no"]
        records = _card_records(payload.records)
        recon_store.upsert_trial_card(conn, rn, payload.route, payload.card_number, records)
        recon_store.snapshot_layout(conn, rn, settings)
        attempt = evaluate_round(conn, rn, settings)
        overview = build_overview(conn, rn, settings)
        if attempt is not None and not attempt["solvable"]:
            retained = recon_store.get_round(conn, rn)["last_result"]
            conflict = _conflict_detail(
                rn,
                attempt,
                retained,
                action=f"submit_{payload.route}_card",
                extra={"submitted_route": payload.route, "card_persisted": True},
            )
        else:
            body = {"accepted": True, "message": "试走卡已留存", **overview}
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
    return body


@router.post(
    "/trial-walk",
    summary="一次提交原线+绕行线两张试走卡并核对（须能用同一套布点解释）",
    tags=["布点核对-试走卡"],
)
def submit_trial_walk(payload: TrialWalkIn):
    conflict: Optional[dict] = None
    body: Optional[dict] = None
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        round_row = _resolve_round_for_card(conn, payload.round_no)
        rn = round_row["round_no"]
        recon_store.upsert_trial_card(
            conn, rn, "original", payload.original.card_number, _card_records(payload.original.records)
        )
        recon_store.upsert_trial_card(
            conn, rn, "detour", payload.detour.card_number, _card_records(payload.detour.records)
        )
        recon_store.snapshot_layout(conn, rn, settings)
        attempt = evaluate_round(conn, rn, settings)
        overview = build_overview(conn, rn, settings)
        assert attempt is not None
        if not attempt["solvable"]:
            retained = recon_store.get_round(conn, rn)["last_result"]
            conflict = _conflict_detail(
                rn, attempt, retained, action="submit_two_cards", extra={"cards_persisted": True}
            )
        else:
            body = {"accepted": True, "message": "两张试走卡已受理，整套布点核对有解", **overview}
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
    return body


# ---------------- 现场抄号补报 ----------------


@router.post(
    "/reports",
    status_code=status.HTTP_201_CREATED,
    summary="按轮次+点位补报现场抄号（计入本轮全部已采纳补报；无解则退回并保留原核对）",
    tags=["布点核对-补报"],
)
def submit_report(payload: SiteReportIn):
    conflict: Optional[dict] = None
    body: Optional[dict] = None
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        round_row = _resolve_round_for_report(conn, payload.round_no)
        rn = round_row["round_no"]
        # 点位必须属于当前布点集合（点号集合即设备编号集合）
        points = reconcile.distinct_points(settings)
        if payload.point not in points:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "error": "report_point_not_in_layout",
                    "message": f"补报点位 {payload.point} 不在布点点位集合 {points} 内",
                    "layout_points": points,
                },
            )
        report = recon_store.insert_report(
            conn, rn, payload.point, payload.device_number, payload.reporter, payload.note
        )
        attempt = evaluate_round(conn, rn, settings)
        overview = build_overview(conn, rn, settings)
        if attempt is not None and not attempt["solvable"]:
            # 本次补报导致无解：改记 rejected 留痕，不计入已采纳；原成功结论不动
            recon_store.mark_report_rejected(conn, report["id"], attempt.get("reason") or "no_solution")
            retained = recon_store.get_round(conn, rn)["last_result"]
            conflict = _conflict_detail(
                rn,
                attempt,
                retained,
                action="submit_report",
                extra={"rejected_report": recon_store.get_report(conn, report["id"])},
            )
        else:
            body = {
                "accepted": True,
                "message": "补报已采纳并计入本轮核对",
                "report": report,
                **overview,
            }
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
    return body


@router.delete(
    "/reports/{report_id}",
    summary="撤回一条补报（仅当前轮；撤回后按剩余已采纳补报重新核对）",
    tags=["布点核对-补报"],
)
def delete_report(report_id: int):
    conflict: Optional[dict] = None
    body: Optional[dict] = None
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        report = recon_store.get_report(conn, report_id)
        if report is None:
            raise HTTPException(status_code=404, detail={"error": "report_not_found", "report_id": report_id})
        current = recon_store.current_round(conn)
        if current is None or report["round_no"] != current["round_no"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "report_round_not_current",
                    "message": "只能撤回当前受理轮的补报",
                    "current_round_no": current["round_no"] if current else None,
                },
            )
        recon_store.delete_report(conn, report_id)
        attempt = evaluate_round(conn, report["round_no"], settings)
        overview = build_overview(conn, report["round_no"], settings)
        if attempt is not None and not attempt["solvable"]:
            retained = recon_store.get_round(conn, report["round_no"])["last_result"]
            conflict = _conflict_detail(
                report["round_no"], attempt, retained, action="delete_report"
            )
        else:
            body = {"deleted": report_id, **overview}
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict)
    return body


# ---------------- 显式轮次管理 ----------------


@router.post(
    "/rounds",
    status_code=status.HTTP_201_CREATED,
    summary="开始新一轮试走轮次（旧 open 轮转为 superseded；此后只收新轮补报）",
    tags=["布点核对-轮次"],
)
def create_round(payload: RoundCreateIn):
    with STATE_LOCK, db.connection() as conn:
        _settings_or_409(conn)
        # 若当前轮是改线停用态，保留 suspended 留痕；否则把旧 open 轮取代
        current = recon_store.current_round(conn)
        new_round = recon_store.create_round(conn, note=payload.note)
        if current is not None and current["status"] == "open":
            recon_store.supersede_open_rounds(conn, keep_round_no=new_round["round_no"])
        return {"message": f"已开启第 {new_round['round_no']} 轮试走", "round": _round_brief(new_round)}


# ---------------- 短路径别名（同一处理函数） ----------------

alias_router.add_api_route(
    "/api/trial-cards", submit_trial_card, methods=["POST"], tags=["布点核对"],
    summary="（别名）提交一张试走卡",
)
alias_router.add_api_route(
    "/api/trial-walk", submit_trial_walk, methods=["POST"], tags=["布点核对"],
    summary="（别名）一次提交两张试走卡",
)
alias_router.add_api_route(
    "/api/reports", submit_report, methods=["POST"], tags=["布点核对"],
    status_code=status.HTTP_201_CREATED,
    summary="（别名）补报现场抄号",
)
alias_router.add_api_route(
    "/api/reports", list_reports, methods=["GET"], tags=["布点核对"],
    summary="（别名）列出补报",
)
alias_router.add_api_route(
    "/api/layout-check", get_overview, methods=["GET"], tags=["布点核对"],
    summary="（别名）布点核对总览",
)
alias_router.add_api_route(
    "/api/layout-check", run_check, methods=["POST"], tags=["布点核对"],
    summary="（别名）立即重新核对",
)
