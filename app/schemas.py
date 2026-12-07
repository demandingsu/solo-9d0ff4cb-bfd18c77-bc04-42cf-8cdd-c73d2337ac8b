"""请求/响应模型（Pydantic）。"""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field, StringConstraints, model_validator

CardNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]

MAX_LAYOUT_POINTS = 9
MAX_TRIAL_PUNCHES = 80


class SettingsIn(BaseModel):
    fork_point: int = Field(..., description="分岔点号", examples=[100])
    original_route: list[int] = Field(..., description="分岔后原线点号序列", examples=[[101, 102]])
    detour_route: list[int] = Field(..., description="分岔后绕行线点号序列", examples=[[111, 112, 111]])
    activation_time: int = Field(..., description="绕行启用时刻（整数秒）", examples=[36000])

    @model_validator(mode="after")
    def _layout_within_nine_points(self) -> "SettingsIn":
        distinct = {self.fork_point, *self.original_route, *self.detour_route}
        if len(distinct) > MAX_LAYOUT_POINTS:
            raise ValueError(
                f"分岔点与两条线路合计最多 {MAX_LAYOUT_POINTS} 个不同点位，"
                f"实际 {len(distinct)} 个：{sorted(distinct)}"
            )
        return self


class SettingsOut(SettingsIn):
    updated_at: str = Field(..., description="设置最后更新时间（UTC）")
    reconciliation_round_suspended: Optional[int] = Field(
        None, description="本次录入若改变分岔点/线路，被停用的布点核对轮次号；未停用为 null"
    )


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


# ---------------- 赛前布点核对（试走卡 / 轮次 / 现场抄号补报） ----------------


class TrialPunchIn(BaseModel):
    point: int = Field(..., description="读卡读到的打卡器编号（设备号）", examples=[101])
    time: Optional[int] = Field(None, description="打卡时刻（整数秒）；核对严格按卡内顺序，时间仅留档", examples=[35100])


class TrialCardIn(BaseModel):
    route: Literal["original", "detour"] = Field(..., description="试走线路：original=原线，detour=绕行线")
    round_no: Optional[int] = Field(None, description="轮次号；省略则提交到当前受理轮（当前轮已停用会自动开新一轮）")
    card_number: Optional[CardNumber] = Field(None, description="试走卡号（可选，仅留档）", examples=["TRIAL-O-01"])
    records: list[TrialPunchIn] = Field(
        ..., max_length=MAX_TRIAL_PUNCHES, description=f"试走卡打卡记录，按卡内顺序，每张最多 {MAX_TRIAL_PUNCHES} 笔"
    )


class TrialCardPayload(BaseModel):
    card_number: Optional[CardNumber] = Field(None, description="试走卡号（可选，仅留档）")
    records: list[TrialPunchIn] = Field(
        default_factory=list, max_length=MAX_TRIAL_PUNCHES, description=f"打卡记录，按卡内顺序，最多 {MAX_TRIAL_PUNCHES} 笔"
    )


class TrialWalkIn(BaseModel):
    """一次提交原线、绕行线各一张试走卡。"""

    round_no: Optional[int] = Field(None, description="轮次号；省略则提交到当前受理轮")
    original: TrialCardPayload = Field(..., description="原线试走卡")
    detour: TrialCardPayload = Field(..., description="绕行线试走卡")


class RoundCreateIn(BaseModel):
    note: Optional[str] = Field(None, max_length=200, description="新一轮备注")


class SiteReportIn(BaseModel):
    round_no: Optional[int] = Field(None, description="轮次号；省略则报给当前受理轮（新一轮受理后旧轮不收补报）")
    point: int = Field(..., description="点位号（赛务设计的分岔/线路点号）", examples=[101])
    device_number: int = Field(..., description="现场抄到的打卡器编号", examples=[102])
    reporter: Optional[str] = Field(None, max_length=64, description="抄号人/报送人")
    note: Optional[str] = Field(None, max_length=200, description="备注")
