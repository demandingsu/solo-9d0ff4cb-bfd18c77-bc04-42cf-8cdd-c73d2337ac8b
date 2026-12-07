"""布点核对自测：

- 正常整套布点（恒等安装 / 换位装错逐点定位 / 补报消歧）；
- 任务要求的三个必测场景：两卡各自对得上却无法共用布点、补报冲突、改线停用与新一轮；
- 轮次规则、每张卡 80 笔上限、≤9 点位上限、SQLite 跨重启留存、别名路径。
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app

LAYOUT = {
    "fork_point": 100,
    "original_route": [101, 102],
    "detour_route": [111, 112, 111],  # 绕行线重复经过 111，须分次打卡
    "activation_time": 36000,
}

# 两卡各自可解、但共享点 101 的归属互相矛盾的布点（6 个不同点位）
CLASH_LAYOUT = {
    "fork_point": 100,
    "original_route": [101, 102, 103],
    "detour_route": [101, 111, 112],
    "activation_time": 36000,
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RACE_DB_PATH", str(tmp_path / "recon.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def ready(client):
    r = client.put("/api/settings", json=LAYOUT)
    assert r.status_code == 200, r.text
    return client


def pts(seq):
    """[(点号, 时刻), ...] -> API records；纯点号序列也可。"""
    out = []
    for i, item in enumerate(seq):
        if isinstance(item, (tuple, list)):
            p, t = item
        else:
            p, t = item, 1000 + i
        out.append({"point": p, "time": t})
    return out


def walk(client, original, detour, **extra):
    body = {"original": {"records": pts(original)}, "detour": {"records": pts(detour)}}
    body.update(extra)
    return client.post("/api/reconciliation/trial-walk", json=body)


def card_submit(client, route, seq, **extra):
    body = {"route": route, "records": pts(seq)}
    body.update(extra)
    return client.post("/api/reconciliation/trial-cards", json=body)


def report(client, point, device_number, **extra):
    body = {"point": point, "device_number": device_number}
    body.update(extra)
    return client.post("/api/reconciliation/reports", json=body)


def point_map(check):
    return {p["point"]: p for p in check["points"]}


# ---------------- 输入约束 ----------------


def test_layout_must_have_at_most_nine_distinct_points(client):
    ten = {
        "fork_point": 1,
        "original_route": [2, 3, 4, 5],
        "detour_route": [6, 7, 8, 9, 10],
        "activation_time": 1,
    }
    r = client.put("/api/settings", json=ten)
    assert r.status_code == 422
    # 恰好 9 个可以
    nine = {**ten, "detour_route": [6, 7, 8, 9]}
    r = client.put("/api/settings", json=nine)
    assert r.status_code == 200, r.text
    assert r.json()["reconciliation_round_suspended"] is None


def test_trial_card_max_80_punches(ready):
    seq = [(100 + i, 1000 + i) for i in range(81)]
    r = card_submit(ready, "original", seq)
    assert r.status_code == 422
    r = walk(ready, list(range(80)), list(range(80)))
    # 80 笔本身通过字段校验（求解层面可能无解，但不是 422 长度错误）
    assert r.status_code in (200, 409)


def test_recon_requires_settings(client):
    assert client.get("/api/reconciliation").status_code == 409
    r = walk(client, [(100, 1)], [(100, 1)])
    assert r.status_code == 409 and r.json()["detail"]["error"] == "settings_not_configured"
    r = report(client, 100, 100)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "settings_not_configured"


# ---------------- 正常核对：恒等布点 ----------------


def test_identity_deployment_all_points_confirmed_correct(ready):
    r = walk(
        ready,
        [(100, 1000), (101, 1010), (102, 1020)],
        [(100, 1000), (111, 1010), (112, 1020), (111, 1030)],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "ready"
    check = body["check"]
    assert check["solvable"] is True
    assert check["solution_count"] == 1
    assert check["point_count"] == 5
    assert check["definitely_wrong_points"] == []
    pm = point_map(check)
    assert set(pm) == {100, 101, 102, 111, 112}
    for p, verdict in pm.items():
        assert verdict["verdict"] == "confirmed_correct"
        assert verdict["supported_devices"] == [p]
        assert verdict["certain_device"] == p
        assert verdict["definitely_wrong"] is False
    # 总览与显式核对接口一致
    ov = ready.get("/api/reconciliation").json()
    assert ov["state"] == "ready" and ov["check_fresh"] is True
    r = ready.post("/api/reconciliation/check")
    assert r.status_code == 200 and r.json()["reconciliation"]["solution_count"] == 1


# ---------------- 装错定位：101/102 互换，多打可跳过 ----------------


def test_swapped_devices_are_flagged_definitely_wrong(ready):
    # 真实布点：点位 101 装了编号 102 的器、点位 102 装了编号 101 的器；
    # 原线卡中多打一笔布点外的 888（可跳过）；绕行线两次 111 分次打卡。
    r = walk(
        ready,
        [(100, 1000), (102, 1010), (888, 1015), (101, 1020)],
        [(100, 1000), (111, 1010), (112, 1020), (111, 1030)],
    )
    assert r.status_code == 200, r.text
    check = r.json()["check"]
    assert check["solution_count"] == 1
    assert check["definitely_wrong_points"] == [101, 102]
    pm = point_map(check)
    assert pm[101]["supported_devices"] == [102]
    assert pm[101]["certain_device"] == 102
    assert pm[101]["verdict"] == "confirmed_wrong"
    assert pm[102]["supported_devices"] == [101]
    assert pm[100]["verdict"] == "confirmed_correct"
    assert pm[111]["supported_devices"] == [111]
    assert pm[112]["supported_devices"] == [112]


def test_repeated_station_needs_separate_punches(ready):
    # 绕行线完整序列长度 4（含分岔 + 两次 111），卡只有 3 笔 -> 无解退回
    r = card_submit(ready, "original", [(100, 1), (101, 2), (102, 3)])
    assert r.status_code == 200  # 第一张卡受理，等待绕行卡
    r = card_submit(ready, "detour", [(100, 1), (111, 2), (112, 3)])  # 缺第二次 111
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "reconciliation_no_solution"
    assert detail["reason"] == "card_route_mismatch"
    # 缺卡/无解状态下两卡仍已留存
    ov = ready.get("/api/reconciliation").json()
    assert ov["state"] == "no_solution"
    assert ov["cards"]["original"] is not None and ov["cards"]["detour"] is not None
    assert ov["cards"]["detour"]["punch_count"] == 3


# ---------------- 必测场景 1：两卡各自对得上，却无法共用布点 ----------------


def test_two_cards_each_match_but_no_shared_layout_separate_submissions(client):
    assert client.put("/api/settings", json=CLASH_LAYOUT).status_code == 200
    # 原线卡单独看：恒等排列即可解释
    r = card_submit(client, "original", [(100, 1), (101, 2), (102, 3), (103, 4)])
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "collecting" and r.json()["pair_complete"] is False
    # 绕行线卡单独看：要求 π(101)=102，与原线卡要求的 π(101)=101 冲突
    r = card_submit(client, "detour", [(100, 1), (102, 2), (111, 3), (112, 4)])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "reconciliation_no_solution"
    assert detail["reason"] == "no_shared_layout"
    diag = detail["diagnostics"]
    assert diag["original_card_satisfiable_alone"] is True
    assert diag["detour_card_satisfiable_alone"] is True
    assert diag["shared_layout_exists"] is False
    # 新轮没有“原核对”可保留
    assert detail["retained_check"] is None
    ov = client.get("/api/reconciliation").json()
    assert ov["state"] == "no_solution"
    assert ov["check"] is None


def test_clash_batch_endpoint_diagnostic(client):
    assert client.put("/api/settings", json=CLASH_LAYOUT).status_code == 200
    r = walk(
        client,
        [(100, 1), (101, 2), (102, 3), (103, 4)],
        [(100, 1), (102, 2), (111, 3), (112, 4)],
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "no_shared_layout"
    # 别名路径同样可用
    r = client.post(
        "/api/trial-walk",
        json={
            "original": {"records": pts([(100, 1), (101, 2), (102, 3), (103, 4)])},
            "detour": {"records": pts([(100, 1), (102, 2), (111, 3), (112, 4)])},
        },
    )
    assert r.status_code == 409


# ---------------- 必测场景 2：补报冲突 + 保留原核对 ----------------


def test_conflicting_reports_rejected_and_previous_check_retained(ready):
    # 先有一套恒等布点的成功核对
    r = walk(
        ready,
        [(100, 1), (101, 2), (102, 3)],
        [(100, 1), (111, 2), (112, 3), (111, 4)],
    )
    assert r.status_code == 200
    assert r.json()["check"]["definitely_wrong_points"] == []

    # 第一条补报与恒等结论一致，采纳
    r = report(ready, 101, 101, reporter="张三")
    assert r.status_code == 201, r.text
    assert r.json()["report"]["status"] == "adopted"
    assert r.json()["check"]["solution_count"] == 1

    # 第二条同点位不同抄号 -> 补报冲突：409 退回，该条留 rejected，原核对保留
    r = report(ready, 101, 102, reporter="李四")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "reconciliation_no_solution"
    assert detail["reason"] == "report_conflict"
    assert detail["rejected_report"]["status"] == "rejected"
    assert detail["rejected_report"]["device_number"] == 102
    retained = detail["retained_check"]
    assert retained is not None and retained["definitely_wrong_points"] == []

    ov = ready.get("/api/reconciliation").json()
    assert ov["state"] == "ready"  # 被拒补报不计入，输入指纹与保留结论一致
    assert ov["check"]["definitely_wrong_points"] == []
    statuses = {rep["id"]: rep["status"] for rep in ov["reports"]}
    assert any(s == "rejected" for s in statuses.values())
    adopted = [(r["point"], r["device_number"]) for r in ov["adopted_reports"]]
    assert adopted == [(101, 101)]

    # 撤回被拒补报后仍可正常核对
    rejected_id = [r["id"] for r in ov["reports"] if r["status"] == "rejected"][0]
    r = ready.delete(f"/api/reconciliation/reports/{rejected_id}")
    assert r.status_code == 200
    assert r.json()["state"] == "ready"


def test_report_contradicts_cards_then_corrected_report_accepted(ready):
    # 换位布点结论：点位 101 -> 设备 102
    r = walk(
        ready,
        [(100, 1), (102, 2), (101, 3)],
        [(100, 1), (111, 2), (112, 3), (111, 4)],
    )
    assert r.status_code == 200
    assert r.json()["check"]["definitely_wrong_points"] == [101, 102]

    # 错误补报（声称点位 101 抄到 101）与两卡矛盾 -> 退回并保留换位结论
    r = report(ready, 101, 101)
    assert r.status_code == 409
    assert r.json()["detail"]["retained_check"]["definitely_wrong_points"] == [101, 102]
    ov = ready.get("/api/reconciliation").json()
    assert ov["check"]["definitely_wrong_points"] == [101, 102]

    # 更正补报（与卡片推导一致）-> 采纳，结论仍为换位
    r = report(ready, 101, 102, reporter="王五")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["report"]["status"] == "adopted"
    assert body["check"]["definitely_wrong_points"] == [101, 102]
    assert (101, 102) in [(x["point"], x["device_number"]) for x in body["adopted_reports"]]


def test_report_outside_layout_rejected_422(ready):
    assert ready.post("/api/reconciliation/rounds", json={"note": "补报校验"}).status_code == 201
    r = report(ready, 999, 100)
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "report_point_not_in_layout"


def test_adopted_report_resolves_ambiguity(ready):
    # 原线卡多打一笔尾部 101：恒等与 101/102 互换两种布点都能子序列匹配
    r = walk(
        ready,
        [(100, 1), (101, 2), (102, 3), (101, 4)],
        [(100, 1), (111, 2), (112, 3), (111, 4)],
    )
    assert r.status_code == 200
    check = r.json()["check"]
    assert check["solution_count"] == 2
    pm = point_map(check)
    assert pm[101]["verdict"] == "ambiguous"
    assert pm[101]["supported_devices"] == [101, 102]
    assert check["definitely_wrong_points"] == []

    # 已采纳补报 π(101)=102 把整套布点唯一确定为互换
    r = report(ready, 101, 102)
    assert r.status_code == 201, r.text
    check = r.json()["check"]
    assert check["solution_count"] == 1
    assert check["definitely_wrong_points"] == [101, 102]
    assert point_map(check)[101]["supported_devices"] == [102]


# ---------------- 轮次规则与必测场景 3：改线停用 + 新一轮 ----------------


def test_round_lifecycle_and_new_round_reports_only(ready):
    # 第一轮：交两卡
    r = walk(
        ready,
        [(100, 1), (101, 2), (102, 3)],
        [(100, 1), (111, 2), (112, 3), (111, 4)],
    )
    assert r.status_code == 200
    round1 = r.json()["round"]["round_no"]
    assert round1 == 1

    # 显式开新一轮
    r = ready.post("/api/reconciliation/rounds", json={"note": "赛后复测"})
    assert r.status_code == 201
    round2 = r.json()["round"]["round_no"]
    assert round2 == 2

    rounds = ready.get("/api/reconciliation/rounds").json()["rounds"]
    by_no = {x["round_no"]: x for x in rounds}
    assert by_no[1]["status"] == "superseded"
    assert by_no[2]["status"] == "open"

    # 不带轮号的补报进入新轮
    r = report(ready, 100, 100)
    assert r.status_code == 201 and r.json()["round"]["round_no"] == 2
    # 旧轮补报/交卡一律不收
    r = report(ready, 101, 101, round_no=1)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "round_not_current"
    r = card_submit(ready, "original", [(100, 1)], round_no=1)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "round_not_current"
    # 旧轮详情仍可查（留档）
    r = ready.get("/api/reconciliation/rounds/1")
    assert r.status_code == 200 and r.json()["check"] is not None


def test_layout_change_suspends_round_and_rewalk_starts_new_round(ready):
    # 第一轮：换位布点核对出结论
    r = walk(
        ready,
        [(100, 1), (102, 2), (101, 3)],
        [(100, 1), (111, 2), (112, 3), (111, 4)],
    )
    assert r.status_code == 200
    assert r.json()["round"]["round_no"] == 1
    assert r.json()["check"]["definitely_wrong_points"] == [101, 102]

    # 赛务改绕行线（点集变化）-> 当前轮停用
    new_layout = {**LAYOUT, "detour_route": [111, 113, 111]}
    r = ready.put("/api/settings", json=new_layout)
    assert r.status_code == 200, r.text
    assert r.json()["reconciliation_round_suspended"] == 1

    ov = ready.get("/api/reconciliation").json()
    assert ov["state"] == "suspended"
    assert ov["round"]["status"] == "suspended"
    assert ov["round"]["suspended_reason"] == "fork_or_route_changed"

    # 停用期间不收补报、不出结论
    r = report(ready, 101, 101)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "round_suspended"
    r = ready.post("/api/reconciliation/check")
    assert r.status_code == 409 and r.json()["detail"]["error"] == "round_suspended"

    # 重新试走：不带 round_no 交新布局两卡 -> 自动开第 2 轮并出结论
    r = walk(
        ready,
        [(100, 1), (101, 2), (102, 3)],
        [(100, 1), (111, 2), (113, 3), (111, 4)],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["round"]["round_no"] == 2
    assert body["state"] == "ready"
    assert body["layout"]["distinct_points"] == [100, 101, 102, 111, 113]
    assert body["check"]["definitely_wrong_points"] == []

    rounds = {x["round_no"]: x for x in ready.get("/api/reconciliation/rounds").json()["rounds"]}
    assert rounds[1]["status"] == "suspended"
    assert rounds[2]["status"] == "open"

    # 新轮只收新轮补报；旧轮号被拒
    r = report(ready, 113, 113)
    assert r.status_code == 201 and r.json()["round"]["round_no"] == 2
    r = report(ready, 101, 101, round_no=1)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "round_not_current"


def test_activation_time_correction_does_not_suspend_recon_round(ready):
    walk(
        ready,
        [(100, 35000), (101, 35100), (102, 35200)],
        [(100, 37000), (111, 37100), (112, 37200), (111, 37300)],
    )
    # 只更正启用时刻（分岔/线路不变），不应停用核对轮
    r = ready.post("/api/settings/activation-time", json={"activation_time": 36500})
    assert r.status_code == 200
    ov = ready.get("/api/reconciliation").json()
    assert ov["round"]["status"] == "open" and ov["state"] == "ready"


# ---------------- 持久化与别名 ----------------


def test_recon_data_persists_across_client_restart(tmp_path, monkeypatch):
    db_file = tmp_path / "persist.db"
    monkeypatch.setenv("RACE_DB_PATH", str(db_file))
    with TestClient(app) as c1:
        assert c1.put("/api/settings", json=LAYOUT).status_code == 200
        r = walk(
            c1,
            [(100, 1), (102, 2), (101, 3)],
            [(100, 1), (111, 2), (112, 3), (111, 4)],
        )
        assert r.status_code == 200
        assert r.json()["round"]["round_no"] == 1

    # 重新启动服务（同一 SQLite 文件）：当前卡与结论仍在
    with TestClient(app) as c2:
        ov = c2.get("/api/reconciliation").json()
        assert ov["round"]["round_no"] == 1
        assert ov["round"]["status"] == "open"
        assert ov["cards"]["original"]["records"] == [
            {"point": 100, "time": 1},
            {"point": 102, "time": 2},
            {"point": 101, "time": 3},
        ]
        assert ov["check"]["definitely_wrong_points"] == [101, 102]
        assert c2.get("/api/reconciliation/rounds/1").json()["check"] is not None


def test_alias_routes_share_contract(ready):
    r = ready.post(
        "/api/trial-cards",
        json={"route": "original", "records": pts([(100, 1), (101, 2), (102, 3)])},
    )
    assert r.status_code == 200
    r = ready.post(
        "/api/trial-walk",
        json={
            "original": {"records": pts([(100, 1), (101, 2), (102, 3)])},
            "detour": {"records": pts([(100, 1), (111, 2), (112, 3), (111, 4)])},
        },
    )
    assert r.status_code == 200
    assert ready.get("/api/layout-check").json()["state"] == "ready"
    r = ready.post("/api/reports", json={"point": 100, "device_number": 100})
    assert r.status_code == 201
    assert ready.get("/api/reports").json()["round_no"] == 1


def test_delete_adopted_report_on_unsat_round_returns_409_not_500(client):
    # 冲突布局：先交原线卡 + 一条补报（卡不齐，补报采纳），再交冲突绕行卡 -> 无解
    assert client.put("/api/settings", json=CLASH_LAYOUT).status_code == 200
    assert card_submit(client, "original", [(100, 1), (101, 2), (102, 3), (103, 4)]).status_code == 200
    r = report(client, 101, 101)
    assert r.status_code == 201
    report_id = r.json()["report"]["id"]
    assert card_submit(client, "detour", [(100, 1), (102, 2), (111, 3), (112, 4)]).status_code == 409

    # 撤回那条已采纳补报：删除落库，但两卡仍无解 -> 409 业务冲突而不是 500
    r = client.delete(f"/api/reconciliation/reports/{report_id}")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "reconciliation_no_solution"
    remaining = client.get("/api/reconciliation/reports").json()["reports"]
    assert all(rep["id"] != report_id for rep in remaining)
