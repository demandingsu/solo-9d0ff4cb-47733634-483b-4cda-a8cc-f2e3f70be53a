"""回库方案用例层：排程落库、方案查询、领班确认下发与“关门作废→重排”状态机。

与既有 ``service.py`` 同样的分层：路由只做 HTTP 编解码，业务规则在这里和
``routing.py`` 落地。门况的唯一事实来源是 ``adjudication.recompute()`` 对
**已生效门记录**（``door_events``）的全量回放——pending 补登单尚未写入门
记录，不计入“已入账门况”。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Optional

from . import routing
from .adjudication import recompute
from .service import ApiError, get_hall_by_code
from .timeutil import now_iso


# ---------------------------------------------------------------- 读取拓扑 / 门况

def load_topology(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    halls = [dict(r) for r in conn.execute("SELECT * FROM halls ORDER BY id")]
    doors = [dict(r) for r in conn.execute("SELECT * FROM doors ORDER BY id")]
    return halls, doors


def current_door_open_map(conn: sqlite3.Connection) -> dict[int, bool]:
    """当前已入账门况：door_id -> 是否开启（与领班快照同一回放结果）。"""
    snap = recompute(conn)
    return {int(d["door_id"]): d["state"] == "open" for d in snap["door_states_now"]}


# ---------------------------------------------------------------- 方案视图

def _row_to_view(row: sqlite3.Row) -> dict[str, Any]:
    schedule = json.loads(row["schedule_json"])
    view: dict[str, Any] = {
        "id": row["id"],
        "plan_no": row["plan_no"],
        "status": row["status"],
        "cart1_label": row["cart1_label"],
        "cart2_label": row["cart2_label"],
        "min_rounds": row["min_rounds"],
        "rounds": schedule.get("rounds", []),
        "used_doors": schedule.get("used_doors", []),
        "carts": schedule.get("carts", []),
        "stats": schedule.get("stats", {}),
        "schedule_text": schedule.get("schedule_text", []),
        "constraints": schedule.get("constraints", routing.CONSTRAINT_DESCRIPTIONS),
        "zero_rounds": schedule.get("zero_rounds", False),
        "door_snapshot": json.loads(row["door_states_json"]),
        "open_door_codes": json.loads(row["open_door_codes_json"]),
        "used_door_ids": json.loads(row["used_door_ids_json"]),
        "note": row["note"],
        "replanned_from_id": row["replanned_from_id"],
        "superseded_by_id": row["superseded_by_id"],
        "void_reason": row["void_reason"],
        "confirm_check": json.loads(row["confirm_check_json"]) if row["confirm_check_json"] else None,
        "created_at": row["created_at"],
        "confirmed_at": row["confirmed_at"],
        "confirmed_by": row["confirmed_by"],
    }
    return view


def get_plan_row(conn: sqlite3.Connection, plan_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM return_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise ApiError(404, f"回库方案不存在：方案号 id={plan_id}（可用 GET /api/return-plans 查看全部）")
    return row


def get_plan_view(conn: sqlite3.Connection, plan_id: int) -> dict[str, Any]:
    return _row_to_view(get_plan_row(conn, plan_id))


def list_plans(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM return_plans ORDER BY id").fetchall()
    return [_row_to_view(r) for r in rows]


# ---------------------------------------------------------------- 排程 + 落库

def _resolve_cart(conn: sqlite3.Connection, raw: Any, index: int) -> dict[str, Any]:
    """把请求里的一辆车解析成 solver 需要的 cart 字典（含厅 id 与默认标识）。"""
    label = (raw.cart_label or "").strip() or f"器材车{index}"
    start = get_hall_by_code(conn, raw.start_hall_code)
    depot = get_hall_by_code(conn, raw.depot_hall_code)
    return {
        "label": label,
        "start_id": int(start["id"]),
        "depot_id": int(depot["id"]),
        "start_code": start["code"],
        "depot_code": depot["code"],
    }


def _solve(conn: sqlite3.Connection, cart1: dict[str, Any], cart2: dict[str, Any]) -> dict[str, Any]:
    halls, doors = load_topology(conn)
    door_open = current_door_open_map(conn)
    return routing.solve_return_plan(
        halls=halls, doors=doors, door_open=door_open, cart1=cart1, cart2=cart2
    )


def _persist_plan(
    conn: sqlite3.Connection,
    solution: dict[str, Any],
    cart1: dict[str, Any],
    cart2: dict[str, Any],
    door_open: dict[int, bool],
    doors: list[dict[str, Any]],
    *,
    note: Optional[str],
    replanned_from_id: Optional[int] = None,
) -> int:
    """把可行方案写入 return_plans，返回新方案 id（plan_no 随后回填）。"""
    codes = {d["id"]: d["code"] for d in doors}
    door_snapshot = [
        {"door_id": d["id"], "door_code": d["code"], "state": "open" if door_open.get(d["id"]) else "closed"}
        for d in doors
    ]
    open_codes = [d["code"] for d in doors if door_open.get(d["id"])]
    used_ids = [d["door_id"] for d in solution["used_doors"]]

    schedule = {
        "rounds": solution["rounds"],
        "used_doors": solution["used_doors"],
        "carts": solution["carts"],
        "stats": solution["stats"],
        "schedule_text": solution["schedule_text"],
        "constraints": solution["constraints"],
        "zero_rounds": solution.get("zero_rounds", False),
    }

    cur = conn.execute(
        "INSERT INTO return_plans("
        "plan_no, cart1_label, cart2_label, "
        "start1_id, depot1_id, start2_id, depot2_id, status, min_rounds, "
        "schedule_json, used_door_ids_json, door_states_json, open_door_codes_json, "
        "note, replanned_from_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_confirm', ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            f"RP-TMP-{uuid.uuid4().hex}", cart1["label"], cart2["label"],
            cart1["start_id"], cart1["depot_id"], cart2["start_id"], cart2["depot_id"],
            solution["min_rounds"],
            json.dumps(schedule, ensure_ascii=False),
            json.dumps(used_ids),
            json.dumps(door_snapshot, ensure_ascii=False),
            json.dumps(open_codes, ensure_ascii=False),
            note, replanned_from_id, now_iso(),
        ),
    )
    plan_id = int(cur.lastrowid)
    plan_no = f"RP-{plan_id:04d}"
    conn.execute("UPDATE return_plans SET plan_no = ? WHERE id = ?", (plan_no, plan_id))
    return plan_id


def create_return_plan(conn: sqlite3.Connection, body: Any) -> dict[str, Any]:
    """排一份新方案并落库为 pending_confirm；不可行抛 409（带原因/诊断）。"""
    cart1 = _resolve_cart(conn, body.cart1, 1)
    cart2 = _resolve_cart(conn, body.cart2, 2)
    solution = _solve(conn, cart1, cart2)
    if not solution.get("feasible"):
        raise ApiError(
            409,
            f"回库方案排不出（当前门况下无法满足最少轮与避让约束）：{solution['reason']}",
            details=solution,
        )

    halls, doors = load_topology(conn)
    door_open = current_door_open_map(conn)
    plan_id = _persist_plan(
        conn, solution, cart1, cart2, door_open, doors,
        note=body.note,
    )
    conn.commit()
    return get_plan_view(conn, plan_id)


# ---------------------------------------------------------------- 确认下发 + 核对 + 重排

def _closed_used_doors(
    row: sqlite3.Row, door_open: dict[int, bool], doors_by_id: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    used_ids = json.loads(row["used_door_ids_json"])
    closed: list[dict[str, Any]] = []
    for did in used_ids:
        if not door_open.get(int(did), False):
            d = doors_by_id.get(int(did))
            closed.append(
                {
                    "door_id": int(did),
                    "door_code": d["code"] if d else f"id={did}",
                    "current_state": "closed",
                }
            )
    return closed


def confirm_return_plan(
    conn: sqlite3.Connection, plan_id: int, confirmed_by: Optional[str]
) -> dict[str, Any]:
    """领班凭方案号确认下发。

    按下发时刻**已入账门况**核对方案途经门：
    - 全部仍开着 → 方案置 ``dispatched``，返回 ``dispatched=true``；
    - 有途经门已关 → 旧方案置 ``voided`` 并记录原因，按最新门况自动重排；
      新方案落库为 ``pending_confirm``（新方案号），返回
      ``result=replan_required``，**必须凭新方案号再次确认**；
    - 旧方案作废后连新方案也排不出 → 旧方案保持 voided，返回 409 与原因。

    方案未途经的“其余门”开关不参与核对，因此不影响下发。
    """
    row = get_plan_row(conn, plan_id)
    plan_no = row["plan_no"]

    if row["status"] == "dispatched":
        raise ApiError(409, f"方案 {plan_no} 已确认下发（确认人：{row['confirmed_by'] or '领班'}），不能重复下发。")
    if row["status"] == "voided":
        new_id = row["superseded_by_id"]
        new_no = f"RP-{int(new_id):04d}" if new_id else None
        hint = f"请凭新方案号 {new_no} 确认下发。" if new_no else "该方案已作废且无替代方案。"
        raise ApiError(409, f"方案 {plan_no} 已作废：{row['void_reason'] or '途经门况变化'}。{hint}")

    halls, doors = load_topology(conn)
    doors_by_id = {d["id"]: d for d in doors}
    door_open = current_door_open_map(conn)
    closed_used = _closed_used_doors(row, door_open, doors_by_id)

    check = {
        "checked_at": now_iso(),
        "basis": "按下发时刻已入账的 door_events 全量回放门况（pending 补登不计入）",
        "used_door_ids": json.loads(row["used_door_ids_json"]),
        "closed_used_doors": closed_used,
        "other_doors_ignored": True,
        "result": "stale" if closed_used else "ok",
    }

    confirmer = (confirmed_by or "").strip() or "领班"

    if not closed_used:
        conn.execute(
            "UPDATE return_plans SET status='dispatched', confirmed_at=?, confirmed_by=?, "
            "confirm_check_json=? WHERE id=?",
            (now_iso(), confirmer, json.dumps(check, ensure_ascii=False), plan_id),
        )
        conn.commit()
        view = get_plan_view(conn, plan_id)
        return {
            "dispatched": True,
            "result": "dispatched",
            "message": (
                f"方案 {plan_no} 已按下发时刻已入账门况核对通过（{len(view['used_doors'])} 扇途经门均开启；"
                "其余门的开关不影响本方案），确认下发。"
            ),
            "plan": view,
        }

    # ---- 途经门已关：旧方案作废，按最新门况重排 ----
    closed_codes = "、".join(x["door_code"] for x in closed_used)
    void_reason = (
        f"下发核对（{check['checked_at']}）发现方案途经门已关闭：{closed_codes}；"
        "旧方案作废，按最新门况重排，新方案须再次确认。"
    )
    conn.execute(
        "UPDATE return_plans SET status='voided', void_reason=?, confirm_check_json=? WHERE id=?",
        (void_reason, json.dumps(check, ensure_ascii=False), plan_id),
    )

    cart1 = {
        "label": row["cart1_label"],
        "start_id": row["start1_id"],
        "depot_id": row["depot1_id"],
    }
    cart2 = {
        "label": row["cart2_label"],
        "start_id": row["start2_id"],
        "depot_id": row["depot2_id"],
    }
    solution = routing.solve_return_plan(
        halls=halls, doors=doors, door_open=door_open, cart1=cart1, cart2=cart2
    )

    if not solution.get("feasible"):
        conn.commit()  # 旧方案的作废状态落库
        old_view = get_plan_view(conn, plan_id)
        raise ApiError(
            409,
            f"方案 {plan_no} 已因途经门 {closed_codes} 关闭而作废；按最新门况重排失败："
            f"{solution['reason']}",
            details={"voided_plan": old_view, "replan": solution},
        )

    new_id = _persist_plan(
        conn, solution, cart1, cart2, door_open, doors,
        note=row["note"], replanned_from_id=plan_id,
    )
    conn.execute(
        "UPDATE return_plans SET superseded_by_id=? WHERE id=?", (new_id, plan_id)
    )
    conn.commit()

    old_view = get_plan_view(conn, plan_id)
    new_view = get_plan_view(conn, new_id)
    return {
        "dispatched": False,
        "result": "replan_required",
        "message": (
            f"方案 {plan_no} 途经门 {closed_codes} 已关，旧方案已作废；"
            f"已按最新门况重排为新方案 {new_view['plan_no']}（{new_view['min_rounds']} 轮），"
            "新方案须由领班凭新方案号再次确认后才会下发。"
        ),
        "old_plan": old_view,
        "new_plan": new_view,
    }
