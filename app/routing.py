"""双器材车回库排程核心（纯计算模块，不依赖 FastAPI / SQLite）。

业务规则（对应本次新增的“回库 API”）
------------------------------------
闭馆后两辆器材车要各自回到自己的库房。输入每辆车的**起点厅**与**回库厅**，
按**当前已入账门况**（哪些门此刻开着）排出**轮数最少**的方案：

1. 每轮每车只能：原地等候，或穿过**一扇当前开着的门**（沿门表边走到另一端厅）。
2. 车一到自己的回库厅就停：此后各轮只能原地停驶，不再穿门。
3. 同一轮里两辆车**不能穿过同一扇门**。
4. 每一轮结束时，两辆车**不能停在同一个厅**。
5. 逐轮输出两车停在哪个厅、走哪扇门（或等候）。

算法：联合状态 BFS
-------------------
状态 ``(p1, p2)`` 是两车当前所在厅 id。从一个联合状态出发，枚举两车各自的
合法动作（等候 / 走一条开着的关联门），对动作组合施加约束 3、4，得到的每条
转移恰好耗时一轮。BFS 首次到达目标状态 ``(depot1, depot2)`` 时深度即**最少
轮数**；用父指针重建逐轮动作。

确定性：动作按“穿门（门编码升序）→ 等候”的固定顺序枚举，BFS 首次发现即
记父状态，因此同一输入永远得到同一份规范方案，便于 /docs 演示与测试锁定。
"""

from __future__ import annotations

from collections import deque
from typing import Any

#: 动作类型
WAIT = "wait"
MOVE = "move"

#: 联合状态数安全上限（厅-门图为博物馆规模的稀疏图，实际远小于此）。
MAX_JOINT_STATES = 100_000

#: 避让约束的文字说明（写入响应 diagnostics，便于 /docs 与交付文档引用）。
CONSTRAINT_DESCRIPTIONS = [
    "每轮每车可原地等候，或穿过一扇当前开着的门（每车每轮至多穿一门）",
    "同一轮两辆车不能穿过同一扇门",
    "每轮结束时两辆车不能停在同一个厅",
    "车辆到达各自回库厅后即停，后续轮次只原地等候",
]


def _code_maps(halls: list[dict[str, Any]]) -> tuple[dict[int, str], dict[str, int]]:
    by_id: dict[int, str] = {h["id"]: h["code"] for h in halls}
    by_code: dict[str, int] = {h["code"]: h["id"] for h in halls}
    return by_id, by_code


def _build_adjacency(
    doors: list[dict[str, Any]], door_open: dict[int, bool], *, only_open: bool
) -> dict[int, list[dict[str, Any]]]:
    """构造 厅id -> 关联门动作列表（含对端厅 id 与门编码）的邻接表。"""
    adj: dict[int, list[dict[str, Any]]] = {}
    for d in doors:
        is_open = bool(door_open.get(d["id"], False))
        if only_open and not is_open:
            continue
        a, b = d["hall_a_id"], d["hall_b_id"]
        edge = {
            "door_id": d["id"],
            "door_code": d["code"],
            "door_name": d.get("name"),
            "open": is_open,
        }
        adj.setdefault(a, []).append({**edge, "to_hall_id": b})
        adj.setdefault(b, []).append({**edge, "to_hall_id": a})
    for edges in adj.values():
        edges.sort(key=lambda e: (e["door_code"], e["door_id"]))
    return adj


def _bfs_path(
    adj: dict[int, list[dict[str, Any]]], start_id: int, goal_id: int
) -> list[dict[str, Any]] | None:
    """在给定邻接图上求一条最短厅路径，返回逐跳 ``{hall_id, door_id}``（含起点）。

    找不到返回 None。路径元素形如
    ``[{"hall_id": start}, {"hall_id": next, "door_id": ...}, ...]``。
    """
    if start_id == goal_id:
        return [{"hall_id": start_id}]
    prev: dict[int, tuple[int, int]] = {start_id: (-1, -1)}  # hall -> (prev_hall, door_id)
    q: deque[int] = deque([start_id])
    while q:
        cur = q.popleft()
        for edge in adj.get(cur, []):
            nxt = edge["to_hall_id"]
            if nxt in prev:
                continue
            prev[nxt] = (cur, edge["door_id"])
            if nxt == goal_id:
                path: list[dict[str, Any]] = [{"hall_id": goal_id}]
                node = goal_id
                while node != start_id:
                    p, did = prev[node]
                    path.append({"hall_id": p, "door_id": did})
                    node = p
                path.reverse()
                return path
            q.append(nxt)
    return None


def _cart_actions(
    cart: dict[str, Any], pos_id: int, open_adj: dict[int, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """生成某车在某厅的一轮全部合法动作（固定顺序：穿门按门编码，最后等候）。"""
    code_of = cart["_code_of"]
    depot_code = code_of[cart["depot_id"]]
    if pos_id == cart["depot_id"]:
        # 到库即停：只剩原地停驶一种动作。
        return [
            {
                "action": WAIT,
                "door_id": None,
                "door_code": None,
                "door_name": None,
                "from_hall_id": pos_id,
                "to_hall_id": pos_id,
                "note": f"已到达回库厅 {depot_code}，到库即停，本轮原地停驶",
            }
        ]
    moves: list[dict[str, Any]] = []
    for edge in open_adj.get(pos_id, []):
        moves.append(
            {
                "action": MOVE,
                "door_id": edge["door_id"],
                "door_code": edge["door_code"],
                "door_name": edge["door_name"],
                "from_hall_id": pos_id,
                "to_hall_id": edge["to_hall_id"],
                "note": (
                    f"穿过门 {edge['door_code']}"
                    f"（{code_of[pos_id]}→{code_of[edge['to_hall_id']]}）"
                ),
            }
        )
    wait = {
        "action": WAIT,
        "door_id": None,
        "door_code": None,
        "door_name": None,
        "from_hall_id": pos_id,
        "to_hall_id": pos_id,
        "note": "原地等候，本轮不穿门",
    }
    return moves + [wait]


def _cart_view(
    cart: dict[str, Any],
    action: dict[str, Any],
    *,
    round_no: int,
    end_hall_id: int,
) -> dict[str, Any]:
    code_of = cart["_code_of"]
    return {
        "cart_index": cart["index"],
        "cart_label": cart["label"],
        "action": action["action"],
        "from_hall_code": code_of[action["from_hall_id"]],
        "to_hall_code": code_of[end_hall_id],
        "door_id": action["door_id"],
        "door_code": action["door_code"],
        "door_name": action["door_name"],
        "note": action["note"],
        "round": round_no,
        "stopped_at_depot": (
            action["action"] == WAIT and action["from_hall_id"] == cart["depot_id"]
        ),
    }


def _build_round(
    round_no: int,
    carts: list[dict[str, Any]],
    prev_state: tuple[int, int],
    next_state: tuple[int, int],
    actions: tuple[dict[str, Any], dict[str, Any]],
) -> dict[str, Any]:
    c1, c2 = carts
    a1, a2 = actions
    cart_views = [
        _cart_view(c1, a1, round_no=round_no, end_hall_id=next_state[0]),
        _cart_view(c2, a2, round_no=round_no, end_hall_id=next_state[1]),
    ]
    end_halls = [
        {"cart_index": 1, "cart_label": c1["label"], "hall_code": c1["_code_of"][next_state[0]]},
        {"cart_index": 2, "cart_label": c2["label"], "hall_code": c2["_code_of"][next_state[1]]},
    ]
    parts: list[str] = []
    for v in cart_views:
        if v["action"] == MOVE:
            parts.append(
                f"{v['cart_label']} 停 {v['to_hall_code']}，走 {v['door_code']}"
                f"（{v['from_hall_code']}→{v['to_hall_code']}）"
            )
        elif v["stopped_at_depot"]:
            parts.append(f"{v['cart_label']} 停 {v['to_hall_code']}，已到库停驶")
        else:
            parts.append(f"{v['cart_label']} 停 {v['to_hall_code']}，原地等候")
    text = f"第 {round_no} 轮：" + "；".join(parts) + "。"
    return {
        "round": round_no,
        "carts": cart_views,
        "end_halls": end_halls,
        "text": text,
    }


def _diagnose_infeasible(
    *,
    halls: list[dict[str, Any]],
    doors: list[dict[str, Any]],
    door_open: dict[int, bool],
    carts: list[dict[str, Any]],
    explored: int,
    shared_depot: bool,
) -> dict[str, Any]:
    code_of, _ = _code_maps(halls)
    open_adj = _build_adjacency(doors, door_open, only_open=True)
    full_adj = _build_adjacency(doors, door_open, only_open=False)

    cart_paths: list[dict[str, Any]] = []
    blocked_messages: list[str] = []
    for cart in carts:
        path = _bfs_path(open_adj, cart["start_id"], cart["depot_id"])
        full_path = _bfs_path(full_adj, cart["start_id"], cart["depot_id"])
        open_halls = [code_of[step["hall_id"]] for step in path] if path else None
        # 路径中每个带 door_id 的节点记录的是“进入该节点的那一跳”所用门，
        # 按路径顺序收集即为逐跳门序列（终点节点不带 door_id）。
        open_door_ids = [step["door_id"] for step in path if "door_id" in step] if path else []
        open_doors = [
            next(d["code"] for d in doors if d["id"] == did) for did in open_door_ids
        ]
        closed_on_full: list[str] = []
        full_halls: list[str] | None = None
        if full_path is not None:
            full_halls = [code_of[step["hall_id"]] for step in full_path]
            for step in full_path:
                if "door_id" not in step:
                    continue
                d = next(d for d in doors if d["id"] == step["door_id"])
                if not door_open.get(d["id"], False):
                    closed_on_full.append(d["code"])
        cart_paths.append(
            {
                "cart_index": cart["index"],
                "cart_label": cart["label"],
                "start_hall_code": code_of[cart["start_id"]],
                "depot_hall_code": code_of[cart["depot_id"]],
                "open_reachable": path is not None,
                "open_path_halls": open_halls,
                "open_path_doors": open_doors,
                "topological_path_halls": full_halls,
                "closed_doors_on_topological_path": closed_on_full,
            }
        )
        if path is None:
            msg = (
                f"{cart['label']}（{code_of[cart['start_id']]}→"
                f"{code_of[cart['depot_id']]}）按当前开着的门没有可达通路"
            )
            if full_path is None:
                msg += "；门表拓扑中起点厅与回库厅分属不同连通分量，没有任何门相连"
            elif closed_on_full:
                msg += f"；门表上的通路经过当前关闭的门：{', '.join(closed_on_full)}"
            else:
                msg += "；拓扑有路但门状态异常"
            blocked_messages.append(msg)

    open_codes = [d["code"] for d in doors if door_open.get(d["id"], False)]
    closed_codes = [d["code"] for d in doors if not door_open.get(d["id"], False)]

    if blocked_messages:
        reason = "；".join(blocked_messages) + "。请门岗打开途经的门（或登记新的绕行门）后重新排程。"
    elif shared_depot:
        reason = (
            f"两辆车的回库厅都是 {code_of[carts[0]['depot_id']]}："
            "轮末不得同厅且到库即停，两车无法先后停入同一库房，约束下无解。"
            "请为两辆车指定各自不同的回库厅。"
        )
    else:
        reason = (
            "两车各自在当前开门下都有到达各自库房的通路，但联合避让约束下不存在可行方案："
            "同轮不能共用一扇门、轮末不能停在同一厅、到库即停；"
            "通常是共用一条无岔厅/并行门的通道且相向通行、无法会车避让。"
            "请打开可绕行的门、增设避让厅/并行门，或调整车辆起点/回库厅后重排。"
        )

    return {
        "feasible": False,
        "reason": reason,
        "constraints": CONSTRAINT_DESCRIPTIONS,
        "cart_independent_paths": cart_paths,
        "open_door_codes": open_codes,
        "closed_door_codes": closed_codes,
        "joint_states_explored": explored,
        "shared_depot": shared_depot,
    }


def solve_return_plan(
    *,
    halls: list[dict[str, Any]],
    doors: list[dict[str, Any]],
    door_open: dict[int, bool],
    cart1: dict[str, Any],
    cart2: dict[str, Any],
) -> dict[str, Any]:
    """求解双车最少轮回库方案。

    参数中的每个 cart 需含 ``label``、``start_id``、``depot_id``（厅 id）。
    ``door_open`` 为 ``door_id -> bool``（未列出的门视为关闭）。

    返回字典：
    - 可行：``{feasible: True, min_rounds, rounds, used_doors, carts, stats}``
    - 不可行：``{feasible: False, reason, diagnostics...}``（由
      :func:`_diagnose_infeasible` 生成，可直接作为 409 响应 details）。
    """
    code_of, _code_by = _code_maps(halls)
    carts = [
        {
            "index": 1,
            "label": cart1.get("label") or "器材车1",
            "start_id": int(cart1["start_id"]),
            "depot_id": int(cart1["depot_id"]),
            "_code_of": code_of,
        },
        {
            "index": 2,
            "label": cart2.get("label") or "器材车2",
            "start_id": int(cart2["start_id"]),
            "depot_id": int(cart2["depot_id"]),
            "_code_of": code_of,
        },
    ]
    c1, c2 = carts
    start_state = (c1["start_id"], c2["start_id"])
    goal_state = (c1["depot_id"], c2["depot_id"])
    shared_depot = c1["depot_id"] == c2["depot_id"]

    open_adj = _build_adjacency(doors, door_open, only_open=True)

    # 0 轮特例：两车都已在各自回库厅（含同一库房且初始就在库的字面情形）。
    if start_state == goal_state:
        rounds: list[dict[str, Any]] = []
        solution = _assemble_feasible(carts, doors, rounds, explored=1)
        solution["zero_rounds"] = True
        return solution

    # parent[state] = (prev_state, (action1, action2))；起点 parent 为 None。
    parent: dict[tuple[int, int], tuple[tuple[int, int], tuple[dict, dict]] | None] = {
        start_state: None
    }
    queue: deque[tuple[int, int]] = deque([start_state])
    goal_found = False

    while queue:
        state = queue.popleft()
        if state == goal_state:
            goal_found = True
            break
        if len(parent) > MAX_JOINT_STATES:
            return _diagnose_infeasible(
                halls=halls, doors=doors, door_open=door_open, carts=carts,
                explored=len(parent), shared_depot=shared_depot,
            ) | {"reason": (
                f"联合状态空间超过安全上限 {MAX_JOINT_STATES}，未完成排程；"
                "请缩小拓扑或联系管理员。"
            )}

        p1, p2 = state
        actions1 = _cart_actions(c1, p1, open_adj)
        actions2 = _cart_actions(c2, p2, open_adj)
        for a1 in actions1:
            for a2 in actions2:
                q1, q2 = a1["to_hall_id"], a2["to_hall_id"]
                # 约束 4：轮末不能停在同一个厅。
                if q1 == q2:
                    continue
                # 约束 3：同轮不能走同一扇门（任一车等候则不构成同门冲突）。
                if (
                    a1["action"] == MOVE
                    and a2["action"] == MOVE
                    and a1["door_id"] == a2["door_id"]
                ):
                    continue
                nxt = (q1, q2)
                if nxt in parent:
                    continue
                parent[nxt] = (state, (a1, a2))
                queue.append(nxt)

    if not goal_found:
        return _diagnose_infeasible(
            halls=halls, doors=doors, door_open=door_open, carts=carts,
            explored=len(parent), shared_depot=shared_depot,
        )

    # ---- 父指针重建逐轮方案 ----
    chain: list[tuple[tuple[int, int], tuple[int, int], tuple[dict, dict]]] = []
    cur = goal_state
    while parent[cur] is not None:
        prev_state, actions = parent[cur]  # type: ignore[misc]
        chain.append((prev_state, cur, actions))
        cur = prev_state
    chain.reverse()

    rounds = [
        _build_round(i + 1, carts, prev, nxt, actions)
        for i, (prev, nxt, actions) in enumerate(chain)
    ]
    return _assemble_feasible(carts, doors, rounds, explored=len(parent))


def _assemble_feasible(
    carts: list[dict[str, Any]], doors: list[dict[str, Any]],
    rounds: list[dict[str, Any]], *, explored: int,
) -> dict[str, Any]:
    """把重建出的轮次组装成对外响应（门视图去重、统计、可读文本）。"""
    door_by_id = {d["id"]: d for d in doors}
    used_ids: list[int] = []
    seen: set[int] = set()
    move_counts = [0, 0]
    wait_counts = [0, 0]
    for r in rounds:
        for v in r["carts"]:
            idx = v["cart_index"] - 1
            if v["action"] == MOVE:
                move_counts[idx] += 1
                did = v["door_id"]
                if did not in seen:
                    seen.add(did)
                    used_ids.append(did)
            else:
                wait_counts[idx] += 1

    used_doors = []
    for did in used_ids:
        d = door_by_id[did]
        used_doors.append(
            {
                "door_id": d["id"],
                "door_code": d["code"],
                "door_name": d.get("name"),
                "hall_a_code": carts[0]["_code_of"][d["hall_a_id"]],
                "hall_b_code": carts[0]["_code_of"][d["hall_b_id"]],
            }
        )

    cart_echo = [
        {
            "cart_index": c["index"],
            "cart_label": c["label"],
            "start_hall_code": c["_code_of"][c["start_id"]],
            "depot_hall_code": c["_code_of"][c["depot_id"]],
            "start_hall_id": c["start_id"],
            "depot_hall_id": c["depot_id"],
            "move_rounds": move_counts[c["index"] - 1],
            "wait_rounds": wait_counts[c["index"] - 1],
        }
        for c in carts
    ]

    schedule_text_lines = [r["text"] for r in rounds]
    if not rounds:
        schedule_text_lines = [
            "两辆车在排程开始时均已位于各自回库厅，无需轮次（0 轮方案）。"
        ]

    return {
        "feasible": True,
        "min_rounds": len(rounds),
        "rounds": rounds,
        "used_doors": used_doors,
        "carts": cart_echo,
        "stats": {
            "min_rounds": len(rounds),
            "total_move_rounds": sum(move_counts),
            "total_wait_rounds": sum(wait_counts),
            "move_rounds_by_cart": move_counts,
            "wait_rounds_by_cart": wait_counts,
            "joint_states_explored": explored,
        },
        "constraints": CONSTRAINT_DESCRIPTIONS,
        "schedule_text": schedule_text_lines,
    }
