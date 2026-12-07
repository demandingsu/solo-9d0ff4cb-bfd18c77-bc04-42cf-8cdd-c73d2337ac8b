"""定向赛绕行验卡核心逻辑（纯函数，不依赖 Web 与数据库）。

规则要点：
- 分岔点须恰有一笔打卡；
- 只核对分岔后的打卡，按时刻查，同秒依卡内顺序；
- 过分岔时若已到启用时刻（过岔时刻 >= 启用时刻），按绕行线验卡，否则按原线；
- 线路点号序列须为分岔后打卡序列的子序列：多打可跳过，重复经过一站须分次打卡。
"""

from __future__ import annotations

from typing import Optional

Record = dict  # {"point": int, "time": int}
Settings = dict  # {"fork_point": int, "original_route": [...], "detour_route": [...], "activation_time": int}


def analyze_fork(records: list[Record], fork_point: int) -> tuple[Optional[tuple[int, list[int]]], Optional[str]]:
    """定位分岔点打卡，返回 ((过岔时刻, 分岔后点号序列), None) 或 (None, 错误原因)。

    “分岔后的打卡”按 (时刻, 卡内序号) 排序取严格排在分岔点之后的记录：
    时刻更晚的算分岔后；同秒的依卡内顺序，排在分岔点那笔之后的才算。
    """
    hits = [i for i, r in enumerate(records) if r["point"] == fork_point]
    if len(hits) != 1:
        return None, f"分岔点 {fork_point} 须恰有一笔打卡，实际 {len(hits)} 笔"
    fork_index = hits[0]
    fork_time = records[fork_index]["time"]
    after = sorted(
        (r["time"], i, r["point"])
        for i, r in enumerate(records)
        if (r["time"], i) > (fork_time, fork_index)
    )
    return (fork_time, [point for _, _, point in after]), None


def is_subsequence(route: list[int], points: list[int]) -> bool:
    """route 是否为 points 的子序列。

    多打可跳过（points 里多余的点不影响）；重复经过一站须分次打卡
    （route 里同一站出现几次，points 里就要按序出现几次）。
    """
    it = iter(points)
    for want in route:
        for got in it:
            if got == want:
                break
        else:
            return False
    return True


def expected_route(fork_time: int, settings: Settings) -> tuple[str, list[int]]:
    """过分岔时若已到启用时刻，按绕行线验卡，否则按原线。"""
    if fork_time >= settings["activation_time"]:
        return "detour", settings["detour_route"]
    return "original", settings["original_route"]


def validate_card(records: list[Record], settings: Settings) -> dict:
    """按给定设置验卡，返回 dict(qualified=..., ...)。"""
    analysis, err = analyze_fork(records, settings["fork_point"])
    if err:
        return {"qualified": False, "reason": err}
    fork_time, post_points = analysis
    route_name, route = expected_route(fork_time, settings)
    if not is_subsequence(route, post_points):
        label = "绕行线" if route_name == "detour" else "原线"
        return {
            "qualified": False,
            "reason": (
                f"过岔时刻 {fork_time} 应按{label}依次打卡 {route}，"
                f"分岔后实际打卡 {post_points}"
            ),
            "fork_time": fork_time,
            "expected_route": route_name,
        }
    return {"qualified": True, "fork_time": fork_time, "route_taken": route_name}


def _cert_bounds(records: list[Record], settings: Settings):
    """单张完赛证对启用时刻的约束：(lower, upper)，None 表示该侧无界。

    证书“继续有效”<=> 该卡在该启用时刻下重新验卡仍合格：
    - 仅满足绕行线：须 启用时刻 <= 过岔时刻，得上界；
    - 仅满足原线：  须 启用时刻 >  过岔时刻（整数秒即 >= 过岔时刻+1），得下界；
    - 两线都满足：  不约束；
    - 都不满足：    任何启用时刻都无法让其有效（正常流程不会出现）。
    """
    analysis, err = analyze_fork(records, settings["fork_point"])
    if err:
        return "infeasible"
    fork_time, post_points = analysis
    ok_original = is_subsequence(settings["original_route"], post_points)
    ok_detour = is_subsequence(settings["detour_route"], post_points)
    if ok_original and ok_detour:
        return (None, None)
    if ok_detour:
        return (None, fork_time)
    if ok_original:
        return (fork_time + 1, None)
    return "infeasible"


def valid_activation_range(cert_cards: list[tuple[str, list[Record]]], settings: Settings) -> dict:
    """让全部完赛证继续有效的启用时刻范围。

    cert_cards: [(证号, 原卡记录), ...]
    下界 = 各证下界的最大值，上界 = 各证上界的最小值；同时给出限制上下界的证号。
    """
    lowers: list[tuple[int, str]] = []
    uppers: list[tuple[int, str]] = []
    broken: list[str] = []
    for cert_no, records in cert_cards:
        bounds = _cert_bounds(records, settings)
        if bounds == "infeasible":
            broken.append(cert_no)
            continue
        lo, hi = bounds
        if lo is not None:
            lowers.append((lo, cert_no))
        if hi is not None:
            uppers.append((hi, cert_no))
    lower = max((b for b, _ in lowers), default=None)
    upper = min((b for b, _ in uppers), default=None)
    feasible = not broken and (lower is None or upper is None or lower <= upper)
    return {
        "feasible": feasible,
        "lower": lower,
        "upper": upper,
        "lower_cert_nos": sorted(c for b, c in lowers if b == lower),
        "upper_cert_nos": sorted(c for b, c in uppers if b == upper),
        "certificate_count": len(cert_cards),
        "broken_cert_nos": sorted(broken),
    }
