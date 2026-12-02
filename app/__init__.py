"""闭馆巡查 · 展厅查空与复查判定 · 双器材车回库排程服务。

模块划分：
- ``timeutil``       实际时刻的解析与排序键
- ``db``             SQLite 连接、建表、演示数据（含 return_plans 方案表）
- ``adjudication``   事件回放 / 全量重判核心（纯只读计算）
- ``routing``        双车回库最少轮联合 BFS 排程（纯计算，可脱离 HTTP 测试）
- ``service``        巡查用例层：登记、补登状态机与时间线校验、重置
- ``return_service`` 回库方案用例层：排程落库、方案号确认下发、关门作废重排
- ``schemas``        Pydantic 请求模型
- ``main``           FastAPI 路由与 /docs 演示入口
"""

__version__ = "1.0.0"
