"""定向赛绕行验卡与完赛证服务（FastAPI）。

- 赛务录入分岔点号、分岔后两条线路和绕行启用时刻；
- 终点按卡号提交电子卡，合格才发证；原卡重试返回原证，同号换卡退回；
- 赛务可查询让全部完赛证继续有效的启用时刻范围（含限制上下界的证号），
  并在范围内更正启用时刻；改时越界就退回，继续用原时刻；
- 更正和发证以各自生效时的状态为准：发证按当时设置验卡并留档，
  更正按当时已发出的完赛证核定范围，不追溯、不预支。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Response, status

from . import db, domain, recon_store
from .recon_api import alias_router as recon_alias_router
from .recon_api import router as recon_router
from .schemas import (
    ActivationTimeIn,
    CardAccepted,
    CardIn,
    CertificateOut,
    SettingsIn,
    SettingsOut,
    ValidRangeOut,
)
from .state import STATE_LOCK

# 发证/更正与布点核对共用同一临界区：保证“按当时状态判定”不被并发打断


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="定向赛绕行验卡与布点核对服务",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "定向赛赛务 API：录入分岔点/两条线路/绕行启用时刻；终点提交电子卡验卡发证；"
        "查询并更正启用时刻，且已发出的完赛证必须继续有效。"
        "另含赛前布点核对：原线/绕行线各一张试走卡 + 按轮次点位的现场抄号补报，"
        "枚举至多 9 个点位的整套布点，逐点给出设备编号支持集与“一定装错”标记。"
    ),
)

app.include_router(recon_router)
app.include_router(recon_alias_router)


def _settings_or_409(conn) -> dict:
    settings = db.get_settings(conn)
    if settings is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "settings_not_configured", "message": "赛务尚未录入分岔设置"},
        )
    return settings


@app.get("/", summary="服务信息", tags=["查询"])
def root():
    return {"service": app.title, "docs": "/docs", "openapi": "/openapi.json"}


# ---------------- 赛务：设置与更正 ----------------

@app.get("/api/settings", response_model=SettingsOut, summary="查看当前分岔设置", tags=["赛务"])
def get_settings():
    with db.connection() as conn:
        settings = db.get_settings(conn)
    if settings is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "settings_not_configured", "message": "赛务尚未录入分岔设置"},
        )
    return settings


@app.put("/api/settings", response_model=SettingsOut, summary="录入分岔点、两条线路与启用时刻", tags=["赛务"])
def put_settings(payload: SettingsIn):
    with STATE_LOCK, db.connection() as conn:
        if db.count_certificates(conn) > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "settings_locked",
                    "message": "已发出完赛证，分岔点与线路不可整体重录；启用时刻请用 POST /api/settings/activation-time 更正",
                },
            )
        previous = db.get_settings(conn)
        layout_changed = previous is not None and (
            previous["fork_point"] != payload.fork_point
            or previous["original_route"] != payload.original_route
            or previous["detour_route"] != payload.detour_route
        )
        settings = {
            "fork_point": payload.fork_point,
            "original_route": payload.original_route,
            "detour_route": payload.detour_route,
            "activation_time": payload.activation_time,
            "updated_at": db.utc_now(),
        }
        db.save_settings(conn, settings)
        if layout_changed:
            # 分岔点或线路有变：停用当前布点核对轮，等重新试走后再收补报、出结论
            suspended = recon_store.suspend_current_round(conn, "fork_or_route_changed")
            settings["reconciliation_round_suspended"] = (
                suspended["round_no"] if suspended is not None and suspended["status"] == "suspended" else None
            )
        else:
            settings["reconciliation_round_suspended"] = None
        return settings


@app.get(
    "/api/settings/activation-time/valid-range",
    response_model=ValidRangeOut,
    summary="查询让全部完赛证继续有效的启用时刻范围",
    tags=["赛务"],
)
def get_valid_activation_range():
    with db.connection() as conn:
        settings = db.get_settings(conn)
        if settings is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": "settings_not_configured", "message": "赛务尚未录入分岔设置"},
            )
        return domain.valid_activation_range(db.list_cert_cards(conn), settings)


@app.post("/api/settings/activation-time", summary="更正绕行启用时刻（越界退回，继续用原时刻）", tags=["赛务"])
def correct_activation_time(payload: ActivationTimeIn):
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        valid_range = domain.valid_activation_range(db.list_cert_cards(conn), settings)
        new_time = payload.activation_time
        in_range = (
            valid_range["feasible"]
            and (valid_range["lower"] is None or valid_range["lower"] <= new_time)
            and (valid_range["upper"] is None or new_time <= valid_range["upper"])
        )
        if not in_range:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "activation_time_out_of_range",
                    "message": "改时越界，继续用原时刻",
                    "requested": new_time,
                    "kept": settings["activation_time"],
                    "valid_range": valid_range,
                },
            )
        previous = settings["activation_time"]
        db.update_activation_time(conn, new_time)
        return {
            "message": "启用时刻已更正",
            "previous_activation_time": previous,
            "activation_time": new_time,
            "valid_range": valid_range,
            "settings": db.get_settings(conn),
        }


# ---------------- 终点：提交电子卡 ----------------

@app.post(
    "/api/cards",
    response_model=CardAccepted,
    status_code=status.HTTP_201_CREATED,
    summary="按卡号提交电子卡，合格发证",
    tags=["终点"],
)
def submit_card(payload: CardIn, response: Response):
    records = [{"point": p.point, "time": p.time} for p in payload.records]
    with STATE_LOCK, db.connection() as conn:
        settings = _settings_or_409(conn)
        existing = db.get_card(conn, payload.card_number)
        if existing is not None:
            if existing["records_json"] != db.canonical_records(records):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error": "card_number_conflict", "message": "同号换卡退回：该卡号已登记不同的原卡"},
                )
            cert = db.get_certificate_by_card(conn, payload.card_number)
            if cert is not None:
                # 原卡重试返回原证
                response.status_code = status.HTTP_200_OK
                return {"created": False, "certificate": cert}
            # 原卡重试但此前未合格：按当前状态重新验卡（发证以生效时状态为准）
        else:
            db.insert_card(conn, payload.card_number, records)
        result = domain.validate_card(records, settings)
        if result["qualified"]:
            cert = db.insert_certificate(
                conn,
                card_number=payload.card_number,
                route_taken=result["route_taken"],
                fork_time=result["fork_time"],
                activation_time_used=settings["activation_time"],
            )
            outcome = ("issued", cert)
        else:
            # 原卡已留存，随事务正常提交后再退回本次发证请求
            outcome = ("unqualified", result)
    if outcome[0] == "unqualified":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": "card_not_qualified", "reason": outcome[1]["reason"]},
        )
    return {"created": True, "certificate": outcome[1]}


# ---------------- 查询 ----------------

@app.get("/api/cards/{card_number}", summary="查看登记的原卡及其完赛证", tags=["查询"])
def get_card(card_number: str):
    with db.connection() as conn:
        card = db.get_card(conn, card_number)
        if card is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": "card_not_found", "message": f"卡号 {card_number} 未登记"},
            )
        cert = db.get_certificate_by_card(conn, card_number)
        return {
            "card_number": card["card_number"],
            "records": card["records"],
            "first_seen_at": card["first_seen_at"],
            "certificate": cert,
        }


@app.get("/api/certificates", response_model=list[CertificateOut], summary="列出全部完赛证", tags=["查询"])
def list_certificates():
    with db.connection() as conn:
        return db.list_certificates(conn)


@app.get("/api/certificates/{cert_no}", response_model=CertificateOut, summary="按证号查看完赛证", tags=["查询"])
def get_certificate(cert_no: str):
    with db.connection() as conn:
        cert = db.get_certificate_by_no(conn, cert_no)
    if cert is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "certificate_not_found", "message": f"证号 {cert_no} 不存在"},
        )
    return cert
