# -*- coding: utf-8 -*-
"""Pydantic 数据模型：请求体验证 + 响应序列化。

所有 API 出入结构都在这里定义，与数据库模型解耦。
"""
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.wardrobe_goals import normalize_wardrobe_goal

# 阶段 3：穿着状态枚举（与前端 gStatus 既有 code 对齐，不另造枚举）
CLOTHING_STATUSES = ("ok", "wash", "off")


# ---------- 通用 ----------
class APIResponse(BaseModel):
    code: int = 0
    msg: str = "ok"
    data: Any = None


# ---------- 用户 ----------
class BodyInfo(BaseModel):
    shape: str = ""
    height_cm: int = 0
    weight_kg: int = 0
    shoulder_width: str = ""
    waist: str = ""
    hip: str = ""


class Preferences(BaseModel):
    color: int = 5
    style: int = 5
    comfort: int = 5
    occasion: int = 5
    fabric: int = 5


class UserRegisterRequest(BaseModel):
    nickname: str = Field(..., min_length=2, max_length=20)
    avatar: str = ""
    username: str | None = Field(default=None, max_length=32, description="登录账号，留空则用昵称")
    password: str = Field(..., min_length=6, max_length=64, description="登录密码，至少 6 位")


class UserLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=32)
    password: str = Field(..., min_length=1, max_length=64)


class UserResponse(BaseModel):
    user_id: str
    nickname: str
    avatar: str = ""
    city: str = ""
    gender: str = ""
    styles: list[str] = Field(default_factory=list)
    body: BodyInfo
    preferences: Preferences
    # 阶段 4：衣橱目标（balanced/capsule/commute/collect）。老记录无此字段时
    # 给默认值，前端不必为 null 再写一套兜底。
    wardrobe_goal: str = "balanced"

    @field_validator("wardrobe_goal")
    @classmethod
    def _goal_code(cls, v: str) -> str:
        return normalize_wardrobe_goal(v) or "balanced"


class UpdateBodyRequest(BaseModel):
    user_id: str
    body: BodyInfo


class PreferencesUpdate(BaseModel):
    """长期偏好（1-10），只传需要改的项。"""

    color: int | None = Field(default=None, ge=1, le=10)
    style: int | None = Field(default=None, ge=1, le=10)
    comfort: int | None = Field(default=None, ge=1, le=10)
    occasion: int | None = Field(default=None, ge=1, le=10)
    fabric: int | None = Field(default=None, ge=1, le=10)


class UserProfileUpdate(BaseModel):
    """资料更新：全部字段可选，只更新传入的字段。

    PUT /user/profile 的请求体。前端「编辑资料」弹窗提交这里。
    """

    user_id: str
    nickname: str | None = Field(default=None, min_length=2, max_length=20)
    avatar: str | None = None
    city: str | None = Field(default=None, max_length=20)
    gender: str | None = Field(default=None, max_length=10)
    styles: list[str] | None = None
    body: BodyInfo | None = None
    preferences: PreferencesUpdate | None = None
    # 阶段 4：衣橱目标。空串 / 未知值按「本次不改」处理，不硬 422。
    wardrobe_goal: str | None = None

    @field_validator("wardrobe_goal")
    @classmethod
    def _goal_update(cls, v: str | None) -> str | None:
        return normalize_wardrobe_goal(v) or None


# ---------- 衣物 ----------
def norm_clothing_status(v: Any) -> str | None:
    """穿着状态温和归一：未知/空值回落 ok，不硬 422。"""
    if v is None:
        return None
    text = str(v).strip().lower()
    if text in CLOTHING_STATUSES:
        return text
    alias = {"可穿": "ok", "清洗中": "wash", "暂不可穿": "off",
             "washing": "wash", "unavailable": "off"}
    return alias.get(str(v).strip(), "ok")


def norm_wear_count(v: Any) -> int | None:
    """穿着次数：非负整数；非法值回落 0，不硬 422。"""
    if v is None:
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return max(0, n)


def norm_last_worn(v: Any) -> str | None:
    """上次穿着日期：只接受 YYYY-MM-DD；非法值按未记录处理。"""
    if v is None:
        return None
    text = str(v).strip()
    if not text:
        return ""
    try:
        date.fromisoformat(text)
        return text
    except ValueError:
        return ""


class ClothingItemCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    category: str
    sub_category: str
    color: str = ""
    color_brightness: str = ""
    season: str = "四季"
    fit_snug: str = ""
    fit_silhouette: str = ""
    fabric: str = ""
    style: str = ""
    occasion: list[str] = Field(default_factory=list)
    warmth_level: int = 3
    formality_level: int = 3
    image_url: str = ""
    tags: list[str] = Field(default_factory=list)
    # 阶段 3：结构化穿着状态/频次（前端可继续双写 tags，后端以本字段为准）
    status: str = "ok"
    wear_count: int = 0
    last_worn: str = ""

    @field_validator("status")
    @classmethod
    def _status(cls, v):
        return norm_clothing_status(v) or "ok"

    @field_validator("wear_count")
    @classmethod
    def _wear(cls, v):
        return norm_wear_count(v) if v is not None else 0

    @field_validator("last_worn")
    @classmethod
    def _worn(cls, v):
        return norm_last_worn(v) or ""


class ClothingItemUpdate(BaseModel):
    name: str | None = None
    category: str | None = None
    sub_category: str | None = None
    color: str | None = None
    color_brightness: str | None = None
    season: str | None = None
    fit_snug: str | None = None
    fit_silhouette: str | None = None
    fabric: str | None = None
    style: str | None = None
    occasion: list[str] | None = None
    warmth_level: int | None = None
    formality_level: int | None = None
    image_url: str | None = None
    tags: list[str] | None = None
    status: str | None = None
    wear_count: int | None = None
    last_worn: str | None = None

    @field_validator("status")
    @classmethod
    def _status(cls, v):
        return norm_clothing_status(v)

    @field_validator("wear_count")
    @classmethod
    def _wear(cls, v):
        return norm_wear_count(v) if v is not None else None

    @field_validator("last_worn")
    @classmethod
    def _worn(cls, v):
        return norm_last_worn(v)


class ClothingItemResponse(ClothingItemCreate):
    item_id: str
    user_id: str
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class ClothingListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[ClothingItemResponse]


# ---------- 天气 ----------
class WeatherInfo(BaseModel):
    city: str
    # 允许为空：前端拿不到真实天气时不传天气，由后端按常用城市自行获取
    temp: float | None = None
    # 2026-11-30：最低/最高温必须独立进链路。只用代表温度会漏掉早晚温差，
    # 实测「代表 22.5℃ 但最低 12℃」时吊带+围巾穿过了全部过滤。
    # 缺省为 None：拿不到就不启用低温规则，不猜一个值误导穿搭。
    temp_min: float | None = None
    temp_max: float | None = None
    rain: str = "未知"
    # 降雨概率（0-100），来自天气接口，用于判断是否需要避雨鞋履
    rain_probability: float | None = None
    # 地域气候修正（灰度）：老前端可不传；后端会从同城天气缓存/城市纬度补齐。
    humidity: float | None = None
    wind_kmh: float | None = None
    apparent_temp: float | None = None
    latitude: float | None = None
    source: str = "mock"


# ---------- 对话 ----------
class TempPref(BaseModel):
    color: str = ""  # 亮色 / 暗色
    style: str = ""  # 基础款 / 设计款


class ChatSessionCreate(BaseModel):
    user_id: str
    occasion: str = ""
    weather: WeatherInfo | None = None
    temp_pref: TempPref | None = None
    # 推荐场景：home=首页今日穿搭（只受天气驱动、完全不带场合）；
    # chat/空=AI 对话推荐（场合 + 天气共同作用）。默认空保持旧行为。
    scene: str = ""


class ReasonPoint(BaseModel):
    type: str
    text: str
    rule_id: str


class OutfitSummary(BaseModel):
    item_id: str
    category: str
    name: str
    image_url: str = ""


class OutfitResponse(BaseModel):
    outfit_id: str
    items: list[OutfitSummary]
    score: float
    reason: dict[str, Any]
    is_diff: bool


class ChatMessagePayload(BaseModel):
    action: str
    payload: dict[str, Any] = Field(default_factory=dict)


class SessionBatchDelete(BaseModel):
    """批量删除历史对话：指定 session_ids，或 clear_all=true 清空当前用户全部。"""
    user_id: str
    session_ids: list[str] = Field(default_factory=list)
    clear_all: bool = False


class ChatMessageResponse(BaseModel):
    message_id: str
    role: str
    action: str
    content: str
    outfits: list[OutfitResponse] = Field(default_factory=list)
    remaining_count: int = 10
    constraints: dict[str, Any] | None = None


class ChatSessionResponse(BaseModel):
    session_id: str
    user_id: str
    status: str
    context: dict[str, Any]
    messages: list[dict[str, Any]]
    remaining_count: int
    created_at: datetime


# ---------- 反馈 ----------
class FeedbackSubmit(BaseModel):
    user_id: str
    session_id: str = ""
    outfit_id: str = ""
    rating: int = Field(..., ge=0, le=2)
    tags: list[str] = Field(default_factory=list)
    comment: str = ""
    # 动态画像用：被评价搭配的单品 id。前端能取到时带上；
    # 缺省时画像层跳过，五维标量逻辑照旧，兼容老前端。
    item_ids: list[str] = Field(default_factory=list)


# ---------- 购前评估 ----------
class TargetItem(BaseModel):
    """拟购单品。

    补齐 fabric/fit_snug/fit_silhouette/warmth_level/formality_level/season：
    硬过滤（暖度、季节、场合、三色）需要这些判断依据，缺字段时
    引擎只能拿默认值，规则会静默失效。
    """

    name: str
    category: str
    sub_category: str = ""
    color: str = ""
    style: str = ""
    occasion: list[str] = Field(default_factory=list)
    fabric: str = ""
    fit_snug: str = ""
    fit_silhouette: str = ""
    # 1 最薄 - 5 最厚；留空时按子品类推断，并在结果里标注来源
    warmth_level: int | None = None
    formality_level: int | None = None
    season: str = ""

    @field_validator("warmth_level", "formality_level")
    @classmethod
    def _level_range(cls, v: int | None) -> int | None:
        """2026-11-22 实测修正：旧实现零校验，warmth_level=9 直接进引擎，
        折算度数与 F014 判断全部失真。越界值视为「未填写」交回推断，
        而不是抛 422——图片识别降级时前端会传 0/null，硬拦会打挂。"""
        if v is None:
            return None
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 5:
            return None
        return v

    @field_validator("sub_category")
    @classmethod
    def _sub_len(cls, v: str) -> str:
        # 「不确定」（SUB_UNKNOWN 哨兵）原样放行：它是用户明确选择的
        # 「其他 / 不确定」，不是空值，不能被当成未填而触发伪精确推断。
        return (v or "").strip()[:40]


class PurchaseEvaluateRequest(BaseModel):
    user_id: str
    target_item: TargetItem
    # 评估所处的季节与气温：不传则按季节默认值估算，并如实标注来源
    season: str = ""
    temperature: float | None = None
    city: str = ""
    # 2026-12-02 阶段 1：用户主动填写的「仍值得买的理由」结构化标签
    # （特别喜欢 / 替换旧款 / 明确场景：婚礼·面试·旅行）。
    # R7 硬约束：仅回显展示，绝不进入 purchase_value.level 的计算，
    # 也不得作为 R4–R6 的输入，避免系统替用户判审美、或编造理由。
    user_reasons: list[str] = Field(default_factory=list)
    # 阶段 4：可只用于本次评估的衣橱目标；不传则跟随用户资料里的设置。
    # 只影响 category_saturation.pressure 的分档倍率，不改判重/R 规则。
    wardrobe_goal: str | None = None

    @field_validator("wardrobe_goal")
    @classmethod
    def _goal_override(cls, v: str | None) -> str | None:
        return normalize_wardrobe_goal(v) or None

    @field_validator("user_reasons")
    @classmethod
    def _reasons_sanitize(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for s in (v or []):
            text = str(s or "").strip()[:20]
            if text and text not in out:
                out.append(text)
            if len(out) >= 5:
                break
        return out

    @field_validator("temperature")
    @classmethod
    def _temp_range(cls, v: float | None) -> float | None:
        """气温合理性：穿搭评估的有效区间取 -40~45℃，已覆盖有人居住区
        的极端天气并留足余量。越界值视为「未填写」，回落到城市/季节估算
        并如实标注来源，不把 50℃ 这类明显误填当成实时/用户确认气温，
        也不硬抛 422 打挂图片识别降级链路。

        2026-11-23 修正：旧区间 -60~55℃ 与注释自相矛盾，50℃ 仍被
        原样采信（src=user），导致 F002/F015 在虚高气温下误杀厚单品。
        """
        if v is None:
            return None
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return None
        fv = float(v)
        return fv if -40.0 <= fv <= 45.0 else None
