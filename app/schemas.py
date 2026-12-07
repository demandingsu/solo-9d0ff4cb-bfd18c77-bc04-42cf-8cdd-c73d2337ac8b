"""请求/响应模型（Pydantic）。"""

from __future__ import annotations

from typing import Annotated, Optional

from pydantic import BaseModel, Field, StringConstraints

CardNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class SettingsIn(BaseModel):
    fork_point: int = Field(..., description="分岔点号", examples=[100])
    original_route: list[int] = Field(..., description="分岔后原线点号序列", examples=[[101, 102]])
    detour_route: list[int] = Field(..., description="分岔后绕行线点号序列", examples=[[111, 112, 111]])
    activation_time: int = Field(..., description="绕行启用时刻（整数秒）", examples=[36000])


class SettingsOut(SettingsIn):
    updated_at: str = Field(..., description="设置最后更新时间（UTC）")


class ActivationTimeIn(BaseModel):
    activation_time: int = Field(..., description="拟更正的绕行启用时刻（整数秒）", examples=[37000])


class Punch(BaseModel):
    point: int = Field(..., description="点号")
    time: int = Field(..., description="打卡时刻（整数秒）")


class CardIn(BaseModel):
    card_number: CardNumber = Field(..., description="卡号", examples=["A001"])
    records: list[Punch] = Field(default_factory=list, max_length=100000, description="打卡记录，按卡内顺序")


class CertificateOut(BaseModel):
    cert_no: str = Field(..., description="证号")
    card_number: str = Field(..., description="卡号")
    route_taken: str = Field(..., description="发证时按哪条线验卡：original / detour")
    fork_time: int = Field(..., description="过岔时刻（整数秒）")
    activation_time_used: int = Field(..., description="发证生效时的启用时刻")
    issued_at: str = Field(..., description="发证时间（UTC）")


class CardAccepted(BaseModel):
    created: bool = Field(..., description="true=新发证；false=原卡重试返回原证")
    certificate: CertificateOut


class ValidRangeOut(BaseModel):
    feasible: bool = Field(..., description="是否存在让全部完赛证继续有效的启用时刻")
    lower: Optional[int] = Field(..., description="启用时刻下界（含），null 表示无下界")
    upper: Optional[int] = Field(..., description="启用时刻上界（含），null 表示无上界")
    lower_cert_nos: list[str] = Field(..., description="限制下界的证号")
    upper_cert_nos: list[str] = Field(..., description="限制上界的证号")
    certificate_count: int = Field(..., description="已发出完赛证数量")
    broken_cert_nos: list[str] = Field(..., description="任何启用时刻都无法继续有效的证号（正常应为空）")
