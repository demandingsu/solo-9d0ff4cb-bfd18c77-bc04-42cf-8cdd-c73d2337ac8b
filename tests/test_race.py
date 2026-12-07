"""自测：验卡发证、原卡重试/换卡、启用时刻更正与冲突。"""

import pytest
from fastapi.testclient import TestClient

from app.main import app

SETTINGS = {
    "fork_point": 100,
    "original_route": [101, 102],
    "detour_route": [111, 112, 111],  # 绕行线重复经过 111，须分次打卡
    "activation_time": 36000,
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RACE_DB_PATH", str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def ready(client):
    r = client.put("/api/settings", json=SETTINGS)
    assert r.status_code == 200
    return client


def submit(client, card_number, records):
    return client.post(
        "/api/cards",
        json={"card_number": card_number, "records": [{"point": p, "time": t} for p, t in records]},
    )


def put_settings(client, **overrides):
    payload = {**SETTINGS, **overrides}
    return client.put("/api/settings", json=payload)


# ---------------- 设置 ----------------

def test_settings_not_configured(client):
    assert client.get("/api/settings").status_code == 404
    assert client.get("/api/settings/activation-time/valid-range").status_code == 404
    r = submit(client, "A001", [(100, 35000), (101, 35100), (102, 35200)])
    assert r.status_code == 409 and r.json()["detail"]["error"] == "settings_not_configured"
    r = client.post("/api/settings/activation-time", json={"activation_time": 36000})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "settings_not_configured"


def test_put_and_get_settings(client):
    r = put_settings(client)
    assert r.status_code == 200
    got = client.get("/api/settings").json()
    assert got["fork_point"] == 100
    assert got["original_route"] == [101, 102]
    assert got["detour_route"] == [111, 112, 111]
    assert got["activation_time"] == 36000
    # 尚未发证时可整体重录
    r = put_settings(client, activation_time=36100)
    assert r.status_code == 200
    assert client.get("/api/settings").json()["activation_time"] == 36100


# ---------------- 发证与验卡规则 ----------------

def test_qualified_original_route_issues_cert(ready):
    # 过岔 35000 < 36000，按原线 [101,102]；多打的 999 可跳过
    r = submit(ready, "A001", [(31, 34000), (100, 35000), (101, 35100), (999, 35150), (102, 35200)])
    assert r.status_code == 201
    body = r.json()
    assert body["created"] is True
    cert = body["certificate"]
    assert cert["cert_no"] == "CERT-0001"
    assert cert["card_number"] == "A001"
    assert cert["route_taken"] == "original"
    assert cert["fork_time"] == 35000
    assert cert["activation_time_used"] == 36000


def test_retry_same_card_returns_original_cert(ready):
    records = [(100, 35000), (101, 35100), (102, 35200)]
    first = submit(ready, "A001", records)
    assert first.status_code == 201
    retry = submit(ready, "A001", records)
    assert retry.status_code == 200
    assert retry.json()["created"] is False
    assert retry.json()["certificate"]["cert_no"] == first.json()["certificate"]["cert_no"]
    # 仍只有一张证
    assert len(ready.get("/api/certificates").json()) == 1


def test_same_number_different_card_rejected(ready):
    assert submit(ready, "A001", [(100, 35000), (101, 35100), (102, 35200)]).status_code == 201
    r = submit(ready, "A001", [(100, 35000), (101, 35101), (102, 35200)])
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "card_number_conflict"


def test_detour_required_at_or_after_activation(ready):
    # 过岔 36000 == 启用时刻，已到启用时刻，按绕行线 [111,112,111]
    r = submit(ready, "B001", [(100, 36000), (111, 36100), (112, 36200), (111, 36300)])
    assert r.status_code == 201
    assert r.json()["certificate"]["route_taken"] == "detour"
    # 过岔 37000 已过启用时刻，却走了原线 -> 不合格
    r = submit(ready, "B002", [(100, 37000), (101, 37100), (102, 37200)])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "card_not_qualified"


def test_fork_must_have_exactly_one_punch(ready):
    r = submit(ready, "C001", [(101, 35100), (102, 35200)])
    assert r.status_code == 422 and "恰有一笔" in r.json()["detail"]["reason"]
    r = submit(ready, "C002", [(100, 35000), (100, 35001), (101, 35100), (102, 35200)])
    assert r.status_code == 422 and "恰有一笔" in r.json()["detail"]["reason"]


def test_repeated_station_needs_separate_punches(ready):
    # 绕行线 [111,112,111]：111 只打一次不行
    r = submit(ready, "D001", [(100, 36000), (111, 36100), (112, 36200)])
    assert r.status_code == 422
    # 分次打两次 111 才行（中间多打的 500 跳过）
    r = submit(ready, "D002", [(100, 36000), (111, 36100), (112, 36200), (500, 36250), (111, 36300)])
    assert r.status_code == 201


def test_same_second_uses_card_order(ready):
    # 同秒依卡内顺序：分岔点那笔之后的 101 才算分岔后
    r = submit(ready, "E001", [(101, 35000), (100, 35000), (101, 35000), (102, 35001)])
    assert r.status_code == 201
    # 同秒的 101 排在分岔点之前，不算分岔后 -> 缺 101
    r = submit(ready, "E002", [(101, 35000), (100, 35000), (102, 35001)])
    assert r.status_code == 422


def test_unqualified_card_is_kept_and_swap_still_rejected(ready):
    bad = [(100, 37000), (101, 37100), (102, 37200)]  # 过岔已到启用时刻却走原线
    assert submit(ready, "F001", bad).status_code == 422
    card = ready.get("/api/cards/F001").json()
    assert card["certificate"] is None  # 原卡已留存
    r = submit(ready, "F001", [(100, 37000), (111, 37100), (112, 37200), (111, 37300)])
    assert r.status_code == 409  # 同号换卡退回


# ---------------- 有效范围与更正冲突 ----------------

def _issue_pair(ready):
    """发两张证：CERT-0001 过岔 35000 走原线；CERT-0002 过岔 37000 走绕行线。"""
    assert submit(ready, "A001", [(100, 35000), (101, 35100), (102, 35200)]).status_code == 201
    assert submit(ready, "B001", [(100, 37000), (111, 37100), (112, 37200), (111, 37300)]).status_code == 201


def test_valid_range_with_bounding_cert_nos(ready):
    _issue_pair(ready)
    r = ready.get("/api/settings/activation-time/valid-range")
    assert r.status_code == 200
    rng = r.json()
    assert rng["feasible"] is True
    assert rng["lower"] == 35001          # CERT-0001 要求 启用时刻 > 35000
    assert rng["upper"] == 37000          # CERT-0002 要求 启用时刻 <= 37000
    assert rng["lower_cert_nos"] == ["CERT-0001"]
    assert rng["upper_cert_nos"] == ["CERT-0002"]
    assert rng["certificate_count"] == 2


def test_correction_out_of_range_rejected_and_kept(ready):
    _issue_pair(ready)
    # 越下界：35000 会让 CERT-0001（过岔 35000 走原线）失效
    r = ready.post("/api/settings/activation-time", json={"activation_time": 35000})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "activation_time_out_of_range"
    assert detail["kept"] == 36000
    assert detail["valid_range"]["lower"] == 35001
    # 越上界：37001 会让 CERT-0002（过岔 37000 走绕行线）失效
    r = ready.post("/api/settings/activation-time", json={"activation_time": 37001})
    assert r.status_code == 409
    # 继续用原时刻
    assert ready.get("/api/settings").json()["activation_time"] == 36000


def test_correction_in_range_applies(ready):
    _issue_pair(ready)
    r = ready.post("/api/settings/activation-time", json={"activation_time": 37000})
    assert r.status_code == 200
    body = r.json()
    assert body["previous_activation_time"] == 36000
    assert body["activation_time"] == 37000
    assert ready.get("/api/settings").json()["activation_time"] == 37000


def test_issuance_uses_state_at_its_own_time(ready):
    _issue_pair(ready)
    ready.post("/api/settings/activation-time", json={"activation_time": 37000})
    # 更正后过岔 36500 < 37000，按原线验（更正前会按绕行线）
    r = submit(ready, "G001", [(100, 36500), (101, 36600), (102, 36700)])
    assert r.status_code == 201
    cert = r.json()["certificate"]
    assert cert["route_taken"] == "original"
    assert cert["activation_time_used"] == 37000  # 发证以生效时状态为准


def test_failed_card_passes_after_correction(ready):
    # 过岔 37000 已到启用时刻 36000，须走绕行线；此卡走了原线 -> 不合格
    records = [(100, 37000), (101, 37100), (102, 37200)]
    assert submit(ready, "H001", records).status_code == 422
    # 尚无完赛证，范围无界，更正到 37001 直接生效
    r = ready.post("/api/settings/activation-time", json={"activation_time": 37001})
    assert r.status_code == 200
    # 原卡重试：按更正后的状态验卡，合格发证
    r = submit(ready, "H001", records)
    assert r.status_code == 201
    assert r.json()["certificate"]["route_taken"] == "original"
    assert r.json()["certificate"]["activation_time_used"] == 37001


def test_settings_locked_after_certificates(ready):
    _issue_pair(ready)
    r = put_settings(ready, activation_time=36500)
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "settings_locked"


def test_unconstrained_cert_gives_unbounded_range(ready):
    # 分岔后打卡同时包含两条线 -> 任意启用时刻都有效，不约束范围
    r = submit(ready, "I001", [(100, 35000), (111, 35100), (112, 35200), (111, 35300), (101, 35400), (102, 35500)])
    assert r.status_code == 201
    rng = ready.get("/api/settings/activation-time/valid-range").json()
    assert rng["lower"] is None and rng["upper"] is None
    assert rng["lower_cert_nos"] == [] and rng["upper_cert_nos"] == []
    r = ready.post("/api/settings/activation-time", json={"activation_time": 99999})
    assert r.status_code == 200


def test_certificate_queries(ready):
    _issue_pair(ready)
    certs = ready.get("/api/certificates").json()
    assert [c["cert_no"] for c in certs] == ["CERT-0001", "CERT-0002"]
    assert ready.get("/api/certificates/CERT-0001").json()["card_number"] == "A001"
    assert ready.get("/api/certificates/CERT-9999").status_code == 404
    card = ready.get("/api/cards/B001").json()
    assert card["certificate"]["cert_no"] == "CERT-0002"
    assert ready.get("/api/cards/NOPE").status_code == 404
