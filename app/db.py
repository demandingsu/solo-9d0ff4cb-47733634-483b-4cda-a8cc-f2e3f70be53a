"""SQLite 持久层：展厅、门（连着哪两个厅）、开关门记录、查空记录、补登单。

设计要点
--------
1. 每张事件表都有自增主键 ``id``（数据库内的行序），另有全局登记序号
   ``reg_seq``：开关门记录与查空记录共用一条单调序列，因此“同一实际时刻”
   的事件可以严格按登记顺序排列。
2. ``occurred_us`` 是事件的**实际发生时刻**（UTC 微秒），补登的历史事件
   即使刚刚才录入，也会回到它真实发生的时间位置参与回放。
3. 只有 ``door_events`` 中的行是“已生效的门记录”；``backfills`` 里
   ``pending`` 的补登单尚未写入门记录，不参与判定。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional

from .timeutil import iso_from_us, now_us

#: 数据库文件路径：容器内由 Compose 注入 ``MUSEUM_DB=/data/museum.db``；
#: 本地直接运行时默认落在当前目录的 ``museum_patrol.db``。
DB_PATH = os.environ.get("MUSEUM_DB", "museum_patrol.db")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS halls (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,          -- 展厅业务编码，如 A / H1
    name       TEXT NOT NULL,                -- 展厅名称
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doors (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,         -- 门业务编码，如 D1
    name       TEXT,
    hall_a_id  INTEGER NOT NULL REFERENCES halls(id),
    hall_b_id  INTEGER NOT NULL REFERENCES halls(id),
    created_at TEXT NOT NULL,
    CHECK (hall_a_id <> hall_b_id)
);

-- 开关门记录（已生效的门记录）。action: open=开门 / close=关门。
CREATE TABLE IF NOT EXISTS door_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_seq       INTEGER NOT NULL UNIQUE,   -- 全局登记顺序（与查空记录共用）
    door_id       INTEGER NOT NULL REFERENCES doors(id),
    action        TEXT NOT NULL CHECK (action IN ('open', 'close')),
    occurred_at   TEXT NOT NULL,             -- 实际时刻 ISO-8601
    occurred_us   INTEGER NOT NULL,          -- 实际时刻排序键（UTC 微秒）
    source        TEXT NOT NULL DEFAULT 'live'
                  CHECK (source IN ('live', 'backfill')),
    backfill_id   INTEGER REFERENCES backfills(id),
    actor         TEXT,                      -- 上报人
    note          TEXT,
    created_at    TEXT NOT NULL
);

-- 查空记录（巡查员报“查空”）。
CREATE TABLE IF NOT EXISTS check_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reg_seq       INTEGER NOT NULL UNIQUE,   -- 全局登记顺序
    hall_id       INTEGER NOT NULL REFERENCES halls(id),
    occurred_at   TEXT NOT NULL,
    occurred_us   INTEGER NOT NULL,
    inspector     TEXT,                       -- 巡查员
    note          TEXT,
    created_at    TEXT NOT NULL
);

-- 漏报开关门的补登单（两阶段：pending -> applied / rejected / cancelled）。
CREATE TABLE IF NOT EXISTS backfills (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    door_id           INTEGER NOT NULL REFERENCES doors(id),
    action            TEXT NOT NULL CHECK (action IN ('open', 'close')),
    occurred_at       TEXT NOT NULL,
    occurred_us       INTEGER NOT NULL,
    actor             TEXT,
    note              TEXT,
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'applied', 'rejected', 'cancelled')),
    reason            TEXT,                   -- 失败原因 / 处理说明
    applied_event_id  INTEGER REFERENCES door_events(id),
    created_at        TEXT NOT NULL,
    processed_at      TEXT
);

-- 双器材车回库方案（排程产物 + 确认下发状态机）。
-- status: pending_confirm=已排程待领班凭方案号确认；dispatched=已核对门况并下发；
--         voided=下发核对发现途经门已关，旧方案作废（通常由重排的新方案取代）。
CREATE TABLE IF NOT EXISTS return_plans (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_no               TEXT NOT NULL UNIQUE,   -- 业务方案号，如 RP-0001
    cart1_label           TEXT NOT NULL,
    cart2_label           TEXT NOT NULL,
    start1_id             INTEGER NOT NULL REFERENCES halls(id),
    depot1_id             INTEGER NOT NULL REFERENCES halls(id),
    start2_id             INTEGER NOT NULL REFERENCES halls(id),
    depot2_id             INTEGER NOT NULL REFERENCES halls(id),
    status                TEXT NOT NULL DEFAULT 'pending_confirm'
                          CHECK (status IN ('pending_confirm', 'dispatched', 'voided')),
    min_rounds            INTEGER NOT NULL,
    schedule_json         TEXT NOT NULL,          -- 完整排程结果（逐轮/途经门/统计/文本）
    used_door_ids_json    TEXT NOT NULL,          -- 方案途经门 id（有序去重）
    door_states_json      TEXT NOT NULL,          -- 排程时刻全部门状态快照
    open_door_codes_json  TEXT NOT NULL,          -- 排程时刻处于开启的门编码
    note                  TEXT,
    replanned_from_id     INTEGER REFERENCES return_plans(id),  -- 本方案由哪张旧方案重排而来
    superseded_by_id      INTEGER REFERENCES return_plans(id),  -- 本方案作废后由哪张新方案取代
    void_reason           TEXT,
    confirm_check_json    TEXT,                   -- 确认下发时按已入账门况核对的结果
    created_at            TEXT NOT NULL,
    confirmed_at          TEXT,
    confirmed_by          TEXT
);

CREATE INDEX IF NOT EXISTS idx_door_events_door_time
    ON door_events(door_id, occurred_us, reg_seq);
CREATE INDEX IF NOT EXISTS idx_checks_hall_time
    ON check_records(hall_id, occurred_us, reg_seq);
CREATE INDEX IF NOT EXISTS idx_backfills_status ON backfills(status);
CREATE INDEX IF NOT EXISTS idx_return_plans_status ON return_plans(status);
"""

#: 演示用初始拓扑：一条 4 厅链 + 一个 2 厅连通块，共 6 厅 4 门。
SEED_HALLS = [
    ("A", "一号展厅 · 青铜馆"),
    ("B", "二号展厅 · 陶瓷馆"),
    ("C", "三号展厅 · 书画馆"),
    ("D", "四号展厅 · 玉器馆"),
    ("E", "五号展厅 · 临展一厅"),
    ("F", "六号展厅 · 临展二厅"),
]

#: (门编码, 门名称, 厅A编码, 厅B编码)
SEED_DOORS = [
    ("D1", "1号门（A-B）", "A", "B"),
    ("D2", "2号门（B-C）", "B", "C"),
    ("D3", "3号门（C-D）", "C", "D"),
    ("D4", "4号门（E-F）", "E", "F"),
]


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    """打开一个 SQLite 连接（Row 工厂、外键开启、忙等待）。"""
    path = db_path or DB_PATH
    # 内存库 / 相对路径 / 绝对路径都支持；确保父目录存在。
    if path != ":memory:":
        Path(path).resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT INTO app_meta(key, value) VALUES ('reg_seq', 0) "
        "ON CONFLICT(key) DO NOTHING"
    )
    conn.commit()


def next_reg_seq(conn: sqlite3.Connection) -> int:
    """分配全局登记序号（开关门与查空记录共用）。"""
    conn.execute("UPDATE app_meta SET value = value + 1 WHERE key = 'reg_seq'")
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'reg_seq'").fetchone()
    return int(row["value"])


def seed_demo(conn: sqlite3.Connection) -> None:
    """写入演示拓扑（仅在展厅表为空时）。初始没有任何开关门 / 查空记录：
    各厅待查、门全关。"""
    existing = conn.execute("SELECT COUNT(*) AS n FROM halls").fetchone()["n"]
    if existing:
        return
    ts = iso_from_us(now_us())
    hall_code_to_id: dict[str, int] = {}
    for code, name in SEED_HALLS:
        cur = conn.execute(
            "INSERT INTO halls(code, name, created_at) VALUES (?, ?, ?)",
            (code, name, ts),
        )
        hall_code_to_id[code] = int(cur.lastrowid)
    for code, name, a, b in SEED_DOORS:
        conn.execute(
            "INSERT INTO doors(code, name, hall_a_id, hall_b_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, name, hall_code_to_id[a], hall_code_to_id[b], ts),
        )
    conn.commit()


def init_db(db_path: Optional[str] = None, seed: bool = True) -> None:
    """建表并（可选）播种演示数据。幂等。"""
    conn = connect(db_path)
    try:
        create_schema(conn)
        if seed:
            seed_demo(conn)
    finally:
        conn.close()


def reset_all(conn: sqlite3.Connection, seed: bool = True) -> None:
    """清空全部业务数据并重建表（演示 / 反复实测用）。

    这里做的是整库级 DROP + 重建，而数据中存在外键交叉引用环：
    ``door_events.backfill_id -> backfills.id`` 与
    ``backfills.applied_event_id -> door_events.id``，以及
    ``return_plans`` 的 ``replanned_from_id / superseded_by_id`` 自引用环。
    连接默认 ``PRAGMA foreign_keys=ON`` 时，DROP TABLE 的隐式删行可能在
    环上触发 ``FOREIGN KEY constraint failed`` 并使重建半途而废。
    因此先提交当前事务并对**本连接**关闭外键强制，再执行删表/建表；
    该连接为请求级连接，用完即关，不影响其他连接。
    """
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        DROP TABLE IF EXISTS return_plans;
        DROP TABLE IF EXISTS door_events;
        DROP TABLE IF EXISTS check_records;
        DROP TABLE IF EXISTS backfills;
        DROP TABLE IF EXISTS doors;
        DROP TABLE IF EXISTS halls;
        DROP TABLE IF EXISTS app_meta;
        """
    )
    create_schema(conn)
    if seed:
        seed_demo(conn)
