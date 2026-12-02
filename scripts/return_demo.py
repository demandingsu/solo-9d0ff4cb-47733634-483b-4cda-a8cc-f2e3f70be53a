#!/usr/bin/env python3
"""回库 API 端到端实测脚本（仅 Python 标准库）：对运行中的服务
（Docker Compose 或本地 uvicorn）演示题目点名的两条主线：

A. 双车避让：星形避让拓扑上，两车各穿两条门、共用岔厅 Q；
   最少轮方案为 3 轮，第 1 轮一车先进 Q、另一车原地等候避让，
   逐轮校验“同轮不同门 / 轮末不同厅 / 到库即停”，并用脚本内
   独立联合状态 BFS 交叉核对“轮数最少”；随后凭方案号确认下发。

B. 下发前关门引发重排：矩形双通路拓扑上先排出 2 轮方案（首选北道）；
   确认前門岗关闭方案第 1 轮途经门 -> 旧方案作废、自动重排为新方案号
   （改走南道，仍 2 轮）；再关闭一扇**与方案无关**的门，确认新方案
   仍成功下发（其余门开关不影响下发）；旧方案号重复确认被拒。

C. 排不出时说明原因：门未开 -> 409 且 detail/diagnostics 点名关闭的门。

用法：
    python3 scripts/return_demo.py --base-url http://localhost:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone


class Runner:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    # ------------------------------------------------------------ HTTP
    def call(self, method: str, path: str, body: dict | None = None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {url}：{exc.reason}。请先启动服务（docker compose up --build 或 uvicorn）。")

    # ------------------------------------------------------------ 断言 / 输出
    def check(self, title: str, cond: bool, detail: str = ""):
        if cond:
            self.passed += 1
            print(f"  ✅ PASS | {title}")
        else:
            self.failed += 1
            self.failures.append(title)
            print(f"  ❌ FAIL | {title} {('— ' + detail) if detail else ''}")

    def step(self, n: int, title: str):
        print(f"\n── 步骤 {n:02d} · {title}")

    def line(self, s: str):
        print(f"    {s}")

    def post_hall(self, code: str, name: str):
        st, body = self.call("POST", "/api/halls", {"code": code, "name": name})
        self.check(f"登记展厅 {code}", st == 201, f"{st} {body}")

    def post_door(self, code: str, a: str, b: str, name: str | None = None):
        st, body = self.call("POST", "/api/doors",
                             {"code": code, "hall_a_code": a, "hall_b_code": b,
                              "name": name or f"门 {code}（{a}-{b}）"})
        self.check(f"登记门 {code}（{a}-{b}）", st == 201, f"{st} {body}")

    def door_event(self, door: str, action: str, actor: str = "门岗-演示"):
        st, body = self.call("POST", "/api/door-events",
                             {"door_code": door, "action": action, "actor": actor})
        self.check(f"门岗上报 {action} {door}", st == 201, f"{st} {body}")
        return st, body

    def create_plan(self, c1s, c1d, c2s, c2d, label1="器材车1", label2="器材车2"):
        st, body = self.call("POST", "/api/return-plans", {
            "cart1": {"cart_label": label1, "start_hall_code": c1s, "depot_hall_code": c1d},
            "cart2": {"cart_label": label2, "start_hall_code": c2s, "depot_hall_code": c2d},
        })
        return st, body

    def confirm(self, pid: int, by: str = "领班-演示"):
        return self.call("POST", f"/api/return-plans/{pid}/confirm", {"confirmed_by": by})

    def print_plan(self, plan: dict, title: str):
        print(f"\n    ▶ {title}：方案号 {plan.get('plan_no')}（id={plan.get('id')}），"
              f"最少 {plan.get('min_rounds')} 轮，状态 {plan.get('status')}")
        for text in plan.get("schedule_text", []):
            self.line(text)
        used = ", ".join(d["door_code"] for d in plan.get("used_doors", [])) or "（无途经门）"
        self.line(f"途经门（有序去重）：{used}")

    # ------------------------------------------------------------ 独立校验
    @staticmethod
    def independent_optimum(halls, doors, open_codes, s1, d1, s2, d2):
        """独立的联合状态 BFS，返回最少轮数（与服务端算法互不共享代码）。"""
        adj = {h: [] for h in halls}
        for code, a, b in doors:
            if code in open_codes:
                adj[a].append((b, code))
                adj[b].append((a, code))

        def actions(pos, depot):
            if pos == depot:
                return [(pos, None)]
            return [(pos, None)] + [(to, code) for to, code in sorted(adj[pos], key=lambda x: x[1])]

        start, goal = (s1, s2), (d1, d2)
        q = deque([(start, 0)])
        seen = {start}
        while q:
            (p1, p2), depth = q.popleft()
            if (p1, p2) == goal:
                return depth
            for a1 in actions(p1, d1):
                for a2 in actions(p2, d2):
                    q1, dr1 = a1
                    q2, dr2 = a2
                    if q1 == q2:
                        continue
                    if dr1 and dr2 and dr1 == dr2:
                        continue
                    nxt = (q1, q2)
                    if nxt not in seen:
                        seen.add(nxt)
                        q.append((nxt, depth + 1))
        return None

    def validate_schedule(self, plan: dict, open_codes: set[str],
                          s1: str, d1: str, s2: str, d2: str,
                          halls: list[str], doors: list[tuple[str, str, str]]):
        """按题目约束逐条校验方案，并与独立 BFS 最优轮数比对。"""
        pid = plan.get("id")
        rounds = plan.get("rounds", [])
        self.check(f"方案 #{pid} 轮数字段与逐轮列表一致",
                   len(rounds) == plan.get("min_rounds"),
                   f"min={plan.get('min_rounds')} rounds={len(rounds)}")
        pos = {1: s1, 2: s2}
        depots = {1: d1, 2: d2}
        for r in rounds:
            ends = [e["hall_code"] for e in r["end_halls"]]
            self.check(f"方案 #{pid} 第{r['round']}轮末两车不同厅",
                       ends[0] != ends[1], str(ends))
            moves = [v for v in r["carts"] if v["action"] == "move"]
            if len(moves) == 2:
                self.check(f"方案 #{pid} 第{r['round']}轮两车未走同一扇门",
                           moves[0]["door_code"] != moves[1]["door_code"],
                           f"{moves[0]['door_code']} vs {moves[1]['door_code']}")
            for v in r["carts"]:
                idx = v["cart_index"]
                if v["action"] == "move":
                    self.check(f"方案 #{pid} 第{r['round']}轮 车{idx} 只穿一扇开着的门 {v['door_code']}",
                               v["door_code"] in open_codes and v["door_id"] is not None,
                               str(v))
                    pos[idx] = v["to_hall_code"]
                else:
                    pos[idx] = v["to_hall_code"]
            # 到库即停
            for idx in (1, 2):
                if pos[idx] == depots[idx]:
                    later = [rr for rr in rounds if rr["round"] > r["round"]]
                    for lr in later:
                        lv = next(x for x in lr["carts"] if x["cart_index"] == idx)
                        self.check(f"方案 #{pid} 车{idx} 到库 {depots[idx]} 后第{lr['round']}轮只等候",
                                   lv["action"] == "wait" and lv["to_hall_code"] == depots[idx],
                                   str(lv))
        self.check(f"方案 #{pid} 最终两车分别到达各自库房", pos == depots, str(pos))
        opt = self.independent_optimum(halls, doors, open_codes, s1, d1, s2, d2)
        self.check(f"方案 #{pid} 轮数最少（服务端 {plan.get('min_rounds')} == 独立BFS {opt}）",
                   plan.get("min_rounds") == opt, f"plan={plan.get('min_rounds')} opt={opt}")

    # ------------------------------------------------------------ 主流程
    def run(self) -> int:
        print("=" * 80)
        print("回库 API · 双器材车避让 / 下发前关门重排 · 端到端实测")
        print(f"目标服务: {self.base}")
        print(f"时间基准: {datetime.now(timezone.utc).isoformat()}")
        print("=" * 80)

        st, health = self.call("GET", "/api/health")
        self.check("健康检查 /api/health 返回 200",
                   st == 200 and health.get("status") == "ok", f"{st} {health}")
        st, schema = self.call("GET", "/openapi.json")
        for path in ["/api/return-plans", "/api/return-plans/{plan_id}/confirm"]:
            self.check(f"OpenAPI 已注册 {path}", st == 200 and path in schema.get("paths", {}))

        run = time.strftime("%m%d%H%M%S")
        print(f"\n本批编码后缀 run={run}（重复执行也不会与历史数据冲突）")

        # ====================================================== 场景 A：双车避让
        print("\n" + "■" * 38 + " 场景 A：双车避让（星形岔厅，3 轮含让行） " + "■" * 38)
        P, Q, R, S, T = (f"RT{run}{x}" for x in ["P", "Q", "R", "S", "T"])
        dPQ, dQR, dSQ, dQT = (f"RD{run}{x}" for x in ["PQ", "QR", "SQ", "QT"])
        halls_a = [P, Q, R, S, T]
        doors_a = [(dPQ, P, Q), (dQR, Q, R), (dSQ, S, Q), (dQT, Q, T)]

        self.step(1, f"登记避让拓扑：岔厅 {Q}，车1 {P}→{R}，车2 {S}→{T}")
        for code in halls_a:
            self.post_hall(code, f"回库避让厅-{code}")
        for code, a, b in doors_a:
            self.post_door(code, a, b)

        self.step(2, "门岗把 4 扇门全部报开（当前门况=全通）")
        for d in [dPQ, dQR, dSQ, dQT]:
            self.door_event(d, "open")

        self.step(3, "POST /api/return-plans 排双车最少轮方案")
        st, plan = self.create_plan(P, R, S, T)
        self.check("排程返回 201", st == 201, f"{st} {plan}")
        if st != 201:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return self._summary()
        self.print_plan(plan, "场景 A 方案")
        pid_a = plan["id"]
        self.check("方案号格式 RP-#### 且状态 pending_confirm",
                   plan["plan_no"] == f"RP-{pid_a:04d}" and plan["status"] == "pending_confirm",
                   str(plan.get("plan_no")))
        self.check("最少轮数为 3（长度各 2 的两车共用岔厅 Q，必须有一轮让行）",
                   plan["min_rounds"] == 3, str(plan.get("min_rounds")))
        r1 = plan["rounds"][0]["carts"]
        self.check("第 1 轮规范排法：车1 穿 " + dPQ + " 进 Q，车2 在 S 原地等候避让",
                   r1[0]["action"] == "move" and r1[0]["door_code"] == dPQ
                   and r1[0]["to_hall_code"] == Q
                   and r1[1]["action"] == "wait" and r1[1]["to_hall_code"] == S,
                   json.dumps(r1, ensure_ascii=False))
        self.validate_schedule(plan, {dPQ, dQR, dSQ, dQT}, P, R, S, T, halls_a, doors_a)

        self.step(4, f"领班凭方案号 {plan['plan_no']} 确认下发（门况未变）")
        st, ack = self.confirm(pid_a)
        self.check("确认返回 200 且 dispatched=true",
                   st == 200 and ack.get("dispatched") is True and ack.get("result") == "dispatched",
                   f"{st} {ack}")
        self.check("下发核对记录：途经门全部开启、无关闭项",
                   ack.get("plan", {}).get("confirm_check", {}).get("result") == "ok"
                   and ack["plan"]["confirm_check"]["closed_used_doors"] == [])
        st, got = self.call("GET", f"/api/return-plans/{pid_a}")
        self.check("方案详情状态已为 dispatched 且记录确认人",
                   st == 200 and got["status"] == "dispatched" and got["confirmed_by"] == "领班-演示",
                   str(got.get("status")))
        st, again = self.confirm(pid_a)
        self.check("已下发方案重复确认 -> 409", st == 409 and "已确认下发" in again.get("detail", ""),
                   f"{st} {again}")

        # ====================================================== 场景 B：关门重排
        print("\n" + "■" * 34 + " 场景 B：下发前途经门关闭 → 旧案作废 → 重排 → 再确认 " + "■" * 34)
        P2, Q2, R2, S2, U2, V2, W1, W2 = (f"RR{run}{x}" for x in ["P", "Q", "R", "S", "U", "V", "W1", "W2"])
        n1, n2, s1d, s2d, uv, wd = (f"RD{run}{x}" for x in ["N1", "N2", "S1", "S2", "UV", "W"])
        halls_b = [P2, Q2, R2, S2, U2, V2, W1, W2]
        doors_b = [(n1, P2, Q2), (n2, Q2, R2), (s1d, P2, S2), (s2d, S2, R2),
                   (uv, U2, V2), (wd, W1, W2)]
        open_b = {n1, n2, s1d, s2d, uv, wd}

        self.step(5, "登记双通路矩形："
                     f"车1 {P2}→{R2}（北道 {n1}+{n2} / 南道 {s1d}+{s2d}）；车2 {U2}→{V2}（{uv}）；"
                     f"另设无关门 {wd}（{W1}-{W2}）")
        for code in halls_b:
            self.post_hall(code, f"重排厅-{code}")
        for code, a, b in doors_b:
            self.post_door(code, a, b)

        self.step(6, "门岗报开全部 6 扇门")
        for d in open_b:
            self.door_event(d, "open")

        self.step(7, "排出旧方案（当前门况下首选更短/字典序靠前的北道，2 轮）")
        st, old = self.create_plan(P2, R2, U2, V2)
        self.check("旧方案排程 201", st == 201, f"{st} {old}")
        if st != 201:
            print(json.dumps(old, ensure_ascii=False, indent=2))
            return self._summary()
        self.print_plan(old, "场景 B 旧方案")
        old_id = old["id"]
        closed_code = old["rounds"][0]["carts"][0]["door_code"]
        self.check("旧方案第 1 轮车1 走的途经门已确定为 " + closed_code,
                   closed_code in [d["door_code"] for d in old["used_doors"]],
                   str([d["door_code"] for d in old["used_doors"]]))
        self.check("旧方案为 2 轮且合法（全开门）", old["min_rounds"] == 2)
        self.validate_schedule(old, open_b, P2, R2, U2, V2, halls_b, doors_b)

        self.step(8, f"★下发前：门岗上报途经门 {closed_code} 关闭（已入账门况变化）")
        self.door_event(closed_code, "close")

        self.step(9, f"领班凭旧方案号 {old['plan_no']} 确认下发 → 核对发现途经门已关")
        st, repl = self.confirm(old_id, by="领班-周")
        self.check("确认接口返回 200 且结果为 replan_required（不是直接下发）",
                    st == 200 and repl.get("result") == "replan_required"
                    and repl.get("dispatched") is False, f"{st} {repl}")
        old_view = repl.get("old_plan", {})
        new = repl.get("new_plan", {})
        self.check("旧方案状态置为 voided 且作废原因点名关闭门",
                    old_view.get("status") == "voided" and closed_code in (old_view.get("void_reason") or ""),
                    str(old_view.get("void_reason")))
        self.check("核对记录标记 stale 并列出关闭的途经门",
                    old_view.get("confirm_check", {}).get("result") == "stale"
                    and [x["door_code"] for x in old_view["confirm_check"]["closed_used_doors"]] == [closed_code],
                    str(old_view.get("confirm_check")))
        self.check("自动重排生成**新方案号**且为 pending_confirm、回指旧方案",
                    new.get("id") and new["id"] != old_id
                    and new.get("plan_no") == f"RP-{new['id']:04d}"
                    and new.get("status") == "pending_confirm"
                    and new.get("replanned_from_id") == old_id,
                    str({k: new.get(k) for k in ("id", "plan_no", "status", "replanned_from_id")}))
        self.print_plan(new, "场景 B 新方案（按最新门况重排）")
        new_used = {d["door_code"] for d in new.get("used_doors", [])}
        self.check(f"新方案不再走已关闭的 {closed_code}", closed_code not in new_used, str(new_used))
        self.check("新方案改走南道绕行（使用 " + s1d + " / " + s2d + "）",
                   {s1d, s2d} <= new_used, str(new_used))
        open_after_close = set(open_b) - {closed_code}
        self.validate_schedule(new, open_after_close, P2, R2, U2, V2, halls_b, doors_b)

        self.step(10, f"旧方案号 {old['plan_no']} 再次确认 → 409 并提示新方案号 {new.get('plan_no')}")
        st, old_again = self.confirm(old_id)
        self.check("作废旧方案重复确认返回 409", st == 409 and "已作废" in old_again.get("detail", ""),
                   f"{st} {old_again}")
        self.check("409 信息给出新方案号", new.get("plan_no") in old_again.get("detail", ""),
                   old_again.get("detail"))

        self.step(11, f"门岗关闭**与新方案无关**的门 {wd}（其余门开关不影响下发）")
        self.door_event(wd, "close")

        self.step(12, f"领班凭新方案号 {new['plan_no']} 再次确认 → 核对通过并下发")
        st, ack2 = self.confirm(new["id"], by="领班-周")
        self.check("新方案确认返回 200 且 dispatched=true",
                   st == 200 and ack2.get("dispatched") is True, f"{st} {ack2}")
        self.check("新方案核对只看途经门：关闭的无关门 " + wd + " 不构成阻断",
                   ack2.get("plan", {}).get("confirm_check", {}).get("result") == "ok"
                   and ack2["plan"]["confirm_check"]["closed_used_doors"] == []
                   and ack2["plan"]["confirm_check"].get("other_doors_ignored") is True,
                   str(ack2.get("plan", {}).get("confirm_check")))
        st, new_got = self.call("GET", f"/api/return-plans/{new['id']}")
        self.check("新方案状态 dispatched、确认人留痕",
                   st == 200 and new_got["status"] == "dispatched" and new_got["confirmed_by"] == "领班-周")
        st, old_got = self.call("GET", f"/api/return-plans/{old_id}")
        self.check("旧方案详情记录 superseded_by_id 指向新方案",
                   st == 200 and old_got.get("superseded_by_id") == new["id"],
                   str(old_got.get("superseded_by_id")))

        # ====================================================== 场景 C：排不出原因
        print("\n" + "■" * 40 + " 场景 C：排不出时说明原因（门全关 / 联合死锁） " + "■" * 40)
        I, J = f"RN{run}I", f"RN{run}J"
        ij = f"RD{run}IJ"
        self.step(13, f"登记两厅 {I}/{J} 与门 {ij}，但**不打开**（初始门全关）")
        self.post_hall(I, f"无解厅-I-{run}")
        self.post_hall(J, f"无解厅-J-{run}")
        self.post_door(ij, I, J)
        st, body = self.create_plan(I, J, J, J)  # 车2 已在库房 J（0 轮）
        self.check("门关闭时排程返回 409", st == 409, f"{st} {body}")
        detail = body.get("detail", "")
        self.check("原因信息点名关闭的途经门 " + ij, ij in detail and "关闭" in detail, detail)
        diag = body.get("details", {})
        self.check("details 给出每车独立通路诊断与 constraints",
                   diag.get("feasible") is False and diag.get("cart_independent_paths")
                   and diag.get("constraints"), json.dumps(diag, ensure_ascii=False)[:300])
        st, plans = self.call("GET", "/api/return-plans")
        self.check("不可行请求不落库为方案",
                   all(p["id"] != body.get("id") for p in plans) and len(plans) >= 2,
                   f"plans={[p['id'] for p in plans]}")

        self.step(14, "补充：相向顶牛的无岔链（A→D 与 D→A）在全部开门时仍无解 → 联合避让原因")
        H1, H2, H3, H4 = (f"RH{run}{x}" for x in ["1", "2", "3", "4"])
        hh = [(f"RD{run}H12", H1, H2), (f"RD{run}H23", H2, H3), (f"RD{run}H34", H3, H4)]
        for h in [H1, H2, H3, H4]:
            self.post_hall(h, f"顶牛厅-{h}")
        for code, a, b in hh:
            self.post_door(code, a, b)
            self.door_event(code, "open")
        st, body = self.create_plan(H1, H4, H4, H1)
        self.check("相向而行无会车空间 -> 409", st == 409, f"{st} {body}")
        self.check("原因说明联合避让死锁（同轮不同门/轮末不同厅/到库即停）",
                   ("避让" in body.get("detail", "") or "会车" in body.get("detail", "")),
                   body.get("detail", ""))

        return self._summary()

    def _summary(self) -> int:
        print("\n" + "=" * 80)
        print(f"回库实测汇总：通过 {self.passed} 项，失败 {self.failed} 项")
        if self.failures:
            print("失败项：")
            for f in self.failures:
                print(f"  - {f}")
        st, plans = self.call("GET", "/api/return-plans")
        if st == 200:
            print(f"当前库内回库方案 {len(plans)} 张："
                  + ", ".join(f"{p['plan_no']}={p['status']}({p['min_rounds']}轮)" for p in plans[-6:]))
        print("=" * 80)
        return 1 if self.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="回库 API 端到端实测（双车避让 + 关门重排）")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000",
                        help="服务地址，默认 http://127.0.0.1:8000")
    args = parser.parse_args()
    return Runner(args.base_url).run()


if __name__ == "__main__":
    sys.exit(main())
