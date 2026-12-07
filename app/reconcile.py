"""赛前布点核对核心逻辑（纯函数，不依赖 Web 与数据库）。

业务模型
--------
- 布点由赛务设置给出：分岔点 ``F``、分岔后原线序列 ``O``、绕行线序列 ``D``；
  分岔点与两条线路合计的不同点号集合 ``P`` 至多 9 个（``|P| <= 9``）。
- 打卡器用 ``P`` 这批点号编号，每个编号恰有一台、每处点位一台，
  因此“点位 p 上实际装的设备编号”构成一个双射 ``π: P(点位) -> P(设备号)``。
  装对时点号为 p 的设备就在点位 p，即 ``π(p) = p``；装错即 ``π`` 是别的排列。
- 原线/绕行线各有一张赛前试走卡，卡内按读卡顺序记录读到的设备编号。
  按卡内顺序把“从分岔点起的完整线路” ``[F] + 线路`` 匹配为打卡序列的子序列：
  多打可跳过，重复经过同一点须分次打卡（与验卡的子序列规则一致，但严格按卡内顺序，
  不按时刻重排）。
- 两张卡必须能被**同一个**排列 ``π`` 解释；赛务按轮次/点位补报的现场抄号
  是 ``π(p) = d`` 的硬约束（只计入已采纳补报）。

求解方式：``|P| <= 9``，直接枚举全部排列（至多 9! = 362880），
用“子序列自动机”（每个卡状态到各点号下一次出现位置的表）做 O(线路长度) 匹配，
对每个排列校验两张卡与补报约束，汇总每个点位在整套布点下可能由哪些设备编号支撑。
"""

from __future__ import annotations

import hashlib
import json
from itertools import permutations
from typing import Optional

Record = dict  # {"point": int(读到的设备编号), "time": int|None}
Report = dict  # {"point": int(点位号), "device_number": int(现场抄号)}
Layout = dict  # {"fork_point": int, "original_route": list[int], "detour_route": list[int]}

MAX_DISTINCT_POINTS = 9
MAX_CARD_PUNCHES = 80
MAX_EXAMPLE_LAYOUTS = 5


def distinct_points(layout: Layout) -> list[int]:
    """分岔点 + 原线 + 绕行线的全部不同点号（升序）。"""
    pts = [layout["fork_point"], *layout["original_route"], *layout["detour_route"]]
    return sorted({int(p) for p in pts})


def full_route(layout: Layout, route: str) -> list[int]:
    """从分岔点起的完整线路点号序列：``[分岔点] + 分岔后线路``。"""
    if route == "original":
        tail = layout["original_route"]
    elif route == "detour":
        tail = layout["detour_route"]
    else:
        raise ValueError(f"未知线路: {route}")
    return [int(layout["fork_point"]), *[int(p) for p in tail]]


def card_point_sequence(card: Optional[list[Record]]) -> list[int]:
    """试走卡按卡内顺序的设备编号序列。"""
    return [int(r["point"]) for r in (card or [])]


def is_subsequence(need: list[int], hay: list[int]) -> bool:
    """``need`` 是否为 ``hay`` 的子序列（朴素贪心，供外部/测试使用）。

    多打可跳过；重复经过同一站须按序出现同样多次。
    """
    it = iter(hay)
    for want in need:
        for got in it:
            if got == want:
                break
        else:
            return False
    return True


def input_fingerprint(
    layout: Layout,
    original_card: Optional[list[Record]],
    detour_card: Optional[list[Record]],
    adopted_reports: list[Report],
) -> str:
    """本次核对输入（布局 + 两卡点序 + 已采纳补报）的指纹，用于判断保留结论是否过期。"""
    payload = {
        "layout": {
            "fork_point": int(layout["fork_point"]),
            "original_route": [int(p) for p in layout["original_route"]],
            "detour_route": [int(p) for p in layout["detour_route"]],
        },
        "original_card": card_point_sequence(original_card),
        "detour_card": card_point_sequence(detour_card),
        "reports": sorted(
            ((int(r["point"]), int(r["device_number"])) for r in adopted_reports),
        ),
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---------------- 子序列自动机（热路径） ----------------


def _build_next_table(card_points: list[int], points: list[int]) -> list[list[int]]:
    """构造 ``nxt[state][vi]``：卡中下标 >= state 的、第一个等于 ``points[vi]`` 的位置。

    不存在时为 ``len(card_points)``。卡中布点集合之外的记录（多打/无关打卡）
    不会被查询，等价于可跳过的多余记录。
    """
    n = len(points)
    value_index = {p: i for i, p in enumerate(points)}
    m = len(card_points)
    nxt = [[m] * n for _ in range(m + 1)]
    nearest = [m] * n
    for j in range(m - 1, -1, -1):
        vi = value_index.get(card_points[j])
        if vi is not None:
            nearest[vi] = j
        nxt[j] = nearest.copy()
    return nxt


def _match_route(
    location_index_seq: list[int],
    assignment: tuple[int, ...],
    nxt: list[list[int]],
    card_len: int,
) -> bool:
    """在给定排列（assignment[点位下标] = 设备号下标）下，完整线路是否为卡的子序列。

    贪心取每个所需设备在当前位置之后的最早出现：对子序列存在性这是完备的。
    """
    state = 0
    for loc_i in location_index_seq:
        hit = nxt[state][assignment[loc_i]]
        if hit >= card_len:
            return False
        state = hit + 1
    return True


def _reports_fixed(
    reports: list[Report], points: list[int]
) -> tuple[list[tuple[int, int]], list[dict], bool]:
    """补报 -> 排列硬约束（下标形式），并检出矛盾/越界补报。

    返回 (fixed_idx, conflicts, impossible)：
    - fixed_idx: ``(点位下标, 设备号下标)``；
    - conflicts: 诊断信息；
    - impossible: 存在同点异号或补报点/抄号不在本批点号集合，任何排列都不满足。
    """
    value_index = {p: i for i, p in enumerate(points)}
    fixed_map: dict[int, int] = {}
    conflicts: list[dict] = []
    impossible = False
    for rep in reports:
        p, d = int(rep["point"]), int(rep["device_number"])
        pi = value_index.get(p)
        di = value_index.get(d)
        if pi is None:
            impossible = True
            conflicts.append(
                {
                    "kind": "report_point_not_in_layout",
                    "point": p,
                    "message": f"补报点位 {p} 不在布点点位集合 {points} 内",
                }
            )
            continue
        if di is None:
            impossible = True
            conflicts.append(
                {
                    "kind": "report_device_not_in_batch",
                    "point": p,
                    "device_number": d,
                    "message": f"点位 {p} 现场抄号 {d} 不在本批点号集合 {points} 内（打卡器用这批点号编号）",
                }
            )
            continue
        if pi in fixed_map and fixed_map[pi] != di:
            impossible = True
            conflicts.append(
                {
                    "kind": "same_point_conflicting_reports",
                    "point": p,
                    "reported_device_numbers": [points[fixed_map[pi]], d],
                    "message": f"点位 {p} 已有补报设备 {points[fixed_map[pi]]}，又补报 {d}，同一处不可能装两台",
                }
            )
        else:
            fixed_map.setdefault(pi, di)
    return list(fixed_map.items()), conflicts, impossible


def _exists_assignment_for_one_card(
    layout: Layout,
    route: str,
    card_points: list[int],
    points: list[int],
    fixed_idx: list[tuple[int, int]],
) -> tuple[bool, Optional[dict[int, int]]]:
    """忽略另一张卡时，是否存在满足该卡与补报的整套排列（用于无解诊断）。"""
    value_index = {p: i for i, p in enumerate(points)}
    loc_seq = [value_index[p] for p in full_route(layout, route)]
    nxt = _build_next_table(card_points, points)
    m = len(card_points)
    for assignment in permutations(range(len(points))):
        if any(assignment[pi] != di for pi, di in fixed_idx):
            continue
        if _match_route(loc_seq, assignment, nxt, m):
            return True, {points[i]: points[assignment[i]] for i in range(len(points))}
    return False, None


def check_deployment(
    layout: Layout,
    original_card: Optional[list[Record]],
    detour_card: Optional[list[Record]],
    adopted_reports: list[Report],
) -> dict:
    """求解当前轮两张试走卡 + 全部已采纳补报下的整套布点。

    返回 dict：
    - solvable: 是否存在至少一套完整布点；
    - reason/message/conflicts: 无解时的原因码与诊断；
    - solution_count: 满足全部证据的排列数（精确，至多 9!）；
    - points: 逐点列出有整套布点支持的设备编号与“一定装错”标记；
    - definitely_wrong_points: 点号本身不在其支持设备集合中的点位。
    """
    points = distinct_points(layout)
    n = len(points)
    value_index = {p: i for i, p in enumerate(points)}
    result: dict = {
        "solvable": False,
        "reason": None,
        "message": None,
        "conflicts": [],
        "point_count": n,
        "device_numbers": points,
        "routes": {
            "original": full_route(layout, "original"),
            "detour": full_route(layout, "detour"),
        },
        "adopted_reports": [
            {"point": int(r["point"]), "device_number": int(r["device_number"])}
            for r in adopted_reports
        ],
        "solution_count": 0,
        "example_layouts": [],
        "points": [],
        "definitely_wrong_points": [],
        "input_fingerprint": input_fingerprint(
            layout, original_card, detour_card, adopted_reports
        ),
    }

    if n > MAX_DISTINCT_POINTS:
        result["reason"] = "too_many_distinct_points"
        result["message"] = (
            f"分岔点与两条线路合计 {n} 个不同点位，超过最多 {MAX_DISTINCT_POINTS} 个的限制"
        )
        result["conflicts"].append({"kind": "layout_size_exceeded", "count": n})
        return result

    if original_card is None or detour_card is None:
        result["reason"] = "cards_incomplete"
        result["message"] = "原线与绕行线试走卡须各交一张才能核对"
        return result

    original_points = card_point_sequence(original_card)
    detour_points = card_point_sequence(detour_card)
    result["original_card_punches"] = len(original_points)
    result["detour_card_punches"] = len(detour_points)

    fixed_idx, report_conflicts, reports_impossible = _reports_fixed(adopted_reports, points)
    result["conflicts"].extend(report_conflicts)

    lo_idx = [value_index[p] for p in result["routes"]["original"]]
    ld_idx = [value_index[p] for p in result["routes"]["detour"]]
    nxt_o = _build_next_table(original_points, points)
    nxt_d = _build_next_table(detour_points, points)
    mo, md = len(original_points), len(detour_points)

    # 线路比卡还长时连一笔对一笔都不够，直接给长度诊断（枚举也会得 0）。
    length_problems = []
    if len(lo_idx) > mo:
        length_problems.append(
            {"route": "original", "route_length": len(lo_idx), "card_punches": mo}
        )
    if len(ld_idx) > md:
        length_problems.append(
            {"route": "detour", "route_length": len(ld_idx), "card_punches": md}
        )
    if length_problems:
        result["conflicts"].append({"kind": "card_shorter_than_route", "details": length_problems})

    supported_mask = [0] * n  # 每个点位“有整套布点支持的设备号下标”的位集
    examples: list[dict[int, int]] = []
    solution_count = 0

    if not reports_impossible and not length_problems:
        # 枚举全部双射：assignment[i] = 点位 points[i] 上所装设备的点号下标
        for assignment in permutations(range(n)):
            fixed_ok = True
            for pi, di in fixed_idx:
                if assignment[pi] != di:
                    fixed_ok = False
                    break
            if not fixed_ok:
                continue
            if not _match_route(lo_idx, assignment, nxt_o, mo):
                continue
            if not _match_route(ld_idx, assignment, nxt_d, md):
                continue
            solution_count += 1
            for i in range(n):
                supported_mask[i] |= 1 << assignment[i]
            if len(examples) < MAX_EXAMPLE_LAYOUTS:
                examples.append({points[i]: points[assignment[i]] for i in range(n)})

    result["solution_count"] = solution_count
    result["example_layouts"] = [
        {str(p): d for p, d in sorted(ex.items())} for ex in examples
    ]

    point_verdicts = []
    definitely_wrong = []
    if solution_count > 0:
        for i, p in enumerate(points):
            devices = [points[d] for d in range(n) if (supported_mask[i] >> d) & 1]
            # “若该点的点号不在其中，就标为一定装错”：
            # 点号 p 即编号为 p 的那台打卡器；若它在任何整套布点中都不可能位于点位 p，
            # 则编号 p 的设备一定被装到了别处（点位 p 上一定不是编号 p 的设备）。
            wrong = p not in devices
            if wrong:
                definitely_wrong.append(p)
            if devices == [p]:
                verdict = "confirmed_correct"  # 所有解都把编号 p 放在点位 p
            elif wrong:
                verdict = "confirmed_wrong"  # 所有解里点位 p 都不是编号 p
            else:
                verdict = "ambiguous"         # 可能装对，也可能存在换位，证据不足
            point_verdicts.append(
                {
                    "point": p,
                    "expected_device_number": p,
                    "supported_devices": devices,
                    "certain_device": devices[0] if len(devices) == 1 else None,
                    "point_number_supported": p in devices,
                    "definitely_wrong": wrong,
                    "verdict": verdict,
                }
            )
        result["points"] = point_verdicts
        result["definitely_wrong_points"] = definitely_wrong
        result["solvable"] = True
        return result

    # 无解时不产出逐点结论（points 保持空），改走下面的冲突诊断。
    o_ok, o_example = _exists_assignment_for_one_card(
        layout, "original", original_points, points, fixed_idx
    )
    d_ok, d_example = _exists_assignment_for_one_card(
        layout, "detour", detour_points, points, fixed_idx
    )
    result["diagnostics"] = {
        "original_card_satisfiable_alone": o_ok,
        "detour_card_satisfiable_alone": d_ok,
        "original_alone_example": {str(p): d for p, d in sorted(o_example.items())}
        if o_example
        else None,
        "detour_alone_example": {str(p): d for p, d in sorted(d_example.items())}
        if d_example
        else None,
        "shared_layout_exists": False,
    }

    if reports_impossible:
        reason = "report_conflict"
        message = "已采纳补报互相矛盾或指向布点外点位/设备号，不存在满足全部补报的布点"
    elif not o_ok or not d_ok:
        reason = "card_route_mismatch"
        bad = []
        if not o_ok:
            bad.append("原线")
        if not d_ok:
            bad.append("绕行线")
        message = f"{'、'.join(bad)}试走卡按卡内顺序无法匹配从分岔点起的完整线路（即使单独解释也无解）"
    elif o_ok and d_ok:
        reason = "no_shared_layout"
        message = "两张卡各自都能解释，但不存在同一套布点同时解释两张卡"
    else:
        reason = "constraints_inconsistent"
        message = "两张试走卡与已采纳补报无法被同一套布点解释"
    result["reason"] = reason
    result["message"] = message
    return result
