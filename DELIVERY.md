# 交付报告：闭馆巡查 · 查空与复查判定服务

- 任务：用 FastAPI 写服务，SQLite 记录展厅、门连着哪两个厅、开关门与查空记录；
  实现“实际时刻排序（同刻按登记顺序）、门全关查空才生效、开门触发整区重巡且
  关门不撤销、漏报补登两阶段与失败维持原判定、补登成功全量重判”；
  Docker Compose 启动并从 `/docs` 演示；交付前核对改动并实测指定场景。
- 交付位置：`/workspace`（git 仓库 `main` 分支，初始提交为空归档；本次全部为新增文件，
  未执行 git commit——用户未要求提交）。
- 结论：**12/12 自动化测试通过；对真实 uvicorn 服务的 48/48 项端到端断言通过**；
  Docker Compose 配置与 Dockerfile 已校验，且在 Python 3.12（与镜像基础版本一致）
  下用锁定依赖完成启动验证。本沙箱无 Docker 守护进程且禁止 user namespace，
  容器内 `docker compose up` 未能在本机实际执行（见第 5 节“未完成项”）。

---

## 1. 实现概览

### 1.1 数据模型（SQLite，`app/db.py`）

| 表 | 作用 | 关键字段 |
| --- | --- | --- |
| `halls` | 展厅 | `code` 唯一业务编码、`name`、`id` 即登记先后 |
| `doors` | 门，记录连着哪两个厅 | `code`、`hall_a_id`→`halls.id`、`hall_b_id`→`halls.id`，CHECK 两端不同 |
| `door_events` | **已生效**的开关门记录 | `door_id`、`action('open'/'close')`、`occurred_at`、`occurred_us`（实际时刻 UTC 微秒排序键）、`reg_seq`（全局登记序，与查空共用）、`source('live'/'backfill')`、`backfill_id`、`actor`、`note` |
| `check_records` | 查空记录 | `hall_id`、`occurred_at`、`occurred_us`、`reg_seq`、`inspector`、`note` |
| `backfills` | 补登单状态机 | `status('pending'/'applied'/'rejected'/'cancelled')`、补登的门/动作/实际时刻、`reason`、`applied_event_id` |
| `app_meta` | 全局 `reg_seq` 计数器 | 开关门与查空共用单调登记序号 |

设计要点：

- **实际时刻与登记顺序分离**：`occurred_us` 表示事件真实发生时间（补登的历史事件
  即使刚录入也回到过去位置），`reg_seq` 表示入库登记顺序；回放排序键为
  `(occurred_us, reg_seq)`，精确落实“按实际时刻判断，同刻按登记顺序”。
- **补登不污染原判定**：pending 补登只存在于 `backfills` 表；只有 apply 校验通过才
  向 `door_events` 插入 `source='backfill'` 的记录。失败只把补登单置 `rejected`
  并写原因，不写门记录。

### 1.2 判定引擎（`app/adjudication.py`，`recompute()`，第 34 行起）

每次领班查询都从全部已提交记录**全量回放**（不维护易被历史插入打乱的增量状态）：

1. 初始：所有厅 `needs_patrol=True`（状态 `pending`），所有门 `closed`。
2. 合并开关门与查空为统一时间线并按 `(occurred_us, reg_seq)` 排序
   （`adjudication.py:108`）。
3. 回放 `open`：置门开启 → 求该门在门-厅拓扑图中的**静态连通分量**（BFS，
   `adjudication.py:79-96`）→ 若分量内存在任一 `needs_patrol=True` 的厅，
   则整个分量全部置待巡并追加可审计依据（`adjudication.py:117-145`），
   同时生成 `triggers` 记录（触发门、时刻、分量编码、触发时仍待查的厅）。
4. 回放 `close`：仅置门关闭，**不清除**复查标记。
5. 回放查空：检查该厅全部关联门在当前回放点的状态；全关则 `effective=True`、
   该厅销项（`clear`，记录最近生效查空）；否则 `effective=False` 并给出未关门清单，
   状态不变。
6. 输出每厅 `state`（`pending` 初始待查 / `awaiting_recheck` 曾生效后被触发 /
   `clear` 查空通过）、`reasons` 依据链、当前门状态、每条查空的重判结论、
   触发链、pending 补登单与计数。

全量回放天然满足补登重判：补登成功后新门记录带着过去的 `occurred_us` 和最大的
`reg_seq` 进入时间线，与“此前收到的全部查空”一起重新回放——补登期间那条原本
不生效的查空可能因此变为生效（实测正是如此）。

### 1.3 API 与补登状态机（`app/main.py`、`app/service.py`、`app/schemas.py`）

- 基础数据：`POST/GET /api/halls`、`POST/GET /api/doors`。
- 记录：`POST /api/door-events`（实时登记即生效）、`GET /api/door-events`；
  `POST /api/checks`（**任何时候都收单**，响应直接带本次判定）、`GET /api/checks`。
- 补登：
  - `POST /api/backfills` 创建 pending 申请（校验编码存在、时刻不在未来、无重复）；
  - `POST /api/backfills/{id}/apply` 执行
    `_validate_backfill_timeline()`（`service.py:249`）：把候选事件按实际时刻插回，
    用既有记录折叠出此前门状态，要求 `open` 前为 closed、`close` 前为 open，
    并做重复检测；矛盾即驳回（409 + rejected 留痕），通过则写门记录并 applied
    （`service.py:284`）；
  - `POST /api/backfills/{id}/cancel`；
  - `POST /api/door-events/backfill` 一步式补登（申请+生效，失败 409 不写记录）。
- 领班：`GET /api/foreman/needs`（极简：待巡编码列表）与
  `GET /api/foreman/halls`（完整判定快照，`main.py:314`）。
- 演示辅助：`GET /` 中文状态看板（原生 JS 拉领班快照渲染）、`/docs` Swagger
  （所有接口带中文 summary 与字段说明）、`GET /api/health`、
  `POST /api/admin/reset`（需 `confirm:true`，清空并恢复 6 厅 4 门演示拓扑）。
- 全局业务错误 `ApiError` 统一转 JSON（404/409/422/400），Pydantic 校验失败
  由 FastAPI 返回 422；开放 CORS 便于演示。

### 1.4 容器化（`Dockerfile`、`docker-compose.yml`）

- `Dockerfile`：`python:3.12-slim-bookworm`，先装 `requirements.txt`
  （`fastapi==0.165.0`、`uvicorn[standard]==0.55.0`，已在 Python 3.12 实测安装
  并启动），拷贝 `app/`，`MUSEUM_DB=/data/museum.db`，内置 `HEALTHCHECK`，
  CMD 为 `uvicorn app.main:app --host 0.0.0.0 --port 8000`。
- `docker-compose.yml`：服务 `museum-patrol`，端口 `8000:8000`，
  命名卷 `museum-patrol-data` 持久化 `/data`，compose 级健康检查，
  `restart: unless-stopped`。
- `.dockerignore`/`.gitignore` 排除 `.git`、缓存、`*.db`、测试产物等。
- 首次启动自动建表并播种演示拓扑：A–F 六个展厅；D1(A-B)、D2(B-C)、D3(C-D)
  构成 4 厅连通链，D4(E-F) 为独立连通块；**无任何事件记录**，即“各厅待查、
  门全关”的初始态，方便从 `/docs` 直接开演。

### 1.5 需求逐条对照

| 题目要求 | 落地位置 / 验证 |
| --- | --- |
| FastAPI 服务 | `app/main.py`，`/docs` 200 |
| SQLite 记展厅、门连哪两厅、开关门与查空记录 | `app/db.py` 五张表 |
| 起初各厅待查、门全关 | `recompute` 初始状态 + 播种无记录；测试 `test_initial_state_all_pending_doors_closed` |
| 按实际时刻判断，同刻按登记顺序 | 排序键 `(occurred_us, reg_seq)`；测试 `test_same_timestamp_tie_breaks_by_registration_order`（正反两种登记顺序） |
| 只有厅门全关时查空才生效 | 回放点检查关联门状态；测试 `test_check_effective_only_when_all_doors_closed` |
| 开门后相通厅里有待查 → 整个连通区域重巡 | 开门分支静态分量传播；测试 `test_open_triggers_whole_component...`、`test_static_component_propagates_transitively`、`test_disconnected_components_do_not_cross` |
| 关门也不撤销复查 | close 不触碰标记；测试断言关门后仍待巡 |
| 漏报开关门可补登，补登期间仍可报查空 | pending 申请 + 查空接口不受补登影响；e2e 步骤 9–10 |
| 领班先按已生效门记录判定 | 快照只回放 `door_events`；pending 单仅展示；e2e 步骤 11 |
| 补登成功后用补齐门记录 + 此前全部查空重判 | apply 后全量 `recompute`；e2e 步骤 13 断言补登期间查空由不生效变生效、待巡列表收缩 |
| 补登失败仍按原门记录判断 | 矛盾补登 409/rejected、门记录不增加、待巡不变；e2e 步骤 12 + 测试 `test_one_shot_backfill_failure...` |
| Docker Compose 启动、/docs 演示 | 提供 `Dockerfile` + `docker-compose.yml`；YAML 校验通过；同命令在 Py3.12 验证（容器内实际构建受沙箱限制，见未完成项） |
| 交付前核对改动并实测 | 编译、12 测试、48 项 e2e、文件清点（见第 4 节） |

---

## 2. 实测结果

### 2.1 自动化测试（pytest，12/12 通过）

命令：`/tmp/pyenv/bin/python -m pytest tests/ -v`（Python 3.11.2，
fastapi 0.165.0 / starlette 1.10.0 / pydantic 2.14.4 / httpx 0.29.0）。

```
tests/test_adjudication.py::test_initial_state_all_pending_doors_closed PASSED
tests/test_adjudication.py::test_check_effective_only_when_all_doors_closed PASSED
tests/test_adjudication.py::test_open_triggers_whole_component_and_close_is_sticky PASSED
tests/test_adjudication.py::test_static_component_propagates_transitively PASSED
tests/test_adjudication.py::test_disconnected_components_do_not_cross PASSED
tests/test_adjudication.py::test_same_timestamp_tie_breaks_by_registration_order PASSED
tests/test_adjudication.py::test_backfill_pending_then_check_then_apply_rejudges_all PASSED
tests/test_adjudication.py::test_one_shot_backfill_failure_leaves_original_records PASSED
tests/test_adjudication.py::test_duplicate_backfill_rejected PASSED
tests/test_adjudication.py::test_cancel_pending_backfill PASSED
tests/test_adjudication.py::test_reset_endpoint PASSED
tests/test_adjudication.py::test_error_cases PASSED
======================== 12 passed, 1 warning in 2.17s =========================
```

原始输出：[`docs/pytest-transcript.txt`](pytest-transcript.txt)
（warning 仅为 Starlette 对新版 httpx 测试客户端的弃用提示，不影响结果；
报告中引用的 2.06s/2.17s 为不同次运行的耗时，各次结论均为 12 passed）。

### 2.2 真实 HTTP 端到端实测（48/48 断言通过，退出码 0）

以**全新 SQLite 库** `/tmp/museum_final.db` 启动真实 uvicorn
（命令与 Docker CMD 同款：`uvicorn app.main:app --host 127.0.0.1 --port 8000`），
运行 `python3 scripts/e2e_demo.py --base-url http://127.0.0.1:8000`。
完整原始记录：[`docs/e2e-transcript.txt`](e2e-transcript.txt)（48 行 `✅ PASS`、
0 行 `❌ FAIL`，汇总“通过 48 项，失败 0 项”）。

题目点名的两个实测动作，关键观察如下（运行批次编码 `T1201234954`）：

**(a) 开门触发复查（主线 A，步骤 3–6）**

- `-120min` 对 `…A1` 查空（D-A 门初始关）→ `effective=true`，领班待巡只剩 `…A2`；
- `-90min` 打开门 `D…A`：快照 `triggers` 记录
  `component_codes=[…A1,…A2]`、`pending_codes_at_trigger=[…A2]`、`fired=true`；
  `…A1` 由 `clear` 变为 `awaiting_recheck`，两厅均 `needs_patrol=true`；
- `-80min` 关门后查询：**两厅仍待巡**（关门不撤销），门当前状态 `closed`；
- 随后分别在 `-70/-60min` 对两厅查空（门已关）→ 均生效，A 线最终全部 `clear`。

**(b) 补登期间报查空 + 成功/失败重判（主线 B，步骤 9–14）**

时间线（B1/B2 与门 `D…B`）：`-120m` B1 查空生效 → `-100m` 开门触发整区复查 →
`-90m` 的关门**漏报**。

1. `POST /api/backfills` 补登 `-90m close` → 补登单 `#1` 为 `pending`；
2. **补登期间** `POST /api/checks` 对 B1 报 `-70m` 查空 → HTTP 201 正常收单，
   但按当时已生效门记录（只有 `-100m open`）判定 `effective=false`，
   原因“查空时刻该厅仍有门处于开启状态：D…B”；
3. 领班查询：B1/B2 均待巡，快照含 `pending_backfills=[#1]`，
   `/api/door-events` 中该门只有 1 条 `open`（pending 补登未写入门记录）；
4. 失败路径：另提 `-150m close` 补登单 `#2`（早于开门，时间线矛盾）→
   `apply` 返回 **409“补登失败，仍按原门记录判定：…缺少此前的开门记录”**，
   单 `#2` 置 `rejected` 并留原因；再次查询待巡列表不变、门记录仍为 1 条；
   服务日志对应 `POST /api/backfills/2/apply HTTP/1.1 409`，无异常栈；
5. 成功路径：`POST /api/backfills/1/apply` → **200**，生成
   `source='backfill'` 门记录；重判后——
   - 补登期间那条 B1 `-70m` 查空在 `GET /api/checks` 中变为
     **`effective=true`**（补齐的 `-90m` 关门早于该查空）；
   - B1 状态 `clear`，领班待巡列表 B 组收缩为只剩 `B2`；
   - 门当前状态回放为 `closed`；
6. 补登后对 B2 `-50m` 查空生效，本批 6 个实测厅最终全部无需再巡。

**(c) 同刻按登记顺序（步骤 15，2 项断言）**

- 同一时刻 `T` 先登记 C1 查空、后登记 DC 关门 → 查空判定**不生效**
  （同刻 reg_seq 小者先回放，查空时门仍开）；
- 另一组同一时刻先登记 DE 关门、后登记 E1 查空 → 查空**生效**。

另外对运行中的服务实测：`GET /docs` → 200（Swagger UI）、`GET /` → 200
（中文看板）、`GET /openapi.json` → 200（含全部目标路径）、
`GET /api/health` → 200；uvicorn 访问日志中所有请求状态符合预期，无 traceback。

README 第 3 节给出的 curl 演示序列（重置 → 查空 → 开门触发 ABCD 整区 →
补登期间查空不生效 → pending 查询 → apply 重判销项 → 矛盾补登 409）
也已用独立标准库脚本按文档逐步执行核对，**17 项预期全部成立**
（含 409 响应中的驳回原因与 rejected 留痕），保证照文档操作即可复现。

### 2.3 容器等价验证（因沙箱无 Docker）

- `docker-compose.yml` 用 PyYAML 解析并断言关键结构
  （端口 `8000:8000`、`MUSEUM_DB=/data/museum.db`、命名卷名
  `museum-patrol-data`、healthcheck）通过。
- 用 uv 安装独立 **Python 3.12** 环境，按 `requirements.txt` 安装
  fastapi 0.165.0 / uvicorn 0.55.0（与 Dockerfile 基础镜像同系），
  启动 `uvicorn app.main:app`（端口 8001）：`/api/health` 200、
  首次播种后 `/api/foreman/needs` 返回 `['A'..'F']`、`/docs` 200。
- 最终 8000 端口实测服务本身使用 Python 3.11 + 同一套锁定依赖，
  启动命令与容器 CMD 完全一致。

## 3. 交付前核对（改动核对）

- `python -m compileall app scripts tests` 通过（无语法错误）。
- 全量 pytest 12/12 通过；e2e 48/48 通过（上述记录为最终代码下的干净库复跑结果；
  最后一次对 `app/main.py` 仅改动模块级 `MUSEUM_SEED` 读取与导入清理，
  改动后已重跑 pytest 12/12）。
- 工作区文件清单（不含 `.git`、`__pycache__`、`.pytest_cache`）：

```
.dockerignore  .gitignore  Dockerfile  README.md  DELIVERY.md
docker-compose.yml  requirements.txt
app/__init__.py  app/db.py  app/adjudication.py  app/schemas.py
app/service.py  app/main.py  app/timeutil.py
scripts/e2e_demo.py
tests/conftest.py  tests/test_adjudication.py
docs/e2e-transcript.txt  docs/pytest-transcript.txt
test-results/pytest.txt
```

- `git status`：上述文件均为新增未跟踪（仓库初始提交为空树，无既有代码被修改；
  会话开始时工作区 clean）。未在 `/workspace` 留下任何 `*.db`
  （所有实测库都在 `/tmp`）。
- 复现实验：`docker compose up --build` 后执行
  `python3 scripts/e2e_demo.py`（脚本仅用标准库，也可用 `--base-url` 指向
  任意地址）；或 `python -m pytest tests/ -q`。

## 4. 设计取舍（需要评审知晓的口径）

1. **“连通区域”按门表拓扑静态连通分量计算**：门记录定义“门连着哪两个厅”，
   分量不因门当前开/关而改变；开门事件是复查触发时机，门的开/关状态用于
   查空生效判定。此口径下开门可沿拓扑链传播（测试
   `test_static_component_propagates_transitively` 锁定）。若题意要求仅按
   “当前开启的门”做动态连通，改动集中在 `app/adjudication.py` 开门分支的
   分量求解（约 10 行），引擎其余部分不变。
2. **补登失败规则**题目未定义，本实现采用确定性的“时间线动作一致性 + 重复检测”
   （open 前须 closed、close 前须 open、同门同刻同动作不可重复）。任何失败都
   不写 `door_events`，从而保证“仍按原门记录判断”。
3. 领班查询为**当前时刻全量快照**（事件回放至全部记录末尾）；未提供
   as-of 历史时点查询与分页。

## 5. 未完成项 / 限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境中没有 `docker`/
   `dockerd`/`docker-compose`，无 `/var/run/docker.sock`，当前用户 uid=1001
   无 root/sudo，且 `unshare -Ur` 被拒（user namespace 不可用），
   rootless Docker 也无法搭建。已用“Python 3.12 + 锁定依赖 + 与 Dockerfile
   相同的 uvicorn 启动命令 + Compose YAML 校验”做了等价验证；
   **需在有 Docker 的验收环境执行一次 `docker compose up --build` 完成容器级
   验收**（若构建网络无法访问 PyPI，需配置内网 pip 镜像）。
2. **无身份认证与权限模型**：领班与巡查员共用同一 API 面，未区分角色/签名；
   生产化需加鉴权、操作人审计与速率限制。
3. **未做并发压测**：SQLite + 每请求连接适用于闭馆巡查这类低频演示/中小规模
   场景；多写入并发下依赖 SQLite 忙等待（`busy_timeout=30000`），高并发应迁移
   PostgreSQL。
4. **未提交 git commit / 未打镜像标签推送**：按约定仅在用户明确要求时提交；
   镜像仅由 Compose 本地构建（`museum-patrol-fastapi:1.0.0`）。
5. 前端仅提供一个零依赖的状态看板与 Swagger 文档，未做独立巡查员/领班 UI；
   所有业务能力均通过 API 与 `/docs` 提供，符合题目“从 /docs 演示”的要求。

---
---

# 第二阶段交付：双器材车回库 API（2026-12-02 增量）

- 任务：闭馆后领班把两辆器材车送回各自库房；新增回库 API，输入每辆车的起点厅
  与回库厅，按现有门况排出**轮数最少**的方案；每轮每车可等候或穿过一扇开着的门，
  到库即停；同轮两车不能走同一扇门、轮末不能停在同一厅；逐轮列出两车停车厅与
  所走门；门岗照常报开关门；领班凭方案号确认下发，按下发时刻已入账门况核对；
  途经门已关则旧方案作废、按最新门况重排、新方案须再确认；排不出说明原因；
  其余门开关不影响下发；用现有 Docker Compose 启动并在 /docs 演示双车避让与
  下发前关门重排；完工核对改动并自测，写明实现、实测与未完成项。
- 结论：**pytest 27/27 通过（新增回库用例 15 个，原有 12 个全部保持通过）；
  对真实 uvicorn 服务的回库端到端脚本 112/112 断言通过；原巡查 e2e 脚本
  48/48 回归通过；README 固定 curl 序列 20/20 核对通过**（含对“含外键环的
  富数据库”执行 reset 的回归）。本轮还发现并修复了一个重置接口在外键环数据下
  500 的潜在缺陷（见第 4 节）。本沙箱仍无 Docker 守护进程，容器级
  `docker compose up --build` 未能在本机实际执行（见第 6 节），已用与
  Dockerfile 同系的 Python 3.11 + `requirements.txt` 锁定版本依赖 + 与 CMD
  完全相同的 uvicorn 启动命令完成真实 HTTP 实测。

## 1. 实现内容

### 1.1 新增核心排程器 `app/routing.py`（纯计算，无 FastAPI/SQLite 依赖）

- `solve_return_plan(halls, doors, door_open, cart1, cart2)`：联合状态 BFS。
  状态 `(p1, p2)` 为两车当前厅 id；每个状态枚举两车各自的一轮动作
  （`wait` 或沿**当前开着的**关联门移动到对端厅，动作带门 id/编码/名称与
  中文说明），对动作组合施加两条硬约束：
  - 轮末 `q1 != q2`（轮末不同厅）；
  - 两车均移动时 `door_id` 不同（同轮不同门）。
  每边耗时一轮，BFS 首次出队目标 `(depot1, depot2)` 的深度即**最少轮数**，
  父指针重建逐轮方案。
- **到库即停**：某车当前厅等于其回库厅时，动作表只剩“原地停驶”
  （`stopped_at_depot=true`），因此到库后不可能再穿门。
- **确定性规范方案**：穿门动作按 `(door_code, door_id)` 升序、等候排在最后，
  车 1 动作外层、车 2 内层枚举，BFS 首次发现记父状态；同一输入输出唯一，
  便于演示与测试锁定（星形避让场景的规范第 1 轮即“车 1 进岔厅、车 2 等候”）。
- 输出逐轮结构：每轮 `round`、两车 `carts[]`（`action/move|wait`、
  `from/to_hall_code`、`door_code/door_name`、`note`、`stopped_at_depot`）、
  `end_halls`、一句中文 `text`；顶层 `rounds`、`used_doors`（有序去重）、
  `carts`（每车起点/库房与移动/等候轮数）、`stats`、`schedule_text`、约束说明。
- **不可行诊断** `_diagnose_infeasible()`：对每车分别在“当前开门图”和“门表
  全图”上 BFS 求通路，给出 `open_reachable`、开放路径厅/门、拓扑路径上当前
  关闭的门清单；区分三类原因——无全开门通路（点名关闭的门/不同连通分量）、
  两车回库厅相同、各自可达但联合避让无解（无岔路通道相向顶牛/缺并行门）；
  另附当前开/关门编码与联合状态探索数。设有 `MAX_JOINT_STATES=100_000`
  安全上限。

### 1.2 持久化与状态机 `app/return_service.py` + `app/db.py`

- 新表 `return_plans`（`db.py` SCHEMA_SQL，`CREATE TABLE IF NOT EXISTS`，
  对已有命名卷库启动时自动补建，无需迁移）：方案号 `plan_no`（落库后回填
  `RP-####`）、两车标签与四个厅 id 外键、`status`
  （`pending_confirm/dispatched/voided` CHECK）、`min_rounds`、
  `schedule_json`（完整排程产物）、`used_door_ids_json`、
  `door_states_json`（排程时刻全部门状态快照）、`open_door_codes_json`、
  `replanned_from_id` / `superseded_by_id` 两个自引用外键（重排链双向留痕）、
  `void_reason`、`confirm_check_json`（下发核对结果）、
  `created_at/confirmed_at/confirmed_by/note`；状态索引。
- `create_return_plan()`：解析并校验厅编码（不存在 → 404，复用
  `service.get_hall_by_code`），门况一律取 `adjudication.recompute()` 的
  `door_states_now`（**已生效门记录**回放；pending 补登不计入），求解；
  可行则落库为 `pending_confirm` 并返回完整视图；不可行抛 `ApiError(409)`，
  `detail` 为中文原因、`details` 为完整诊断（不可行请求不落方案行）。
- `confirm_return_plan(plan_id, confirmed_by)`（方案号确认下发）：
  1. 方案不存在 → 404；已 `dispatched` → 409 防重复；已 `voided` → 409
     并提示 `superseded_by_id` 对应的新方案号。
  2. 按下发时刻重新回放已入账门况，只核对方案 `used_door_ids` 中各门当前状态，
     生成 `confirm_check`（核对时刻、依据说明、关闭的途经门清单、
     `other_doors_ignored=true`、`result=ok/stale`）。
  3. 全部途经门开着 → 置 `dispatched`、写确认人/时间/核对记录，返回
     `{dispatched:true, result:"dispatched", plan}`。
  4. 有途经门关闭 → 旧案置 `voided` 并写作废原因；用同一组车输入与**最新门况**
     重新求解：可行则 `_persist_plan()` 生成新方案号（`replanned_from_id=旧id`），
     回填旧案 `superseded_by_id`，一次事务提交，返回
     `{dispatched:false, result:"replan_required", old_plan, new_plan}`
     （HTTP 200，新方案仍为 `pending_confirm`，须再确认）；
     重排仍不可行 → 先提交旧案作废，再抛 409，`details` 含 `voided_plan`
     与 `replan` 诊断。
- **其余门不参与核对**：核对集合仅为方案途经门；无关门（含其开关）不影响下发，
  有专门测试与 demo 步骤锁定。
- `reset_all()` 增强（见第 4 节缺陷修复）：重置前 `commit()` 并对请求连接
  `PRAGMA foreign_keys=OFF`，保证含外键环的富数据库也能整库重建。

### 1.3 HTTP 层 `app/main.py` / `app/schemas.py` / 根看板

- 新 Tag「6. 回库调度（双器材车：最少轮避让排程 / 方案号确认下发 / 关门作废重排）」，
  原演示管理顺延为 7；FastAPI 应用描述补充回库规则与接口流程。
- 4 个路由：`POST /api/return-plans`（201）、`GET /api/return-plans`、
  `GET /api/return-plans/{plan_id}`、`POST /api/return-plans/{plan_id}/confirm`
  （body 可选 `PlanConfirmRequest{confirmed_by}`，无 body 也可调用）；
  业务错误统一走既有 `ApiError` → JSON `{detail, details}` 处理。
- 请求模型 `CartRouteInput`（`cart_label` 可选、厅编码 pattern 校验、
  Swagger examples）与 `ReturnPlanCreate`、`PlanConfirmRequest`，全部带
  中文 Field 说明，`/docs` 可直接逐字段填写演示。
- 根路径中文看板新增「双器材车回库方案」面板：拉取 `/api/return-plans`
  渲染方案号、状态徽章（待确认/已下发/已作废）、两车路线、轮数、确认人/时间、
  作废说明，并新增回库 JSON 入口按钮与演示脚本提示。

### 1.4 实测脚本与文档

- 新增 `scripts/return_demo.py`（纯标准库，112 项断言）：时间戳编码保证可重复
  执行；场景 A 星形避让拓扑（5 厅 4 门）验证 3 轮规范让行方案并逐轮校验全部
  约束，脚本内**独立实现**联合 BFS 交叉核对最少轮数，随后确认下发、重复确认 409；
  场景 B 矩形双通路（8 厅 6 门）先排北道 2 轮旧案 RP-0002，下发前关闭其第 1 轮
  途经门 → confirm 返回 `replan_required`、旧案 voided、新案 RP-0003 改走南道
  2 轮且避开关门；再关闭无关门 W → 新案确认仍 dispatched；旧案号再确认 409 且
  提示新号；场景 C 门未开 409 点名关门、相向顶牛链 409 给联合避让原因。
- `README.md` 新增第 4 章（排程口径、状态机语义、可反复执行的固定 curl 序列、
  脚本用法），API 一览表补 4 个端点，测试/目录章节更新为 27 测试与新文件。
- 实测原始输出：`docs/pytest-transcript.txt`（27 passed）、
  `docs/return-demo-transcript.txt`（112/0）、`docs/e2e-transcript.txt`
  （48/0 回归）、`docs/reset-curl-verify.txt`（固定 curl 序列 20/20）；
  `test-results/pytest.txt` 同步为 27 测试结果。

## 2. 需求逐条对照

| 题目要求 | 落地 / 验证 |
| --- | --- |
| 加个回库 API，输入每辆车起点厅和回库厅 | `POST /api/return-plans`，`cart1/cart2` 各含 `start_hall_code/depot_hall_code`；未知厅 404（`test_unknown_hall_returns_404`） |
| 按现有门况排轮数最少的方案 | 门况取已入账门记录回放；联合状态 BFS 最短深度；测试与 demo 均用独立 BFS 交叉核对（星形 3、错峰链 2、绕行 1/重排 3） |
| 每轮每车可原地等候，也可穿过一扇开着的门 | 动作集 `wait` + 开着的关联门移动，每车每轮至多一门；`assert_schedule_legal`/脚本逐轮断言 |
| 到库就停 | 到库后动作只剩 wait；测试校验“到达后所有后续轮只等候且停在库房” |
| 两车同轮不能走同一扇门 | 转移过滤 `door_id` 相同且均移动；测试 `test_star...`/`test_chain...` 与 demo 逐轮断言；并行门同厅对不同编码可同轮使用（`test_parallel_doors...`） |
| 轮末也不能停在同一个厅 | 转移过滤 `q1==q2`；全部方案逐轮断言 `end_halls` 不同 |
| 逐轮列出两车停在哪个厅、走哪扇门 | 每轮 `carts[]` 含 `to_hall_code/door_code` 与中文 `text`；README/transcript 有可读轮表 |
| 排程时门岗照常报开关门 | 复用既有 `POST /api/door-events`，排程/确认实时读最新已入账门况；demo 步骤 8/11 门岗关门 |
| 领班凭方案号确认下发 | `POST /api/return-plans/{id}/confirm`，方案号 `RP-####`/数字 id 均可在路径使用；记录确认人/时间 |
| 按下发生效时已入账的门况核对 | confirm 内重新 `recompute` 回放 `door_events`；`confirm_check.basis` 写明口径；pending 补登不计入 |
| 途经门若已关，旧方案作废，按最新门况重排，新方案须再确认 | confirm 检测关闭途经门 → 旧案 voided + 自动建新案（新号、pending、双向链接）→ 对新 id 再 confirm 才 dispatched；`test_close_route_door_before_confirm_voids_and_replans` + demo 场景 B + curl 序列 |
| 排不出就说明原因 | 409 + `reason` + `details` 诊断（关门点名、独立通路、联合死锁、同库）；6 个不可行测试/2 个 demo 场景覆盖 |
| 其余门的开关不影响下发 | 核对仅覆盖 `used_door_ids`；`test_unrelated_door_open_close_does_not_block_dispatch` 与 demo 步骤 11–12（关闭无关门 W 后新案照常下发） |
| 用现有 Docker Compose 启动，在 /docs 演示双车避让和下发前关门重排 | Compose/Dockerfile 未改、YAML 校验通过；新接口在 `/docs` 分组 6 带中文说明；`return_demo.py` 对运行服务演示两主线；README 4.2 给出 /docs 等价 curl 序列 |
| 完工前核对改动并自测，写明实现、实测、未完成项 | compileall、27 pytest、112+48 e2e、20 curl 核对、日志无 traceback、文件清点（见第 5、6 节） |

## 3. 实测结果（最终代码，干净库 `/tmp/return-final.db`，uvicorn 与 Docker CMD 同命令）

环境：Python 3.11.2（沙箱系统 Python，无 pip/ensurepip；用 pip wheel 引导后
经清华镜像把 `fastapi==0.165.0`、`uvicorn[standard]==0.55.0`、pytest 9.2.0、
httpx 0.29.0 等装入 `/tmp/pylibs`，版本与第一阶段 transcript 一致），
`PYTHONPATH=/tmp/pylibs` 启动 `python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000`，
`MUSEUM_DB=/tmp/return-final.db MUSEUM_SEED=1`。

1. **pytest：27 passed**（`docs/pytest-transcript.txt`）。新增 15 个回库测试
   全部通过，原 12 个巡查/补登测试无回归；唯一 warning 是 Starlette 对新版
   httpx TestClient 的弃用提示，不影响结果。
2. **回库端到端：112/112 通过，退出码 0**（`docs/return-demo-transcript.txt`，
   批次 `1202153511`）。关键观察：
   - 场景 A 星形拓扑方案 RP-0001 = 3 轮：
     `第1轮 车1 停 Q 走 RD…PQ（P→Q）；车2 停 S 原地等候`；
     `第2轮 车1 停 R 走 DQR；车2 停 Q 走 DSQ`；
     `第3轮 车1 停 R 已到库停驶；车2 停 T 走 DQT`；
     独立 BFS 最优值同为 3；确认后 dispatched，重复确认 409。
   - 场景 B：旧案 RP-0002 北道 2 轮（R1 车1 走 N1、车2 走 UV；R2 车1 走 N2）；
     关闭 N1 后 confirm → 200 `replan_required`，RP-0002 voided（原因点名 N1、
     核对 `result=stale`、`closed_used_doors=[N1]`），新案 RP-0003 改走南道
     S1/S2 仍 2 轮且独立 BFS 一致；旧号再确认 409 并提示 RP-0003；
     关闭无关门 W 后确认 RP-0003 → dispatched，核对 `closed_used_doors=[]`、
     `other_doors_ignored=true`；旧案 `superseded_by_id=3`。
   - 场景 C：未开门 → 409 且 detail 点名门编码；相向顶牛链 → 409 联合避让原因。
3. **原巡查 e2e：48/48 通过**（`docs/e2e-transcript.txt` 已用最终代码刷新），
   证明新增表/路由/看板改动未影响既有两条主线。
4. **README 固定 curl 序列：20/20 通过**（`docs/reset-curl-verify.txt`）：
   reset → 场景一 RP-0001（A→C/B→D，2 轮错峰）确认下发 → 登记 D5 绕行门 →
   场景二 RP-0002（A→D/E→F，D5 直达 1 轮）→ 关 D5 → confirm 2 得
   RP-0003（链上 3 轮，途经序 `D1,D4,D2,D3`）→ confirm 3 下发；列表终态
   `RP-0001 dispatched(2轮)`、`RP-0002 voided(1轮)`、`RP-0003 dispatched(3轮)`。
   该序列的第 0 步 reset 运行在已被两个 demo 写入“外键环富数据”的同一库上
   （见第 4 节），是对重置修复的真实回归验证。
5. 运行期服务日志 `/tmp/uvicorn-final.log` 中 `Traceback`/`500 Internal`
   计数为 0；`/docs` 200、`/` 200（含回库面板）、`/openapi.json` 含三个新路径
   与排序正确的 7 个 Tag；`docker-compose.yml` 经 PyYAML 解析断言
   （端口 `8000:8000`、`MUSEUM_DB=/data/museum.db`、命名卷
   `museum-patrol-data`、healthcheck）。

## 4. 本轮自测发现并修复的缺陷：reset 在外键环数据下 500

- **现象**：在同一服务库上先跑回库 demo（产生 RP-0002↔RP-0003 自引用重排链）
  再跑巡查 e2e（产生已生效补登的 `door_events.backfill_id ↔
  backfills.applied_event_id` 交叉环），随后执行 README 序列的
  `POST /api/admin/reset` 返回 500；日志
  `sqlite3.IntegrityError: FOREIGN KEY constraint failed`，定位在
  `app/db.py` `reset_all()` 的 DROP `executescript`（连接 `PRAGMA
  foreign_keys=ON` 下 DROP TABLE 的隐式删行在交叉环上触发约束）。
  脚本在第一条 `return_plans` 已删后于 `door_events` 处中止，导致
  `return_plans` 表缺失而其余旧表保留，之后所有回库接口 500。
- **为何既有测试没抓到**：第一阶段的 reset 测试只在空/仅种子库上调用 reset；
  新增的回库 reset 测试最初也只有一张无自引用链接的方案行；只有“富数据 +
  外键环 + reset”组合才触发。
- **修复**：`reset_all()` 在整库重建前 `conn.commit()` 并对该请求级连接执行
  `PRAGMA foreign_keys = OFF`，再 DROP/CREATE/播种；连接随请求关闭，不影响
  其他连接。新增回归测试 `test_reset_succeeds_with_fk_cycles_from_applied_backfill`
  （HTTP 链路制造已生效补登环 + 回库方案后 reset 必须 200 且服务立即可用）。
  另用独立脚本对照：旧 DROP 逻辑在环数据上稳定复现
  `FOREIGN KEY constraint failed`，修复后的 `reset_all` 成功重建并播种 6 厅、
  新表就位。修复后重跑全部 27 测试与上述全部 live 实测，reset 均 200、日志无 500。

## 5. 交付前核对（改动清单）

- 新增：`app/routing.py`、`app/return_service.py`、
  `tests/test_return_plans.py`（15 用例）、`scripts/return_demo.py`、
  `docs/return-demo-transcript.txt`、`docs/reset-curl-verify.txt`；
  刷新：`docs/pytest-transcript.txt`、`docs/e2e-transcript.txt`、
  `test-results/pytest.txt`。
- 修改：`app/db.py`（return_plans 表/索引、reset 删表清单与 FK 修复）、
  `app/schemas.py`（3 个回库模型）、`app/main.py`（Tag/4 路由/应用描述/
  根看板回库面板）、`app/__init__.py`（模块说明）、`README.md`（第 4 章与
  API/测试/目录章节）、`DELIVERY.md`（本报告）。
- `python3 -m compileall app scripts` 通过；工作区内无 `*.db`/`*.db-*`
  实测库（全部位于 `/tmp`）；未执行 git commit（用户未要求）。
- `docker-compose.yml`、`Dockerfile`、`requirements.txt` 本轮无需改动
  （新表随应用启动 `CREATE TABLE IF NOT EXISTS` 自动建立；依赖未增加，
  排程器仅用标准库）。

## 6. 未完成项 / 限制（本轮）

1. **仍未在本沙箱实际执行 `docker compose up --build`**：环境无 `docker`/
   `podman`/`nerdctl`、无 `/var/run/docker.sock`，uid=1001 无 sudo，
   user namespace 不可用（与第一阶段相同）。已用 Python 3.11 + 锁定依赖
   （与镜像 `python:3.12-slim` 同系、依赖版本与第一阶段容器等价验证一致）+
   与 Docker CMD 相同的 uvicorn 命令完成真实服务实测，并校验 Compose YAML；
   **请在有 Docker 的验收环境执行 `docker compose up --build` 后运行
   `python3 scripts/return_demo.py` 完成容器级验收**（若构建网络访问 PyPI
   受限，需配置内网镜像；本轮本机实测使用了清华镜像装依赖，不影响
   `requirements.txt` 固定版本与 Docker 构建）。
2. **回库只到“方案 + 下发留痕”**：不模拟两车按轮次实际行驶、不接收执行
   回传/轮次确认；题目要求的排程与确认-重排闭环已完整实现并可演示。
3. **排程为当前门况快照下的一次性最优解**：方案不随执行过程中的门况变化
   自动推进；门况变化的处置点定义在“确认下发”时刻（题目明确的核对点）。
   若后续需要执行中重排，可在轮次执行接口上复用 `routing.solve_return_plan`。
4. 沿用既有限制：无鉴权/角色/签名、未做并发压测（SQLite + busy_timeout
   适配低频演示）、前端为零依赖看板 + Swagger；回库算法面向博物馆稀疏图，
   设了 10 万联合状态保护，超大规模稠密拓扑需改增量/启发式。
5. 边界口径：两车初始已在各自库房时返回 0 轮方案；两车指定同一回库厅时
   按“轮末不同厅 + 到库即停”判定不可行并给出明确原因（0 轮且同厅的
   字面情形仅在两车初始都已在该厅时成立）；最优方案并列时采用固定字典序
   规范解（不额外优化等候轮数等次级目标）。
