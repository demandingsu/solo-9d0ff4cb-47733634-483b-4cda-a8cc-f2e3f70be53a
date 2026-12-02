"""API 请求 / 响应的 Pydantic 模型（同时用于 /docs 的参数说明）。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class HallCreate(BaseModel):
    code: str = Field(
        ...,
        min_length=1,
        max_length=32,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="展厅业务编码，唯一，例如 A、H1、E2E-A1",
        examples=["A"],
    )
    name: str = Field(..., min_length=1, max_length=64, description="展厅名称", examples=["一号展厅 · 青铜馆"])


class DoorCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$",
                      description="门业务编码，唯一，例如 D1", examples=["D1"])
    name: Optional[str] = Field(None, max_length=64, description="门的可读名称")
    hall_a_code: str = Field(..., description="门连接的第一个展厅编码", examples=["A"])
    hall_b_code: str = Field(..., description="门连接的第二个展厅编码（须与第一个不同）", examples=["B"])


class DoorEventCreate(BaseModel):
    """巡查员 / 门岗上报一条开关门记录（实时登记，立即生效）。"""

    door_code: str = Field(..., description="门编码", examples=["D1"])
    action: Literal["open", "close"] = Field(..., description="open=开门，close=关门")
    occurred_at: Optional[datetime] = Field(
        None,
        description="实际发生时刻（ISO-8601，可带时区）。留空则取服务器当前时刻。",
    )
    actor: Optional[str] = Field(None, max_length=64, description="上报人", examples=["门岗-小王"])
    note: Optional[str] = Field(None, max_length=500, description="备注")


class CheckCreate(BaseModel):
    """巡查员上报一次“查空”。无论当前门状态如何都会收单留痕；
    是否生效由判定引擎按实际时刻与门记录回放决定。"""

    hall_code: str = Field(..., description="被查空的展厅编码", examples=["A"])
    occurred_at: Optional[datetime] = Field(
        None,
        description="查空实际时刻（ISO-8601）。留空取服务器当前时刻。补登期间也可正常上报。",
    )
    inspector: Optional[str] = Field(None, max_length=64, description="巡查员", examples=["巡查员-甲"])
    note: Optional[str] = Field(None, max_length=500, description="备注")


class BackfillCreate(BaseModel):
    """漏报开关门的补登申请。

    创建后状态为 ``pending``：此时领班查询仍只按已生效门记录判定；
    调用 ``/api/backfills/{id}/apply`` 校验通过后才写入门记录并重判；
    校验失败则单子置为 ``rejected``，原判定不变。
    """

    door_code: str = Field(..., description="漏报事件所属门编码", examples=["D1"])
    action: Literal["open", "close"] = Field(..., description="漏报的动作")
    occurred_at: datetime = Field(..., description="漏报事件的**实际发生时刻**（必须填写过去时刻）")
    actor: Optional[str] = Field(None, max_length=64)
    note: Optional[str] = Field(None, max_length=500, description="补登原因，例如：当时对讲机故障漏报")


class ResetRequest(BaseModel):
    confirm: bool = Field(
        False,
        description="演示用：必须显式传 true 才会清空全部数据并重建初始拓扑。",
    )


class CartRouteInput(BaseModel):
    """一辆器材车的回库输入：起点厅 + 回库厅（各自库房）。"""

    cart_label: Optional[str] = Field(
        None, max_length=32,
        description="车辆标识，如“器材车1”；留空时按位置默认“器材车1/器材车2”。",
        examples=["器材车1"],
    )
    start_hall_code: str = Field(
        ..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$",
        description="该车当前所在的起点厅编码（须已通过 /api/halls 登记）",
        examples=["A"],
    )
    depot_hall_code: str = Field(
        ..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$",
        description="该车要返回的库房（回库厅）编码；到库即停",
        examples=["D"],
    )


class ReturnPlanCreate(BaseModel):
    """双车回库排程请求：输入两辆车各自的起点厅与回库厅。

    服务按**当前已入账门况**（已生效开关门记录回放得到的门状态）做联合
    状态 BFS，返回轮数最少且满足避让约束的逐轮方案；排不出时返回 409
    并在 details 中给出原因与诊断（每车独立通路、关闭的途经门等）。
    """

    cart1: CartRouteInput = Field(..., description="第一辆器材车：起点厅与回库厅")
    cart2: CartRouteInput = Field(..., description="第二辆器材车：起点厅与回库厅")
    note: Optional[str] = Field(None, max_length=500, description="备注（如车型、载重）")


class PlanConfirmRequest(BaseModel):
    """领班凭方案号确认下发时的可选信息。"""

    confirmed_by: Optional[str] = Field(
        None, max_length=64, description="确认下发的领班姓名/工号；留空记为“领班”",
        examples=["领班-王"],
    )
