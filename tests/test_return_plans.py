"""回库 API 测试：双器材车最少轮避让排程、方案号确认下发、
下发前途经门关闭 → 旧方案作废 + 自动重排（新方案须再确认）、
无关门开关不影响下发、排不出时的原因诊断、重置清理与 OpenAPI 注册。

通过 FastAPI TestClient 走完整 HTTP 链路 + 临时 SQLite；
最少轮数还用测试内独立的联合状态 BFS 交叉核对。
"""

from __future__ import annotations

from collections import deque

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "return.db"), seed=False)
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ 辅助

def add_hall(c: TestClient, code: str, name: str | None = None) -> dict:
    r = c.post("/api/halls", json={"code": code, "name": name or f"展厅{code}"})
    assert r.status_code == 201, r.text
    return r.json()


def add_door(c: TestClient, code: str, a: str, b: str) -> dict:
    r = c.post("/api/doors", json={"code": code, "hall_a_code": a, "hall_b_code": b})
    assert r.status_code == 201, r.text
    return r.json()


def open_door(c: TestClient, door: str, actor: str = "门岗-测试") -> dict:
    r = c.post("/api/door-events", json={"door_code": door, "action": "open", "actor": actor})
    assert r.status_code == 201, r.text
    return r.json()


def close_door(c: TestClient, door: str, actor: str = "门岗-测试") -> dict:
    r = c.post("/api/door-events", json={"door_code": door, "action": "close", "actor": actor})
    assert r.status_code == 201, r.text
    return r.json()


def create_plan(c: TestClient, c1_start: str, c1_depot: str,
                c2_start: str, c2_depot: str, **extra) -> tuple[int, dict]:
    body = {
        "cart1": {"cart_label": "器材车1", "start_hall_code": c1_start, "depot_hall_code": c1_depot},
        "cart2": {"cart_label": "器材车2", "start_hall_code": c2_start, "depot_hall_code": c2_depot},
        **extra,
    }
    r = c.post("/api/return-plans", json=body)
    assert r.status_code == 201, r.text
    plan = r.json()
    return plan["id"], plan


def confirm(c: TestClient, plan_id: int, by: str = "领班-王"):
    return c.post(f"/api/return-plans/{plan_id}/confirm", json={"confirmed_by": by})


def get_plan(c: TestClient, plan_id: int) -> dict:
    r = c.get(f"/api/return-plans/{plan_id}")
    assert r.status_code == 200, r.text
    return r.json()


def assert_schedule_legal(plan: dict, open_codes: set[str]) -> None:
    """按题目全部约束校验一份方案，并核对终点。"""
    rounds = plan["rounds"]
    assert len(rounds) == plan["min_rounds"]
    positions = {1: plan["carts"][0]["start_hall_code"],
                 2: plan["carts"][1]["start_hall_code"]}
    depots = {1: plan["carts"][0]["depot_hall_code"],
              2: plan["carts"][1]["depot_hall_code"]}
    for r in rounds:
        assert [e["cart_index"] for e in r["end_halls"]] == [1, 2]
        end_codes = [e["hall_code"] for e in r["end_halls"]]
        # 轮末不同厅
        assert end_codes[0] != end_codes[1], f"第 {r['round']} 轮末同厅：{end_codes}"
        moves = [v for v in r["carts"] if v["action"] == "move"]
        # 同轮不同门
        if len(moves) == 2:
            assert moves[0]["door_code"] != moves[1]["door_code"], "同轮两车走了同一扇门"
        for v in r["carts"]:
            idx = v["cart_index"]
            if v["action"] == "move":
                assert v["door_code"] in open_codes, f"使用了关闭的门 {v['door_code']}"
                assert v["to_hall_code"] != v["from_hall_code"]
                # 每轮至多一扇门（结构上 action 只有一个 door_code）
                assert v["door_id"] is not None
                positions[idx] = v["to_hall_code"]
            else:
                positions[idx] = v["to_hall_code"]
                assert v["door_code"] is None
            # 到库即停：到达库房后的轮次只能 wait 且停在库房
            if positions[idx] == depots[idx] and r["round"] < len(rounds):
                later = [rr for rr in rounds if rr["round"] > r["round"]]
                for lr in later:
                    lv = next(x for x in lr["carts"] if x["cart_index"] == idx)
                    assert lv["action"] == "wait", "到库后又穿门，违反到库即停"
                    assert lv["to_hall_code"] == depots[idx]
    assert positions == depots, f"终点不是各自库房：{positions} vs {depots}"


def independent_min_rounds(halls: list[str], doors: list[tuple[str, str, str]],
                            open_codes: set[str], s1: str, d1: str,
                            s2: str, d2: str) -> int | None:
    """测试内独立实现的联合状态 BFS，交叉核对 API 声称的最少轮数。"""
    adj: dict[str, list[tuple[str, str]]] = {h: [] for h in halls}
    for code, a, b in doors:
        if code in open_codes:
            adj[a].append((b, code))
            adj[b].append((a, code))

    def actions(pos: str, depot: str):
        if pos == depot:
            return [(pos, None)]
        acts = [(pos, None)]  # wait
        acts += [(to, code) for to, code in sorted(adj[pos], key=lambda x: x[1])]
        return acts

    start = (s1, s2)
    goal = (d1, d2)
    q = deque([(start, 0)])
    seen = {start}
    while q:
        (p1, p2), depth = q.popleft()
        if (p1, p2) == goal:
            return depth
        for a1 in actions(p1, d1):
            for a2 in actions(p2, d2):
                q1, door1 = a1
                q2, door2 = a2
                if q1 == q2:
                    continue
                if door1 is not None and door2 is not None and door1 == door2:
                    continue
                nxt = (q1, q2)
                if nxt not in seen:
                    seen.add(nxt)
                    q.append((nxt, depth + 1))
    return None


# ------------------------------------------------------------------ 双车避让

def test_star_topology_avoidance_is_3_rounds_with_yield(client: TestClient):
    # 星形避让拓扑：P-Q 为公共岔厅 Q；车1 P→R（经 DPQ/DQR），车2 S→T（经 DSQ/DQT）
    for h in ["P", "Q", "R", "S", "T"]:
        add_hall(client, h)
    for code, a, b in [("DPQ", "P", "Q"), ("DQR", "Q", "R"),
                        ("DSQ", "S", "Q"), ("DQT", "Q", "T")]:
        add_door(client, code, a, b)
    for d in ["DPQ", "DQR", "DSQ", "DQT"]:
        open_door(client, d)

    pid, plan = create_plan(client, "P", "R", "S", "T")
    assert plan["plan_no"] == f"RP-{pid:04d}"
    assert plan["status"] == "pending_confirm"
    assert plan["min_rounds"] == 3
    assert [r["round"] for r in plan["rounds"]] == [1, 2, 3]

    # 规范方案（固定枚举顺序）：第 1 轮车1 先进 Q，车2 在 S 等候避让
    r1 = plan["rounds"][0]["carts"]
    assert r1[0]["cart_label"] == "器材车1"
    assert (r1[0]["action"], r1[0]["from_hall_code"], r1[0]["to_hall_code"], r1[0]["door_code"]) == \
        ("move", "P", "Q", "DPQ")
    assert r1[1]["action"] == "wait" and r1[1]["to_hall_code"] == "S"
    # 第 2 轮：车1 Q→R，车2 S→Q（不同门，轮末 R/Q 不同厅）
    r2 = plan["rounds"][1]["carts"]
    assert (r2[0]["door_code"], r2[0]["to_hall_code"]) == ("DQR", "R")
    assert (r2[1]["door_code"], r2[1]["to_hall_code"]) == ("DSQ", "Q")
    # 第 3 轮：车1 已到 R 库停驶，车2 Q→T
    r3 = plan["rounds"][2]["carts"]
    assert r3[0]["action"] == "wait" and r3[0]["stopped_at_depot"] is True
    assert (r3[1]["door_code"], r3[1]["to_hall_code"]) == ("DQT", "T")

    assert_schedule_legal(plan, {"DPQ", "DQR", "DSQ", "DQT"})
    # 与独立 BFS 的最少轮数一致
    opt = independent_min_rounds(
        ["P", "Q", "R", "S", "T"],
        [("DPQ", "P", "Q"), ("DQR", "Q", "R"), ("DSQ", "S", "Q"), ("DQT", "Q", "T")],
        {"DPQ", "DQR", "DSQ", "DQT"}, "P", "R", "S", "T")
    assert opt == 3 == plan["min_rounds"]
    # 逐轮文本可读且包含两车信息
    assert all("第" in line and "轮" in line for line in plan["schedule_text"])
    assert "DPQ" in plan["schedule_text"][0]


def test_chain_staggered_conveyor_two_rounds(client: TestClient):
    # 4 厅链 A-B-C-D + 独立块 E-F；两车同向错峰共用 D2
    for h in ["A", "B", "C", "D", "E", "F"]:
        add_hall(client, h)
    for code, a, b in [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D"), ("D4", "E", "F")]:
        add_door(client, code, a, b)
    for d in ["D1", "D2", "D3", "D4"]:
        open_door(client, d)

    pid, plan = create_plan(client, "A", "C", "B", "D")
    assert plan["min_rounds"] == 2
    r1 = plan["rounds"][0]["carts"]
    assert [v["door_code"] for v in r1 if v["action"] == "move"] == ["D1", "D2"]
    assert [v["to_hall_code"] for v in r1] == ["B", "C"]
    r2 = plan["rounds"][1]["carts"]
    assert [v["door_code"] for v in r2 if v["action"] == "move"] == ["D2", "D3"]
    assert [v["to_hall_code"] for v in r2] == ["C", "D"]
    assert_schedule_legal(plan, {"D1", "D2", "D3", "D4"})
    opt = independent_min_rounds(
        ["A", "B", "C", "D", "E", "F"],
        [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D"), ("D4", "E", "F")],
        {"D1", "D2", "D3", "D4"}, "A", "C", "B", "D")
    assert opt == 2


def test_parallel_doors_allow_same_hall_pair_distinct_doors(client: TestClient):
    add_hall(client, "P"); add_hall(client, "Q")
    add_door(client, "DX1", "P", "Q")
    add_door(client, "DX2", "P", "Q")  # 同对厅的第二扇门（编码不同即合法）
    open_door(client, "DX1"); open_door(client, "DX2")
    pid, plan = create_plan(client, "P", "Q", "Q", "P")
    assert plan["min_rounds"] == 1
    moves = [v for r in plan["rounds"] for v in r["carts"] if v["action"] == "move"]
    assert {v["door_code"] for v in moves} == {"DX1", "DX2"}
    assert_schedule_legal(plan, {"DX1", "DX2"})


# ------------------------------------------------------------------ 排不出

def test_head_on_chain_infeasible_returns_reason_and_diagnostics(client: TestClient):
    for h in ["A", "B", "C", "D"]:
        add_hall(client, h)
    for code, a, b in [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D")]:
        add_door(client, code, a, b)
    for d in ["D1", "D2", "D3"]:
        open_door(client, d)

    r = client.post("/api/return-plans", json={
        "cart1": {"start_hall_code": "A", "depot_hall_code": "D"},
        "cart2": {"start_hall_code": "D", "depot_hall_code": "A"},
    })
    assert r.status_code == 409, r.text
    body = r.json()
    assert "排不出" in body["detail"] or "无解" in body["detail"]
    diag = body["details"]
    assert diag["feasible"] is False
    # 两车各自在开门图上都可达 -> 诊断指向联合避让死锁
    paths = {p["cart_index"]: p for p in diag["cart_independent_paths"]}
    assert paths[1]["open_reachable"] is True and paths[2]["open_reachable"] is True
    assert "避让" in diag["reason"] or "会车" in diag["reason"]
    # 不可行方案不落库
    assert client.get("/api/return-plans").json() == []


def test_closed_route_door_infeasible_names_it(client: TestClient):
    for h in ["A", "B", "C", "D", "E", "F"]:
        add_hall(client, h)
    for code, a, b in [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D"), ("D4", "E", "F")]:
        add_door(client, code, a, b)
    open_door(client, "D1"); open_door(client, "D3"); open_door(client, "D4")
    # D2 保持关闭：A→D 断在 D2
    r = client.post("/api/return-plans", json={
        "cart1": {"start_hall_code": "A", "depot_hall_code": "D"},
        "cart2": {"start_hall_code": "E", "depot_hall_code": "F"},
    })
    assert r.status_code == 409, r.text
    assert "D2" in r.json()["detail"]
    diag = r.json()["details"]
    p1 = next(p for p in diag["cart_independent_paths"] if p["cart_index"] == 1)
    assert p1["open_reachable"] is False
    assert p1["closed_doors_on_topological_path"] == ["D2"]


def test_same_depot_infeasible_with_clear_reason(client: TestClient):
    add_hall(client, "A"); add_hall(client, "B")
    add_door(client, "D1", "A", "B")
    open_door(client, "D1")
    r = client.post("/api/return-plans", json={
        "cart1": {"start_hall_code": "B", "depot_hall_code": "A"},
        "cart2": {"start_hall_code": "B", "depot_hall_code": "A"},
    })
    assert r.status_code == 409
    assert "回库厅都是 A" in r.json()["detail"]


def test_unknown_hall_returns_404(client: TestClient):
    add_hall(client, "A")
    r = client.post("/api/return-plans", json={
        "cart1": {"start_hall_code": "NOPE", "depot_hall_code": "A"},
        "cart2": {"start_hall_code": "A", "depot_hall_code": "A"},
    })
    assert r.status_code == 404


def test_zero_rounds_when_both_already_at_depot(client: TestClient):
    add_hall(client, "A"); add_hall(client, "B")
    add_door(client, "D1", "A", "B")
    pid, plan = create_plan(client, "A", "A", "B", "B")
    assert plan["min_rounds"] == 0 and plan["rounds"] == []
    assert plan["zero_rounds"] is True
    r = confirm(client, pid)
    assert r.status_code == 200 and r.json()["dispatched"] is True


# ------------------------------------------------------------------ 确认下发

def test_confirm_with_current_doors_dispatches_and_blocks_repeat(client: TestClient):
    for h in ["P", "Q", "R", "S", "T"]:
        add_hall(client, h)
    for code, a, b in [("DPQ", "P", "Q"), ("DQR", "Q", "R"),
                        ("DSQ", "S", "Q"), ("DQT", "Q", "T")]:
        add_door(client, code, a, b)
    for d in ["DPQ", "DQR", "DSQ", "DQT"]:
        open_door(client, d)
    pid, plan = create_plan(client, "P", "R", "S", "T")

    r = confirm(client, pid, by="领班-赵")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dispatched"] is True and body["result"] == "dispatched"
    assert body["plan"]["status"] == "dispatched"
    assert body["plan"]["confirmed_by"] == "领班-赵"
    assert body["plan"]["confirmed_at"]
    assert body["plan"]["confirm_check"]["result"] == "ok"
    assert body["plan"]["confirm_check"]["closed_used_doors"] == []

    got = get_plan(client, pid)
    assert got["status"] == "dispatched"
    # 重复确认 -> 409
    r2 = confirm(client, pid)
    assert r2.status_code == 409 and "已确认下发" in r2.json()["detail"]
    # 不存在的方案号 -> 404
    assert client.get("/api/return-plans/9999").status_code == 404
    r3 = confirm(client, 9999)
    assert r3.status_code == 404
    # 列表包含该方案
    ids = [p["id"] for p in client.get("/api/return-plans").json()]
    assert pid in ids


def test_unrelated_door_open_close_does_not_block_dispatch(client: TestClient):
    # 车1 C1→C2 走 D12；车2 已在自己库房 X1（0 轮）；无关门 DX 连 X1-X2
    add_hall(client, "C1"); add_hall(client, "C2")
    add_hall(client, "X1"); add_hall(client, "X2")
    add_door(client, "D12", "C1", "C2")
    add_door(client, "DX", "X1", "X2")
    open_door(client, "D12")
    pid, plan = create_plan(client, "C1", "C2", "X1", "X1")
    assert [d["door_code"] for d in plan["used_doors"]] == ["D12"]

    # 排程后、确认前：无关门 DX 先开后关（门岗照常报）
    open_door(client, "DX")
    close_door(client, "DX")
    r = confirm(client, pid)
    assert r.status_code == 200, r.text
    assert r.json()["dispatched"] is True
    check = r.json()["plan"]["confirm_check"]
    assert check["closed_used_doors"] == [] and check["other_doors_ignored"] is True


# ------------------------------------------------------------------ 关门 → 作废 → 重排 → 再确认

def test_close_route_door_before_confirm_voids_and_replans(client: TestClient):
    # 矩形双通路：P-R 有北道 RN1+RN2 与南道 RS1+RS2；车2 U→V 走 RUV
    for h in ["P", "Q", "R", "S", "U", "V"]:
        add_hall(client, h)
    for code, a, b in [
        ("RN1", "P", "Q"), ("RN2", "Q", "R"),
        ("RS1", "P", "S"), ("RS2", "S", "R"), ("RUV", "U", "V"),
    ]:
        add_door(client, code, a, b)
    for d in ["RN1", "RN2", "RS1", "RS2", "RUV"]:
        open_door(client, d)

    old_id, old = create_plan(client, "P", "R", "U", "V")
    old_used = [d["door_code"] for d in old["used_doors"]]
    assert "RN1" in old_used  # 规范方案首选北道
    closed_code = old["rounds"][0]["carts"][0]["door_code"]
    assert closed_code == "RN1"

    # 下发前门岗把方案第 1 轮途经门 RN1 关掉（已入账）
    close_door(client, closed_code)

    # 领班凭旧方案号确认 → 核对发现途经门已关
    r = confirm(client, old_id, by="领班-钱")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dispatched"] is False
    assert body["result"] == "replan_required"
    assert closed_code in body["message"]
    old_view = body["old_plan"]
    new = body["new_plan"]
    assert old_view["id"] == old_id and old_view["status"] == "voided"
    assert closed_code in (old_view["void_reason"] or "")
    assert old_view["confirm_check"]["result"] == "stale"
    assert [x["door_code"] for x in old_view["confirm_check"]["closed_used_doors"]] == [closed_code]
    # 新方案是新方案号、待确认、回指旧方案
    assert new["id"] != old_id
    assert new["plan_no"] == f"RP-{new['id']:04d}"
    assert new["status"] == "pending_confirm"
    assert new["replanned_from_id"] == old_id
    new_used = [d["door_code"] for d in new["used_doors"]]
    assert closed_code not in new_used            # 不再走已关门
    assert {"RS1", "RS2"} <= set(new_used)        # 改走南道绕行
    assert_schedule_legal(new, {"RN2", "RS1", "RS2", "RUV"})  # RN1 已关
    opt = independent_min_rounds(
        ["P", "Q", "R", "S", "U", "V"],
        [("RN1", "P", "Q"), ("RN2", "Q", "R"), ("RS1", "P", "S"),
         ("RS2", "S", "R"), ("RUV", "U", "V")],
        {"RN2", "RS1", "RS2", "RUV"}, "P", "R", "U", "V")
    assert new["min_rounds"] == opt == 2

    # 旧方案再确认 -> 409 并提示新方案号
    r_old = confirm(client, old_id)
    assert r_old.status_code == 409
    assert "已作废" in r_old.json()["detail"] and new["plan_no"] in r_old.json()["detail"]

    # 新方案必须再确认；确认后才下发
    r_new = confirm(client, new["id"], by="领班-钱")
    assert r_new.status_code == 200, r_new.text
    assert r_new.json()["dispatched"] is True
    assert r_new.json()["plan"]["status"] == "dispatched"
    assert r_new.json()["plan"]["confirmed_by"] == "领班-钱"

    # 库内关联：旧方案被新方案取代
    old_after = get_plan(client, old_id)
    assert old_after["status"] == "voided"
    assert old_after["superseded_by_id"] == new["id"]
    new_after = get_plan(client, new["id"])
    assert new_after["status"] == "dispatched"


def test_replan_impossible_when_last_route_door_closes(client: TestClient):
    for h in ["A", "B", "C", "D", "E", "F"]:
        add_hall(client, h)
    for code, a, b in [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D"), ("D4", "E", "F")]:
        add_door(client, code, a, b)
    for d in ["D1", "D2", "D3", "D4"]:
        open_door(client, d)
    pid, plan = create_plan(client, "A", "D", "E", "F")
    assert plan["min_rounds"] == 3
    # 关掉 A 唯一关联门 D1 -> A→D 彻底无路
    close_door(client, "D1")
    r = confirm(client, pid)
    assert r.status_code == 409, r.text
    body = r.json()
    assert "作废" in body["detail"] and "重排失败" in body["detail"]
    assert body["details"]["voided_plan"]["status"] == "voided"
    assert body["details"]["replan"]["feasible"] is False
    # 旧方案作废状态已落库
    assert get_plan(client, pid)["status"] == "voided"
    # 没有产生新方案
    assert len(client.get("/api/return-plans").json()) == 1


# ------------------------------------------------------------------ 管理 / OpenAPI

def test_reset_clears_return_plans_and_keeps_api_usable(client: TestClient):
    # 本 fixture 关闭播种，先手工搭出演示拓扑 A-F / D1-D4
    for h in ["A", "B", "C", "D", "E", "F"]:
        add_hall(client, h)
    for code, a, b in [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D"), ("D4", "E", "F")]:
        add_door(client, code, a, b)
    # 开门并生成方案
    for d in ["D1", "D2", "D3", "D4"]:
        open_door(client, d)
    pid, plan = create_plan(client, "A", "D", "E", "F")
    assert plan["min_rounds"] == 3
    assert len(client.get("/api/return-plans").json()) == 1

    r = client.post("/api/admin/reset", json={"confirm": True})
    assert r.status_code == 200, r.text
    # 重置后恢复内置演示拓扑（A-F、D1-D4），方案表被清空
    assert client.get("/api/return-plans").json() == []
    assert [h["code"] for h in client.get("/api/halls").json()] == ["A", "B", "C", "D", "E", "F"]
    # 重置后拓扑恢复、门全关；回库排程因门关闭返回 409 且原因明确
    r2 = client.post("/api/return-plans", json={
        "cart1": {"start_hall_code": "A", "depot_hall_code": "D"},
        "cart2": {"start_hall_code": "E", "depot_hall_code": "F"},
    })
    assert r2.status_code == 409
    assert "D1" in r2.json()["detail"]


def test_reset_succeeds_with_fk_cycles_from_applied_backfill(client: TestClient):
    """回归：库内存在 door_events<->backfills 交叉引用环（已生效补登）与
    回库方案时，POST /api/admin/reset 必须成功重建（旧实现下 DROP 脚本
    在 foreign_keys=ON 时抛 FOREIGN KEY constraint failed，重置 500 且
    return_plans 表丢失，后续回库接口全部 500）。"""
    from datetime import datetime, timedelta, timezone

    def ago(minutes: float) -> str:
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()

    for h in ["A", "B", "C", "D", "E", "F"]:
        add_hall(client, h)
    for code, a, b in [("D1", "A", "B"), ("D2", "B", "C"), ("D3", "C", "D"), ("D4", "E", "F")]:
        add_door(client, code, a, b)

    # 制造 door_events.backfill_id <-> backfills.applied_event_id 环
    r = client.post("/api/door-events",
                    json={"door_code": "D1", "action": "open", "occurred_at": ago(120)})
    assert r.status_code == 201, r.text
    r = client.post("/api/backfills",
                    json={"door_code": "D1", "action": "close", "occurred_at": ago(110)})
    bf_id = r.json()["backfill"]["id"]
    r = client.post(f"/api/backfills/{bf_id}/apply")
    assert r.status_code == 200, r.text
    assert r.json()["backfill"]["status"] == "applied"

    # 再制造一张回库方案（D1 经实时 open 回到开启态）
    for d in ["D1", "D2", "D3", "D4"]:
        open_door(client, d)
    pid, plan = create_plan(client, "A", "D", "E", "F")
    assert plan["min_rounds"] == 3

    # 重置必须 200（修复前此处 500）
    r = client.post("/api/admin/reset", json={"confirm": True})
    assert r.status_code == 200, r.text
    assert client.get("/api/return-plans").json() == []
    assert client.get("/api/backfills").json() == []
    assert client.get("/api/door-events").json() == []
    assert [h["code"] for h in client.get("/api/halls").json()] == ["A", "B", "C", "D", "E", "F"]

    # 重置后服务立即可用：种子拓扑门全关 -> 开门 -> 排程成功
    for d in ["D1", "D2", "D3", "D4"]:
        assert client.post("/api/door-events", json={"door_code": d, "action": "open"}).status_code == 201
    r = client.post("/api/return-plans", json={
        "cart1": {"start_hall_code": "A", "depot_hall_code": "D"},
        "cart2": {"start_hall_code": "E", "depot_hall_code": "F"},
    })
    assert r.status_code == 201, r.text
    assert r.json()["min_rounds"] == 3


def test_return_paths_registered_in_openapi(client: TestClient):
    schema = client.get("/openapi.json").json()
    for path in ["/api/return-plans", "/api/return-plans/{plan_id}",
                 "/api/return-plans/{plan_id}/confirm"]:
        assert path in schema["paths"], path
    assert "post" in schema["paths"]["/api/return-plans"]
    assert "post" in schema["paths"]["/api/return-plans/{plan_id}/confirm"]
    assert client.get("/docs").status_code == 200
    # 根看板包含回库方案面板
    assert "回库方案" in client.get("/").text
