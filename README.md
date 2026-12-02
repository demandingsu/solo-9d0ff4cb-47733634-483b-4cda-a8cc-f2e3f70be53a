# 闭馆巡查服务：查空生效 · 开门触发复查 · 漏报补登重判 · 双器材车回库排程

用 **FastAPI + SQLite + Docker Compose** 实现的闭馆巡查后端。巡查员上报“查空”，
领班通过接口拿到**当前还得再巡的展厅**；系统按事件的**实际时刻**回放全部记录
（同一时刻按**登记顺序**），并完整实现“门全关查空才生效”“开门触发整个连通
区域重巡且关门不撤销”“漏报开关门可补登、补登成功后全量重判、失败维持原判定”。

闭馆后还新增**两辆器材车回库 API**：输入每辆车的起点厅与回库厅，按**当前已入账
门况**用联合状态 BFS 排出**轮数最少**的逐轮方案（每轮每车等候或穿过一扇开着的
门；同轮两车不走同一扇门、轮末不停同一厅、到库即停）；领班凭**方案号**确认下发，
下发时按已入账门况核对，**途经门若已关则旧方案作废并按最新门况自动重排为新方案号，
新方案须再确认**；其余门的开关不影响下发；排不出则返回 409 并说明原因。

启动后打开 **<http://localhost:8000/docs>** 即可在 Swagger UI 中逐接口演示
（回库接口在分组「6. 回库调度」）；根路径 <http://localhost:8000/> 有简易状态
看板（含回库方案列表）。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build

# 看到 uvicorn 启动后：
#   演示文档 : http://localhost:8000/docs
#   状态看板 : http://localhost:8000/
#   领班接口 : http://localhost:8000/api/foreman/halls
#   健康检查 : http://localhost:8000/api/health
```

- 数据库在容器内 `/data/museum.db`，由命名卷 `museum-patrol-data` 持久化；
  首次启动自动建表并写入演示拓扑（6 厅 4 门，初始无任何记录：各厅待查、门全关）。
- 端口 `8000`；停止：`docker compose down`；清空数据重来：`docker compose down -v`
  （或调用 `POST /api/admin/reset`，body `{"confirm": true}`）。

## 2. 本地直接运行（没有 Docker 时）

需要 Python 3.11+：

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 可选：跑自动化测试（需要 pytest、httpx）
pip install pytest httpx

uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MUSEUM_DB` | `museum_patrol.db`（当前目录） | SQLite 文件路径；Compose 中为 `/data/museum.db` |
| `MUSEUM_SEED` | `1` | 模块级启动时是否播种演示拓扑（`0` 关闭） |

## 3. 从 /docs 演示的推荐路线

Swagger 中按分组操作即可；也可以直接跑无人值守的端到端脚本（纯标准库）：

```bash
# 服务在 8000 上运行时（容器或本地均可，脚本在宿主机执行）
python3 scripts/e2e_demo.py --base-url http://localhost:8000
```

脚本会创建带时间戳的独立展厅/门，自动验证两条主线并打印 48 项断言，
完整输出见 [`docs/e2e-transcript.txt`](docs/e2e-transcript.txt)。

手工 curl 最小演示（演示库已预置 A–F 六厅、D1–D4 四门；下面用一组自洽的
历史时刻，可反复执行，第 0 步会先重置）：

```bash
BASE=http://localhost:8000

# 0) 重置为干净演示拓扑（6 厅 A-F、4 门 D1-D4，无任何记录：各厅待查、门全关）
curl -s -X POST $BASE/api/admin/reset -H 'Content-Type: application/json' \
  -d '{"confirm": true}'

# 1) 初始：领班拿到 6 个待巡厅 [A,B,C,D,E,F]
curl -s $BASE/api/foreman/needs

# 2) 09:00 A 厅查空（D1 全关）-> 生效，A 销项，待巡变为 [B,C,D,E,F]
curl -s -X POST $BASE/api/checks -H 'Content-Type: application/json' \
  -d '{"hall_code":"A","occurred_at":"2026-12-01T09:00:00+00:00","inspector":"甲"}'

# 3) 09:10 打开 D1（A-B）。D1-D2-D3 把 A/B/C/D 连成同一拓扑连通区域，
#    其中 B/C/D 仍待查 -> 整个 {A,B,C,D} 重巡，A 由 clear 变回 awaiting_recheck
curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"open","occurred_at":"2026-12-01T09:10:00+00:00","actor":"门岗丙"}'
curl -s $BASE/api/foreman/needs

# 4) 09:30 巡查员对 A 报查空：09:20 的关门漏报尚未补登，已生效门记录里 D1 仍开，
#    本条查空被收单但判定不生效（记录保留，补登后会自动重判）
curl -s -X POST $BASE/api/checks -H 'Content-Type: application/json' \
  -d '{"hall_code":"A","occurred_at":"2026-12-01T09:30:00+00:00","inspector":"甲"}'

# 5) 补登 09:20 漏报的 D1 关门（pending；此刻领班查询仍只按已生效门记录判定）
curl -s -X POST $BASE/api/backfills -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T09:20:00+00:00","note":"对讲机故障漏报"}'
#    用上一步返回的 backfill.id 生效（重置后首个补登单 id 为 1）：
curl -s -X POST $BASE/api/backfills/1/apply

# 6) 重判结果：补齐的 09:20 关门早于 09:30 查空 -> A 的那条查空变为生效、A 销项；
#    链上剩 B,C,D 待巡；另一连通块 E,F 从未查空，仍在待巡列表
curl -s $BASE/api/foreman/needs
curl -s $BASE/api/checks | python3 -m json.tool | grep -E '"(id|hall_code|effective)"' | head -30

# 7) 补登失败示例：在开门时刻之前（08:00）补一条关门，时间线矛盾 -> HTTP 409，
#    补登单 rejected，门记录与领班判定保持不变
curl -s -i -X POST $BASE/api/door-events/backfill -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T08:00:00+00:00"}'
```

> 时间戳也可以不传（默认服务器当前时刻）；补登必须显式给出漏报事件的**实际时刻**。
> 同一时刻的事件用相同 ISO 时间即可，系统按全局登记序号 `reg_seq` 定先后。

## 4. 双器材车回库 API（最少轮避让 · 方案号确认 · 关门重排）

闭馆后领班要把两辆器材车送回各自库房。新增 4 个接口（Swagger 分组
「6. 回库调度」，均带中文说明与示例）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/return-plans` | 输入 `cart1/cart2`（各含 `start_hall_code`、`depot_hall_code`、可选 `cart_label`），按**当前已入账门况**排最少轮方案；成功 201 返回方案号 `RP-####` 与逐轮明细；排不出 409 并在 `detail/details` 说明原因 |
| GET | `/api/return-plans` | 全部方案列表（方案号、状态、轮数、确认人、作废原因） |
| GET | `/api/return-plans/{plan_id}` | 方案详情：逐轮两车停在哪个厅、走哪扇门、可读文本、下发核对记录 |
| POST | `/api/return-plans/{plan_id}/confirm` | 领班凭方案号确认下发（body 可选 `{"confirmed_by":"领班-王"}`）；按下发时刻已入账门况核对 |

### 4.1 排程口径（与题目逐条对应）

- **门况来源**：只按已生效门记录 `door_events` 全量回放得到的当前开/关状态
  （与 `/api/foreman/halls` 的 `door_states_now` 同一结果）；pending 补登单
  尚未写入门记录，不计入。
- **每轮动作**：每车可原地等候，或穿过**一扇当前开着的门**到另一端厅。
- **到库即停**：某车在某轮末到达自己的回库厅后，后续轮次只允许原地停驶
  （输出中标记 `stopped_at_depot=true`）。
- **避让约束**：同轮两车不能穿过同一扇门；每轮末两车不能停在同一个厅。
  （同对厅之间登记的多扇门编码不同，可被两车同轮分别使用。）
- **最少轮**：在联合状态 `(车1所在厅, 车2所在厅)` 上做 BFS，每条边恰好一轮，
  首次到达 `(库房1, 库房2)` 的深度即最少轮数；动作按“穿门（门编码升序）→等候”
  固定枚举，同输入得到唯一规范方案。实现见 [`app/routing.py`](app/routing.py)
  （纯函数，可脱离 HTTP 测试），落库与确认状态机见 [`app/return_service.py`](app/return_service.py)。
- **逐轮输出**：每轮含 `round`、两车各自的 `action/move|wait`、
  `from_hall_code/to_hall_code/door_code/note`、`end_halls` 与一句中文 `text`；
  顶层还有 `used_doors`（有序去重途经门）、`carts`（每车路线与移动/等候轮数）、
  `stats`、`schedule_text`。
- **确认下发与关门重排**：
  - 核对通过（方案途经门此刻全部开着）→ `status=dispatched`，返回
    `{"dispatched": true, "result": "dispatched", "plan": ...}`；
  - 任一途经门已关 → 旧方案置 `voided`（记录作废原因与核对快照），**按最新门况
    自动重排**并生成**新方案号**（`pending_confirm`，`replanned_from_id` 回指旧案，
    旧案 `superseded_by_id` 指向新案），返回
    `{"dispatched": false, "result": "replan_required", "old_plan": ..., "new_plan": ...}`；
    **新方案必须再调一次 confirm 才下发**；
  - 旧案作废后连新方案也排不出 → 409（旧案已 `voided`，`details.replan` 带诊断）；
  - 重复确认已下发/已作废方案 → 409（作废响应会提示新方案号）；
  - **方案未途经的“其余门”开关不参与核对**，不影响下发。
- **排不出的原因**：409 `details` 含每车在“当前开门图”上的独立通路
  （`open_reachable`、`open_path_halls/doors`）、门表拓扑通路及其中当前关闭的门、
  当前开/关门清单、联合 BFS 探索状态数与约束说明。典型情形：起点到库房没有
  全开门通路（点名关闭的门）、两车在无岔路通道上相向顶牛无法会车、两车回库厅相同。

### 4.2 在 /docs 手工演示（重置后可反复执行的固定序列）

下面序列先用 `POST /api/admin/reset` 恢复 6 厅 4 门种子拓扑（A–F、D1–D4，门全关），
再演示**双车错峰避让**与**下发前关门引发重排**；已在运行中的服务上逐条核对
（20 项断言全过，记录见 [`docs/reset-curl-verify.txt`](docs/reset-curl-verify.txt)）：

```bash
BASE=http://localhost:8000

# 0) 重置为干净演示拓扑（方案号也从 RP-0001 重新开始）
curl -s -X POST $BASE/api/admin/reset -H 'Content-Type: application/json' -d '{"confirm": true}'

# 场景一 · 双车避让（种子链上错峰共用 D2）：
#   车1 A→C（D1,D2），车2 B→D（D2,D3）；两车同用 D2 但错开一轮 -> 2 轮方案
for d in D1 D2 D3; do
  curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
    -d "{\"door_code\":\"$d\",\"action\":\"open\"}" >/dev/null
done
curl -s -X POST $BASE/api/return-plans -H 'Content-Type: application/json' -d '{
  "cart1":{"cart_label":"器材车1","start_hall_code":"A","depot_hall_code":"C"},
  "cart2":{"cart_label":"器材车2","start_hall_code":"B","depot_hall_code":"D"}}' \
  | python3 -m json.tool
#   第1轮：车1 A→B 走 D1，车2 B→C 走 D2（轮末 B/C 不同厅）
#   第2轮：车1 B→C 走 D2，车2 C→D 走 D3（D2/D3 不同门；车1 到 C 库、车2 到 D 库）
curl -s -X POST $BASE/api/return-plans/1/confirm -H 'Content-Type: application/json' \
  -d '{"confirmed_by":"领班-王"}' | python3 -m json.tool   # -> dispatched

# 场景二 · 下发前关门引发重排（新增 A-D 绕行门 D5，制造双通路）
curl -s -X POST $BASE/api/doors -H 'Content-Type: application/json' \
  -d '{"code":"D5","name":"5号绕行门（A-D）","hall_a_code":"A","hall_b_code":"D"}' >/dev/null
curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
  -d '{"door_code":"D5","action":"open"}' >/dev/null
curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
  -d '{"door_code":"D4","action":"open"}' >/dev/null

#   车1 A→D：D5 直达，旧方案 RP-0002 仅 1 轮（车2 E→F 走 D4）
curl -s -X POST $BASE/api/return-plans -H 'Content-Type: application/json' -d '{
  "cart1":{"start_hall_code":"A","depot_hall_code":"D"},
  "cart2":{"start_hall_code":"E","depot_hall_code":"F"}}' \
  | python3 -m json.tool

#   领班按下确认“之前”，门岗上报旧方案途经门 D5 关闭（已入账）
curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
  -d '{"door_code":"D5","action":"close"}' >/dev/null

#   凭旧方案号 2 确认 -> 核对发现 D5 已关：RP-0002 作废，
#   自动按最新门况重排为 RP-0003（改走 D1-D2-D3 链，3 轮），响应里带 new_plan
curl -s -X POST $BASE/api/return-plans/2/confirm -H 'Content-Type: application/json' \
  -d '{"confirmed_by":"领班-王"}' | python3 -m json.tool

#   新方案须再确认一次 -> RP-0003 dispatched
curl -s -X POST $BASE/api/return-plans/3/confirm -H 'Content-Type: application/json' \
  -d '{"confirmed_by":"领班-王"}' | python3 -m json.tool

# 查看全部方案与状态（RP-0001 dispatched / RP-0002 voided / RP-0003 dispatched）
curl -s $BASE/api/return-plans | python3 -m json.tool
```

更丰富的**显式让行**演示（星形岔厅：一车第 1 轮进岔厅、另一车原地等候，
3 轮最优）、无关门开关不阻断下发、门全关/相向顶牛两类“排不出”，由无人值守
脚本自动完成（纯标准库，112 项断言，含脚本内独立 BFS 对最少轮数的交叉核对）：

```bash
python3 scripts/return_demo.py --base-url http://localhost:8000
# 最近一次结果：通过 112 / 失败 0，见 docs/return-demo-transcript.txt
```

> 说明：回库方案是**排程产物 + 下发状态**（方案号、逐轮计划、核对/作废留痕）；
> 本次不模拟车辆按轮次实际行驶，也不提供执行回传。排程时刻的门状态快照随方案
> 落库（`door_states_json`），确认时一律以**当时已入账门况**重新核对。

## 5. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 中文状态看板（HTML） |
| GET | `/docs` | Swagger 演示文档 |
| GET | `/api/health` | 健康检查 |
| POST | `/api/halls` | 登记展厅（初始即待查） |
| GET | `/api/halls` | 展厅列表 |
| POST | `/api/doors` | 登记门，指定 `hall_a_code`/`hall_b_code`（门连着哪两个厅） |
| GET | `/api/doors` | 门列表（含两端编码） |
| POST | `/api/door-events` | 实时上报开关门（立即作为已生效门记录） |
| GET | `/api/door-events` | 开关门记录（按实际时刻+登记序） |
| POST | `/api/checks` | 巡查员报查空（始终收单；返回本次是否生效） |
| GET | `/api/checks` | 查空记录及回放后的生效结论 |
| POST | `/api/backfills` | 提交补登申请（`pending`，不改变当前判定） |
| GET | `/api/backfills` | 补登单列表 |
| POST | `/api/backfills/{id}/apply` | 校验并生效补登；失败驳回（409），原判定不变 |
| POST | `/api/backfills/{id}/cancel` | 取消 pending 补登单 |
| POST | `/api/door-events/backfill` | 一步式补登（申请+生效；失败 409 且不写门记录） |
| GET | `/api/foreman/needs` | **领班极简接口：还得再巡的展厅编码** |
| GET | `/api/foreman/halls` | 领班完整快照（每厅状态/依据、门状态、查空判定、触发链、pending 补登） |
| POST | `/api/return-plans` | **回库排程**：输入两车起点/回库厅，按当前门况返回最少轮避让方案（不可行 409 + 原因） |
| GET | `/api/return-plans` | 回库方案列表（方案号、状态、轮数、确认/作废信息） |
| GET | `/api/return-plans/{plan_id}` | 回库方案详情（逐轮停车厅/所走门、核对记录） |
| POST | `/api/return-plans/{plan_id}/confirm` | **凭方案号确认下发**：核对已入账门况；途经门已关则旧案作废并自动重排为新方案号，须再确认 |
| POST | `/api/admin/reset` | 演示重置（需 `{"confirm": true}`，同时清空回库方案并重建全部表） |

## 6. 判定语义（实现口径）

1. **统一时间线**：开关门记录与查空记录共用全局单调登记序号 `reg_seq`；
   每条记录带实际时刻 `occurred_us`（UTC 微秒）。回放排序键为
   `(occurred_us, reg_seq)` —— 先按实际时刻，同一时刻按登记顺序。
   见 [`app/adjudication.py`](app/adjudication.py) 的 `recompute()`。
2. **初始状态**：所有展厅 `needs_patrol=true`（`pending`），所有门 `closed`。
3. **查空生效条件**：回放至该查空的逻辑位置时，该厅所有关联门均为关闭；
   否则该条查空标记 `effective=false` 并记录原因，且不改变待巡状态。
   查空记录永远保留，补登重判时会重新计算其结论。
4. **开门触发复查**：每条 `open` 记录回放后，取该门在“门—厅拓扑图”中的
   **静态连通分量**（门表的每条边就是“门连着的两个厅”，BFS 求分量）。
   若分量内任一厅此刻仍需巡查，则分量内**所有厅**置为待巡（`awaiting_recheck`），
   并在快照 `triggers` 与各厅 `reasons` 中留下触发依据。
5. **关门不撤销**：`close` 只把该门状态置为关闭，不清除任何复查标记；
   只有之后在“全部门关闭”的时刻收到对该厅的生效查空，才会销项。
6. **补登与重判**：
   - `POST /api/backfills` 只创建 `pending` 补登单，**不写** `door_events`，
     所以领班查询仍严格按已生效门记录判定；补登期间查空照常受理。
   - `apply` 时做确定性时间线校验：把候选事件放回其实际时刻位置，
     用既有记录折叠出此前门状态，要求 `open` 前为 closed、`close` 前为 open，
     并拒绝同一门/动作/时刻的重复记录。校验失败 → 补登单 `rejected`（留原因）、
     返回 409、不新增门记录，查询结论与原门记录完全一致。
   - 校验通过 → 写入 `source='backfill'` 的门记录并把补登单置 `applied`；
     此后任何领班查询都从全部 `door_events` + 全部 `check_records` 全量回放，
     等价于“用补齐的门记录及此前收到的全部查空重判”。

> 口径说明：题目中“相通的厅 / 连通区域”按门表定义的**拓扑连通分量**实现
> （门是否关闭不改变“这扇门连着哪两个厅”的拓扑关系；开门是触发时机，
> 开关状态用于查空生效判定）。若业务上希望只按“当前开着的门”做动态连通，
> 只需调整 `app/adjudication.py` 中开门分支的分量计算（约 10 行），
> 测试 `test_static_component_propagates_transitively` 锁定了当前口径。

## 7. 测试与实测

```bash
# 单元/接口测试（27 个用例，FastAPI TestClient + 临时 SQLite）
#   原有巡查/补登 12 个 + 回库排程/避让/确认/重排/重置 15 个
pip install pytest httpx
python -m pytest tests/ -v
# 最近一次结果：27 passed，见 docs/pytest-transcript.txt

# 对运行中的服务做巡查主线 48 项端到端断言（回归）
python3 scripts/e2e_demo.py --base-url http://localhost:8000
# 最近一次结果：通过 48 / 失败 0，见 docs/e2e-transcript.txt

# 回库主线 112 项端到端断言（双车避让 + 下发前关门重排 + 无关门 + 排不出）
python3 scripts/return_demo.py --base-url http://localhost:8000
# 最近一次结果：通过 112 / 失败 0，见 docs/return-demo-transcript.txt

# 第 4.2 节固定 curl 序列逐条核对（含对含外键环的库执行 reset）
# 记录见 docs/reset-curl-verify.txt：20 / 20 通过
```

交付说明（实现细节、实测过程与未完成项）见 [`DELIVERY.md`](DELIVERY.md)
（含第二阶段“回库 API”的完整交付报告）。

## 8. 目录结构

```
app/
  main.py            FastAPI 应用、路由、中文看板（含回库方案面板）、异常处理
  schemas.py         请求模型（含 /docs 字段说明与回库 CartRouteInput/ReturnPlanCreate）
  db.py              SQLite schema、连接、全局登记序号、演示拓扑播种、重置（含 return_plans 表）
  adjudication.py    事件回放 / 全量重判核心（纯只读计算）
  routing.py         双车回库最少轮联合状态 BFS 排程（纯计算 + 不可行诊断）
  return_service.py  回库用例层：排程落库、方案查询、确认核对、关门作废与自动重排
  service.py         巡查用例层：登记、补登状态机与时间线校验、重置
  timeutil.py        实际时刻解析与排序键
scripts/
  e2e_demo.py        巡查主线标准库端到端实测脚本（48 项断言）
  return_demo.py     回库主线标准库端到端实测脚本（112 项断言，含独立 BFS 交叉核对）
tests/
  conftest.py
  test_adjudication.py   巡查/补登 12 个规则/接口测试
  test_return_plans.py   回库排程/避让/确认/重排/重置 15 个测试
Dockerfile           python:3.12-slim + uvicorn，含 HEALTHCHECK
docker-compose.yml   服务 + 命名卷 + 端口 + 健康检查
requirements.txt     固定版本依赖
docs/                实测记录（pytest / e2e / 回库 demo / curl 核对原始输出）
```
