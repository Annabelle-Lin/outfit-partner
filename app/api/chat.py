# -*- coding: utf-8 -*-
"""对话穿搭 Agent 模块（计划书 13.4，核心）。

POST /chat/session                创建对话会话
POST /chat/{session_id}/message   发送消息
GET  /chat/{session_id}           获取会话状态
POST /chat/{session_id}/end       结束会话
"""
import copy
import hashlib
import json
import os
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import null as sql_null
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import config, schemas, security, utils, recommend_cache
from app.agent import climate
from app.agent.engine import RecommendContext, outfit_core_signature
from app.api.weather import (_fetch_weather, _fetch_forecast, forecast_summary,
                             cached_weather, _CITY_COORDS, _geocode_city)
from app.agent.kb import KnowledgeIndex
from app.agent.llm import (ask, classify_intent, check_domain, classify, weather_reply,
                           reply as llm_reply, trend as llm_trend, normalize_answer_text)
from app.api import ok
from app.db import (ChatMessage, ChatSession, ClothingItem, FashionInspo,
                    OutfitRecord, User, get_db)

router = APIRouter()

# ---------- 推荐缓存键（P0.5 起缓存落 SQLite 共享，见 recommend_cache.py） ----------
# 这里只构造两种语义隔离的 key：首页只缓存最干净的首屏请求（scene=home、
# 无临时偏好、无已展示/否定记录、constraints 除 scene/climate 外无业务键）；
# 对话 key 覆盖全部会话状态，但文案按本轮输入重生成。
_RECOMMEND_REPLY_TIMEOUT = 8.0


def _home_cache_key(user_id: str, items: list[ClothingItem], session: ChatSession,
                    user: User, profile: dict, temp_pref: dict) -> tuple | None:
    """构造首页推荐缓存键；不满足纯净条件时返回 None（不缓存）。"""
    cons = session.constraints or {}
    # 气候快照是灰度期的天气派生数据，不是会话业务状态；允许它存在，
    # 但必须作为 key 的一部分，否则同城不同湿度/风速会串缓存。
    if set(cons) - {"scene", "climate"}:
        return None
    if session.shown_outfit_ids or cons.get("rejected_cores"):
        return None
    if temp_pref:
        return None
    wardrobe = "|".join(
        f"{i.item_id}:{getattr(i, 'updated_at', '')}"
        for i in sorted(items, key=lambda x: x.item_id)
    )
    long_term_prefs = {
        "color": user.pref_color, "style": user.pref_style,
        "comfort": user.pref_comfort, "occasion": user.pref_occasion,
        "fabric": user.pref_fabric,
    }
    return (
        user_id,
        hashlib.md5(wardrobe.encode("utf-8")).hexdigest(),
        session.weather_temp,
        getattr(session, "weather_temp_min", None),
        getattr(session, "weather_temp_max", None),
        session.weather_rain,
        getattr(session, "weather_rain_prob", None),
        session.weather_city,
        json.dumps(cons.get("climate") or {}, sort_keys=True, ensure_ascii=False, default=str),
        user.body_shape or "",
        getattr(user, "wardrobe_goal", "") or "",
        json.dumps(profile, sort_keys=True, ensure_ascii=False, default=str),
        json.dumps(long_term_prefs, sort_keys=True, ensure_ascii=False, default=str),
    )


def _dialogue_cache_key(session: ChatSession, items: list[ClothingItem], user: User,
                        profile: dict, profile_source: str, temp_pref: dict) -> tuple | None:
    """AI 对话推荐缓存键（2026-12-03）。

    与首页不同，对话是「有状态」的：shown/rejected/temp_pref/occasion/travel/
    locked_outfit 等都会改变引擎结果，因此全部纳入 key；user_id 与衣橱摘要
    保证不跨用户串缓存。

    故意不纳入 user_text / history：**文案不缓存**，命中时仍按本轮输入重新
    生成（见 _run_recommend 的 content is None 分支）。这样多人同时问同一句
    能共享 2.75s 的引擎结果，又不会把 A 的文案答给 B。
    """
    cons = session.constraints or {}
    if cons.get("scene") == "home":
        return None  # 首页走 _home_cache_key，两条语义隔离
    wardrobe = "|".join(
        f"{i.item_id}:{getattr(i, 'updated_at', '')}"
        for i in sorted(items, key=lambda x: x.item_id)
    )
    long_term_prefs = {
        "color": user.pref_color, "style": user.pref_style,
        "comfort": user.pref_comfort, "occasion": user.pref_occasion,
        "fabric": user.pref_fabric,
    }
    return (
        "__dialogue__",                     # 哨兵：任何真实 user_id 都不会撞上
        session.user_id,
        hashlib.md5(wardrobe.encode("utf-8")).hexdigest(),
        session.occasion or "",
        session.weather_temp,
        getattr(session, "weather_temp_min", None),
        getattr(session, "weather_temp_max", None),
        session.weather_rain,
        getattr(session, "weather_rain_prob", None),
        session.weather_city,
        json.dumps(temp_pref or {}, sort_keys=True, ensure_ascii=False, default=str),
        # 引擎只把 shown 当集合用（set(shown_outfit_ids)），排序保证语义相同
        "|".join(sorted(session.shown_outfit_ids or [])),
        json.dumps(cons, sort_keys=True, ensure_ascii=False, default=str),
        user.body_shape or "",
        getattr(user, "wardrobe_goal", "") or "",
        json.dumps(profile, sort_keys=True, ensure_ascii=False, default=str),
        json.dumps(long_term_prefs, sort_keys=True, ensure_ascii=False, default=str),
        profile_source or "",
    )


def _home_cache_get(key: tuple) -> tuple[list, str] | None:
    """P0.5：改走跨进程 SQLite 共享缓存；命中即为深拷贝（JSON 反序列化），
    调用方可安全改写 outfit_id/理由而不污染缓存原件。"""
    return recommend_cache.get(key)


def _home_cache_put(key: tuple, outfits: list, content: str) -> None:
    """P0.5：写入共享缓存。"""
    recommend_cache.put(key, outfits, content)


def _message_outfits(m: ChatMessage) -> list:
    """还原消息里的完整方案快照，供历史会话回放。

    chat_messages.outfits 只存 outfit_id 字符串数组；完整对象在
    payload["outfits"]（以及 outfit_records 快照表）。前端渲染卡片需要
    items / reason / outfit_id，直接把 id 数组传过去只能渲染出空壳。
    """
    ids = m.outfits or []
    if not ids:
        return []
    if isinstance(ids[0], dict):  # 兼容历史上直接存对象的数据
        return ids
    full: list = []
    try:
        p = m.payload or {}
        if isinstance(p, dict):
            cand = p.get("outfits")
            if isinstance(cand, list) and cand and isinstance(cand[0], dict):
                full = cand
    except Exception:
        pass
    if not full:
        return [{"outfit_id": str(x)} for x in ids]
    by_id = {str(o.get("outfit_id")): o for o in full if isinstance(o, dict)}
    return [by_id.get(str(x), {"outfit_id": str(x)}) for x in ids]


# 按钮型操作（首轮推荐、换一批等）没有自由文本输入，早期版本落库时
# content 直接写成了空串，历史回放里右侧气泡一片空白，用户看不到自己
# 当时点了什么。展示层统一按 action 兜底一句人话；不改变 text_now 的
# 意图识别口径，避免影响推荐/澄清逻辑。
_USER_ACTION_LABELS = {
    "recommend": "给我推荐一套穿搭",
    "reject": "换一批",
    "lock": "锁定这套",
    "augment": "加一件配饰",
    "refine": "换掉这件",
    "compare": "对比一下",
    "weather": "今天天气怎么样",
    "trend": "最近流行什么",
}


def _user_display_content(m: ChatMessage) -> str:
    """用户气泡的展示文案：原话优先，缺失时按 action / display_text 兜底。"""
    text = (m.content or "").strip()
    if text:
        return text
    if m.role != "user":
        return ""
    payload = m.payload
    if isinstance(payload, dict):
        shown = (payload.get("display_text") or "").strip()
        if shown:
            return shown
    return _USER_ACTION_LABELS.get((m.action or "").strip(), "发起了一次操作")


def _session_to_response(session: ChatSession) -> dict:
    return {
        "session_id": session.session_id,
        "user_id": session.user_id,
        "status": session.status,
        "context": {
            "occasion": session.occasion,
            "weather": {
                "city": session.weather_city,
                "temp": session.weather_temp,
                "rain": session.weather_rain,
            },
            "temp_pref": {
                "color": session.temp_pref_color,
                "style": session.temp_pref_style,
            },
            "constraints": session.constraints,
            "shown_outfit_ids": session.shown_outfit_ids,
        },
        "messages": [
            {
                "role": m.role,
                "action": m.action,
                "content": _user_display_content(m),
                "outfits": _message_outfits(m),
                "images": (m.payload or {}).get("images", []) if m.action == "trend" else [],
                "timestamp": m.created_at.isoformat(),
            }
            for m in session.messages
        ],
        "remaining_count": session.remaining_count,
        "created_at": session.created_at.isoformat(),
    }


def _session_brief(s: ChatSession) -> dict:
    """列表用轻量 DTO：不返回 messages 全文，避免 20 条会话把响应拉爆。"""
    last = s.messages[-1] if s.messages else None
    return {
        "session_id": s.session_id,
        "status": s.status,
        "occasion": s.occasion,
        "weather": {"city": s.weather_city, "temp": s.weather_temp, "rain": s.weather_rain},
        "remaining_count": s.remaining_count,
        "message_count": len(s.messages),
        "last_message": (_user_display_content(last)[:60] if last else ""),
        "last_role": (last.role if last else ""),
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def _recent_history(db: Session, session_id: str, turns: int | None = None,
                    exclude_message_id: str | None = None) -> list[dict]:
    """取最近若干轮对话（纯文本），供大模型延续语境。

    exclude_message_id 用于排除本轮刚落库的用户消息，避免同一句被重复带入。
    """
    turns = max(1, int(turns or config.LLM_HISTORY_TURNS))
    rows = (db.query(ChatMessage)
              .filter(ChatMessage.session_id == session_id)
              .order_by(ChatMessage.created_at.desc(), ChatMessage.message_id.desc())
              .limit(turns * 2 + 4)
              .all())
    out: list[dict] = []
    for m in reversed(rows):
        if exclude_message_id and m.message_id == exclude_message_id:
            continue
        txt = (m.content or "").strip()
        if not txt:
            continue
        out.append({"role": m.role, "content": txt})
    return out[-(turns * 2):]


# ---------- 2.2 主动澄清 ----------
_OCCASION_WORDS = ("通勤", "上班", "职场", "约会", "面试", "婚礼", "出差", "聚会",
                   "运动", "健身", "正式", "休闲", "度假", "逛街", "见家长",
                   "旅游", "旅行", "出游")
_CATEGORY_WORDS = ("上装", "下装", "外套", "连衣裙", "鞋", "配饰", "衬衫", "T恤",
                   "毛衣", "针织", "裤", "裙", "风衣", "大衣", "西装", "卫衣")
_COLOR_WORDS = ("黑", "白", "灰", "红", "蓝", "绿", "黄", "棕", "米", "粉", "紫", "卡其", "藏青")


_WEATHER_WORDS = ("度", "℃", "°", "冷", "热", "凉", "下雨", "雨", "晴", "雪", "暖和")

# 氛围模糊词：用户给的是跨维度的氛围描述，无法直接落位到颜色/材质/款式中的
# 任一单一维度。命中后应反问「你想的是哪种」，而不是硬猜成某个临时偏好。
# 例：「温柔」可能是颜色浅、材质柔、或换成裙子/外套 —— 三者的推荐方向完全不同。
_VIBE_WORDS = ("温柔", "柔和", "清爽", "可爱", "知性", "舒服", "慵懒", "文艺", "淑女", "仙气")


def _detect_vibe(text: str) -> str | None:
    """从文本里抽出氛围模糊词；命中返回该词，否则 None。"""
    t = (text or "").strip()
    return next((w for w in _VIBE_WORDS if w in t), None)


def _has_explicit_dimension(text: str) -> bool:
    """判断这句话里是否已经给了可落位的明确维度（颜色/品类/场合/温度）。

    有明确维度时，「温柔」就不再是唯一模糊点，不追问，避免啰嗦。
    """
    t = (text or "").strip()
    return bool(
        any(w in t for w in _COLOR_WORDS)
        or any(w in t for w in _CATEGORY_WORDS)
        or any(w in t for w in _OCCASION_WORDS)
        or any(w in t for w in _WEATHER_WORDS)
    )


def _occasion_confirmed(session: ChatSession) -> bool:
    """场合是否是「用户明确提供过」的。

    首页预览会往 session 里写默认场合（「日常」/旧版「通勤」），那是系统预设，
    不是用户说的。因此绝不能拿 session.occasion 是否有值来判断该不该反问——
    唯一可信的依据是这个由用户回答/自带场合词时才写入的标记。
    """
    return bool((session.constraints or {}).get("occasion_confirmed"))


def _clarify_needs(text: str, session: ChatSession) -> list[str]:
    """2.2 判断这次【对话推荐】前该不该先反问，并说明缺什么。

    场合：唯一标准是「用户有没有提供过场合信息」——
      · 用户在本对话里回答过场合 → occasion_confirmed=True，不再问；
      · 这句话自带场合词 → 交给回收段落位，不用问；
      · 除此之外一律反问，包括：会话残留首页预设场合、已经展示过方案、
        文本很长但通篇没提场合。系统绝不替用户凭空定场合。

    温度：保持原逻辑，天气未知且本句没给温度/城市时反问。
    首页预览走 payload.preview，不进本函数。
    """
    t = (text or "").strip()
    needs: list[str] = []
    if not _occasion_confirmed(session) and not any(w in t for w in _OCCASION_WORDS):
        needs.append("occasion")
    if session.weather_temp is None and not any(w in t for w in _WEATHER_WORDS):
        needs.append("weather")
    return needs


def _should_clarify(text: str, session: ChatSession) -> bool:
    return bool(_clarify_needs(text, session))


def _match_occasion(text: str) -> str | None:
    """从用户回答里抽出场合词（澄清选项即来自 _OCCASION_WORDS）。

    用户在澄清卡点「聚会」「休闲」后，前端把选项文字当作普通消息发来，
    必须把场合写回 session，否则下一轮又判缺场合、无限反问。
    """
    t = (text or "").strip()
    return next((w for w in _OCCASION_WORDS if w in t), None)


def _match_temperature(text: str) -> float | None:
    """从「18-25℃」「22度」这类回答里抽出可用于推荐的体感温度。"""
    import re
    t = (text or "").strip()
    # 区间优先，如 18-25℃ 取中值；否则单值正则会先抢走末尾的 25℃
    m = re.search(r"(\d+)\s*[-~到至]\s*(\d+)\s*(?:℃|°C|度)", t)
    if m:
        return (int(m.group(1)) + int(m.group(2))) / 2
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*(?:℃|°C|度)", t)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _clarify_response(session: ChatSession, needs: list[str] | None = None) -> dict:
    needs = needs or ["occasion", "weather"]
    options: dict = {}
    parts: list[str] = []
    if "occasion" in needs:
        options["occasion"] = ["通勤", "约会", "出差", "面试", "休闲", "聚会", "旅游"]
        parts.append("今天是什么场合")
    if "weather" in needs:
        options["temperature"] = ["10℃以下", "10-18℃", "18-25℃", "25℃以上"]
        options["weather_hint"] = "也可以直接说城市，我来取实时温度"
        parts.append("大概多少度或哪个城市")
    question = "想给你搭得准一点，先确认：" + "；".join(parts) + "？"
    # 记住这轮在等澄清：下一句即使不是枚举词（如「看演唱会」「朋友生日宴」），
    # 也要当作回答落位，否则选项没覆盖的场景会无限反问。
    _set_constraint(session, "clarify_pending", {"missing": needs})
    return {
        "message_id": utils.gen_id("m"),
        "role": "agent",
        "action": "clarify",
        "content": question,
        "outfits": [],
        "remaining_count": session.remaining_count,
        "clarify": {
            "missing": needs,
            "question": question,
            "options": options,
        },
    }


def _is_business_trip(occasion: str | None) -> bool:
    """出差是出行场合，但不能用当前城市天气硬套——必须问目的地。"""
    return "出差" in (occasion or "")


def _local_city_of(session: ChatSession, user) -> str:
    """用户资料城市优先，其次会话天气城市（首页预览已带本地天气）。"""
    return ((getattr(user, "city", "") or getattr(session, "weather_city", "") or "").strip())


def _is_local_destination_answer(text: str, session: ChatSession, user) -> bool:
    """「就本地出差 / 不去外地 / 直接说本地城市」= 不出城，按本地天气继续。

    只对出差生效：旅游问「去哪玩」时答本地不符合语义，保持原旅游链路不动。
    """
    if not _is_business_trip(session.occasion):
        return False
    t = (text or "").strip()
    if any(w in t for w in ("本地", "本市", "同城", "不去外地", "没去外地",
                            "不出城", "没出城", "就在本地", "就本地")):
        return True
    city = _extract_dest_city(t)
    local = _local_city_of(session, user)
    return bool(city and local and city == local)


def _finish_local_destination(session: ChatSession, user) -> None:
    """本地出差收口：清掉等待态，保持出差场合，沿用本地天气。"""
    local = _local_city_of(session, user) or "本地"
    if local != "本地":
        session.weather_city = local
    _set_constraint(session, "travel_pending", False)
    _set_constraint(session, "destination_pending", False)
    _set_constraint(session, "destination_confirmed", True)
    _set_constraint(session, "destination", local)
    _set_constraint(session, "destination_is_local", True)
    _set_constraint(session, "occasion_confirmed", True)
    _pop_constraint(session, "waiting_slots")
    _pop_constraint(session, "clarify_pending")


def _travel_clarify_response(session: ChatSession, text: str = "",
                             occasion: str = "旅游") -> dict:
    """出行场景缺目的地时反问；出差/旅游共用等待态，但问法按场合区分。"""
    days = _extract_travel_days(text)
    _set_constraint(session, "travel_pending", True)
    _set_constraint(session, "travel_days", days)
    _set_constraint(session, "waiting_slots", ["destination"])
    _set_constraint(session, "destination_pending", True)
    _set_constraint(session, "destination_confirmed", False)
    if _is_business_trip(occasion):
        question = ("你要去哪里出差呀？告诉我城市名（比如 北京、上海），我按当地天气给你搭配；"
                    "如果就在本地，直接说「本地出差」。")
    else:
        question = "你要去哪个城市玩？告诉我城市名（比如 厦门、北京），我按当地未来几天的天气给你搭配。"
    return {
        "message_id": utils.gen_id("m"),
        "role": "agent",
        "action": "clarify",
        "content": question,
        "outfits": [],
        "remaining_count": session.remaining_count,
        "clarify": {
            "missing": ["destination"],
            "question": question,
            "slots": ["destination"],
            "options": {"cities": ["厦门", "北京", "上海", "成都", "哈尔滨", "昆明", "三亚", "西安"]},
        },
    }


# ---------- 2.2b 氛围澄清 ----------
def _set_constraint(session: ChatSession, key: str, value) -> None:
    """写会话约束。JSON 字段无 MutableDict，原地改 dict 不会触发 SQLAlchemy
    变更跟踪、commit 会静默丢字段（vibe_pending / travel_pending 都因此丢失，
    导致澄清回收失效、旅游死循环）。

    两道保险：① 读副本 → 改 → 整体赋值；② flag_modified 显式标脏，避免
    别处先原地改过同一个 dict（原始值快照被污染）时仍判断不出变化。
    """
    d = dict(session.constraints or {})
    d[key] = value
    session.constraints = d
    flag_modified(session, "constraints")


def _pop_constraint(session: ChatSession, key: str) -> None:
    d = dict(session.constraints or {})
    d.pop(key, None)
    session.constraints = d
    flag_modified(session, "constraints")


def _climate_snapshot(weather: dict | None, city: str = "") -> dict | None:
    """把天气回包压成气候快照（灰度关闭时恒为 None，不写入会话）。

    老前端的 payload 只有温度；湿度/风速/体感从后端同城天气缓存补齐，
    缓存没有再用城市纬度兜底。全程不打外网，避免为补参数拖慢推荐。
    """
    if not climate.CLIMATE_MODIFIER:
        return None
    city = str(city or "").strip()
    if not city:
        return None
    data = dict(weather) if isinstance(weather, dict) else {}
    cached = cached_weather(city) or {}
    for key in ("humidity", "wind_kmh", "apparent_temp", "latitude"):
        if data.get(key) is None and cached.get(key) is not None:
            data[key] = cached[key]
    coords = _CITY_COORDS.get(city)
    latitude = data.get("latitude")
    if latitude is None and coords:
        latitude = coords[0]
    snap = climate.snapshot_from_weather(data, city=city, latitude=latitude)
    # 空 delta 也要保留快照：纬度本身就是气候输入（哈尔滨 -20℃ 靠它触发告警）。
    return snap


def _remember_climate(session: ChatSession, weather: dict | None, city: str = "") -> None:
    """气候快照随会话落库；无有效天气时不写，保持旧会话结构不变。"""
    snap = _climate_snapshot(weather, city or session.weather_city)
    if snap is not None:
        _set_constraint(session, "climate", snap)


def _append_shown_outfits(session: ChatSession, outfit_ids: list[str]) -> None:
    """记录已展示方案。同 constraints：JSON 列表原地 extend 会污染原始值快照，
    再整体赋回去重列表时 SQLAlchemy 可能判定相等、更新静默丢失（实测 shown
    一直停在 ['o1']）。统一「复制 → 追加 → 去重 → 整体赋值 → 显式标脏」。
    """
    shown = list(session.shown_outfit_ids or [])
    shown.extend(outfit_ids)
    session.shown_outfit_ids = list(dict.fromkeys(shown))
    flag_modified(session, "shown_outfit_ids")


# 用户给了「温柔/柔和」这类跨维度氛围词，无法确定他是要颜色浅、材质柔还是换款式，
# 反问落位，而不是硬猜成某个临时偏好（硬猜方向常错：温柔≠设计款）。
_VIBE_OPTIONS = ["颜色浅一点", "材质柔和一点", "款式换柔和些（如裙子/外套）", "都行，按整体氛围来"]


def _vibe_clarify_response(session: ChatSession, vibe_word: str) -> dict:
    question = (f"你说的「{vibe_word}」我更想先问清楚一点：你更偏向哪种方向？"
                f"这样我能搭得更贴你的意思。")
    return {
        "message_id": utils.gen_id("m"),
        "role": "agent",
        "action": "clarify",
        "content": question,
        "outfits": [],
        "remaining_count": session.remaining_count,
        "clarify": {
            "missing": ["vibe"],
            "vibe_word": vibe_word,
            "question": question,
            "options": {"vibe": _VIBE_OPTIONS},
        },
    }


def _apply_vibe_answer(session: ChatSession, text: str) -> str | None:
    """把用户对氛围追问的回答映射到临时偏好/约束；返回命中的落位方向，未命中 None。

    - 颜色浅一点    -> temp_pref_color = 亮色（现成槽位，立即生效）
    - 材质柔和一点  -> constraints.vibe_note（带进 LLM 上下文，引擎无面料偏好槽位）
    - 款式换柔和些  -> constraints.vibe_note（同上）
    - 都行          -> 不落位，返回 "overall"，把「温柔」留给 LLM 自由发挥
    """
    t = (text or "").strip()
    if any(w in t for w in ("颜色", "浅", "亮", "色")):
        session.temp_pref_color = "亮色"
        return "颜色浅一点"
    if any(w in t for w in ("材质", "面料", "料子")):
        _set_constraint(session, "vibe_note", "材质要柔和（棉、麻、丝、针织等亲肤面料优先）")
        return "材质柔和一点"
    if any(w in t for w in ("款式", "裙子", "裙", "外套", "大衣", "换")):
        _set_constraint(session, "vibe_note", "往柔和款式方向改（如裙子、开衫、垂坠感单品）")
        return "款式换柔和些"
    if any(w in t for w in ("都行", "整体", "氛围", "随便", "都行", "随意")):
        return "overall"
    return None


# ---------- 2.4 反事实对比 ----------
def _pick_base_outfit(db: Session, session: ChatSession) -> dict | None:
    """取本会话最近一套方案，作为对比基准。"""
    rows = (db.query(ChatMessage)
              .filter(ChatMessage.session_id == session.session_id,
                      ChatMessage.role == "agent")
              .order_by(ChatMessage.created_at.desc(), ChatMessage.message_id.desc())
              .limit(10)
              .all())
    for m in rows:
        outfits = m.outfits or []
        if outfits:
            return outfits[0]
    return None


def _outfit_score(outfit: dict) -> float:
    for k in ("score", "total_score"):
        v = outfit.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return 0.0


def _compare_summary(before: dict, after: dict) -> dict:
    """把两套方案压成可对比的字段，附分数变化。"""
    def _items(o):
        return [{
            "item_id": it.get("item_id", ""),
            "name": it.get("name", ""),
            "color": it.get("color", ""),
            "category": it.get("category", ""),
        } for it in (o.get("items") or [])]

    b_items, a_items = _items(before), _items(after)
    b_ids = {x["item_id"] for x in b_items}
    a_ids = {x["item_id"] for x in a_items}
    return {
        "before": {"score": _outfit_score(before), "items": b_items},
        "after": {"score": _outfit_score(after), "items": a_items},
        "score_delta": round(_outfit_score(after) - _outfit_score(before), 2),
        "added": [x for x in a_items if x["item_id"] not in b_ids],
        "removed": [x for x in b_items if x["item_id"] not in a_ids],
    }


# ---------- 2.4 反事实对比：解析「换成黑色」「把长裤换掉」这类诉求 ----------
_CATEGORY_ALIAS = (
    ("连衣裙", "连衣裙"), ("裙", "下装"), ("裤", "下装"), ("鞋", "鞋"),
    ("风衣", "外套"), ("大衣", "外套"), ("外套", "外套"), ("夹克", "外套"),
    ("衬衫", "上装"), ("T恤", "上装"), ("毛衣", "上装"), ("针织", "上装"),
    ("卫衣", "上装"), ("西装", "上装"), ("上衣", "上装"),
)


def _extract_color(text: str) -> str | None:
    for c in _COLOR_WORDS:
        if c in (text or ""):
            return c
    return None


def _extract_category(text: str) -> str | None:
    for word, cat in _CATEGORY_ALIAS:
        if word in (text or ""):
            return cat
    return None


def _as_engine_outfit(outfit: dict) -> dict:
    """引擎打分要求 items/colors/categories/sub_categories 齐全，
    对比时临时拼的方案只有 items，缺派生字段会让 _score 抛 KeyError。
    """
    items = [dict(x) for x in (outfit.get("items") or [])]
    return {
        "items": items,
        "colors": [it.get("color", "") for it in items if it.get("color")],
        "categories": {it.get("category") for it in items if it.get("category")},
        "sub_categories": {it.get("sub_category") for it in items if it.get("sub_category")},
        "fingerprint": outfit.get("fingerprint") or outfit.get("outfit_id") or "",
        "score": outfit.get("score"),
        "reason": outfit.get("reason"),
    }


def _score_outfit(engine, outfit: dict, ctx) -> float | None:
    """尽量复用引擎自己的打分函数；签名不匹配就返回 None，绝不编一个分。"""
    if engine is None:
        return None
    payload = _as_engine_outfit(outfit)
    for name in ("score_outfit", "_score_outfit", "_score"):
        fn = getattr(engine, name, None)
        if not callable(fn):
            continue
        try:
            r = fn(payload, ctx)
        except Exception:
            continue
        if isinstance(r, tuple) and r and isinstance(r[0], (int, float)):
            return float(r[0])
        if isinstance(r, (int, float)):
            return float(r)
        if isinstance(r, dict) and isinstance(r.get("score"), (int, float)):
            return float(r["score"])
    return None


def _get_engine(request):
    eng = getattr(getattr(request, "app", None), "state", None)
    eng = getattr(eng, "engine", None) if eng is not None else None
    if eng is not None:
        return eng
    try:
        from app.agent.engine import RecommendEngine, RuleRepository
        from app import config as _cfg
        return RecommendEngine(repo=RuleRepository(_cfg.RULES_DIR))
    except Exception:
        return None


def _clone_outfit(outfit: dict) -> dict:
    return {
        "items": [dict(x) for x in (outfit.get("items") or [])],
        "score": outfit.get("score"),
        "reason": outfit.get("reason"),
    }


def _run_compare(db: Session, request: Request, session: ChatSession, user: User,
                 payload: dict) -> dict:
    """2.4 反事实对比：拿本会话最近一套方案，替换指定品类/颜色后重算分数。"""
    base = _load_base_outfit(db, session, 1)
    if not base:
        return {
            "action": "compare",
            "content": "还没有可以对比的方案，先让我给你推荐一套吧。",
            "compare": None,
        }

    text = payload.get("text", "") or ""
    color = _extract_color(text)
    category = _extract_category(text)

    wardrobe = _item_dicts(db, session.user_id)
    base_items = base.get("items") or []
    base_cats = {it.get("category") for it in base_items}

    # 没有明确品类时，优先对比「外套」，否则取方案里第一个可替换品类
    if not category:
        category = "外套" if "外套" in base_cats else (next(iter(base_cats), None))

    candidates = [
        w for w in wardrobe
        if w.get("category") == category
        and (color is None or color in (w.get("color") or ""))
        and w.get("item_id") not in {it.get("item_id") for it in base_items}
    ]

    if not candidates:
        hint = "%s%s" % (color or "", category or "")
        return {
            "action": "compare",
            "content": ("衣橱里没有可替换的%s，所以这组对比暂时做不出来。" % hint)
                       + "可以先加一件再看差异，或者换个颜色/品类试试。",
            "compare": None,
        }

    # 取暖度最接近的一件，减少「换了但完全不适应天气」的噪声
    ctx = _make_ctx(session, user)
    engine = _get_engine(request)

    before_score = _score_outfit(engine, _clone_outfit(base), ctx)
    if before_score is None:
        before_score = _outfit_score(base)

    results = []
    for cand in candidates[:3]:
        after = _clone_outfit(base)
        replaced = False
        # 必须保留候选单品的完整属性（warmth_level/sub_category/style/fabric…），
        # 只留 4 个字段会让评分函数取不到保暖度，分数直接变成 None。
        full = dict(cand)
        for idx, it in enumerate(after["items"]):
            if it.get("category") == category:
                after["items"][idx] = full
                replaced = True
                break
        if not replaced:
            after["items"].append(full)
        sc = _score_outfit(engine, after, ctx)
        if sc is None:
            # 拿不到真实分就只报单品差异，score 置空，不编数
            results.append({"candidate": cand, "score": None, "delta": None, "outfit": after})
        else:
            results.append({
                "candidate": cand, "score": round(sc, 2),
                "delta": round(sc - before_score, 2), "outfit": after,
            })

    scored = [r for r in results if r["score"] is not None]
    best = max(scored, key=lambda r: r["delta"]) if scored else results[0]

    summary = _compare_summary(_clone_outfit(base), best["outfit"])
    summary["before"]["score"] = round(before_score, 2) if before_score is not None else None
    summary["after"]["score"] = best["score"]
    summary["score_delta"] = best["delta"]
    summary["options"] = [{
        "item_id": r["candidate"]["item_id"],
        "name": r["candidate"]["name"],
        "color": r["candidate"]["color"],
        "score": r["score"],
        "delta": r["delta"],
    } for r in results]

    if best["delta"] is not None:
        trend = "更高" if best["delta"] > 0 else ("更低" if best["delta"] < 0 else "持平")
        content = ("把%s换成「%s%s」后，这套的匹配分%s %.2f（%.2f → %.2f）。"
                   % (category or "单品", best["candidate"]["color"],
                      best["candidate"]["name"], trend, abs(best["delta"]),
                      before_score, best["score"]))
    else:
        content = ("把%s换成「%s%s」后，单品组合已重新计算；"
                   "当前环境没拿到评分数值，只给出单品差异。"
                   % (category or "单品", best["candidate"]["color"],
                      best["candidate"]["name"]))

    return {"action": "compare", "content": content, "compare": summary,
            "outfits": [best["outfit"]]}


def _quota_cost(action: str) -> int:
    """动作 -> 额度成本（1.3 语义显式化，统一读配置）。

    额度总开关关闭时恒为 0：同一会话无限对话，拦截与扣减自然失效。
    """
    if not config.CHAT_QUOTA_ENABLED:
        return 0
    if action == "recommend":
        return config.CHAT_COST_RECOMMEND
    if action == "reject":
        return config.CHAT_COST_REJECT
    if action == "knowledge":
        return config.CHAT_COST_KNOWLEDGE
    return 0


_KNOWLEDGE_HEADS = (
    "为什么", "为什么", "怎么", "怎样", "如何", "什么", "哪些", "哪种", "哪个",
    "是不是", "是否", "要不要", "该不该", "适不适合", "有什么区别", "区别",
    "原则", "技巧", "讲究", "注意什么",
)
# 要「可照着穿的方案」的强信号。这类问法必须判 recommend 出卡片，
# 不能被问号/「什么」截成知识问答（知识问答只有文字+文献，没有卡片）。
# 含前端 _looksLikeKnowledgeQuestion 的全部推荐词，两边口径一致。
_RECOMMEND_WORDS = (
    "推荐", "搭一套", "搭配一下", "帮我搭", "来一套", "换一批", "配一套",
    "穿什么", "穿啥", "穿哪", "配什么", "配啥", "搭什么", "搭啥",
    "怎么穿", "怎么搭", "配饰可以搭", "配饰怎么搭", "穿点什么", "穿点啥",
    "穿的好看", "穿得好看", "穿的合适", "穿得合适",
)
# 「推荐」单独出现时可能指向任意领域（推荐电影/餐厅/股票），
# 必须有穿搭语境才当强推荐信号，否则交给白名单门禁判域外。
_NON_CLOTHING_RECOMMEND = (
    "电影", "电视剧", "小说", "书", "餐厅", "饭店", "歌", "音乐", "游戏",
    "股票", "基金", "景点", "旅游地", "城市", "专业", "学校", "工作", "软件",
)


def _has_recommend_signal(text: str) -> bool:
    """是否是要穿搭方案的信号（排除「推荐电影」这类域外语境）。"""
    t = (text or "").strip()
    if not t:
        return False
    if any(w in t for w in _NON_CLOTHING_RECOMMEND):
        return False
    return any(w in t for w in _RECOMMEND_WORDS)


# 关键区分：裸「推荐/搭配一下/喜欢」是泛化动作词，单独出现不足以证明在域——
# 「推荐一个旅行目的地」「搭配今天的菜谱」「喜欢穿铠甲」都会误命中（2026-11-18 实测）。
# 只有带明确衣物实体/穿搭方案短语/套号，才算「强在域信号」，可由本地安全锁定、不必等 LLM；
# 其余一律交给 LLM 做开放集领域判定（实测 check_domain/classify_intent 对这些域外句全判 out）。
_STRONG_RECOMMEND_PHRASES = (
    "穿什么", "穿啥", "穿哪", "配什么", "配啥", "搭什么", "搭啥",
    "怎么穿", "怎么搭", "来一套", "换一批", "配一套", "搭一套",
    "帮我搭一套", "帮我搭一套衣服",  # 裸「帮我搭」是泛化词（帮我搭配菜谱/搭桥），必须带「一套」
    "穿点什么", "穿点啥", "穿的好看", "穿得好看", "穿的合适", "穿得合适",
    "配饰可以搭", "配饰怎么搭",
)
_STRONG_DOMAIN_ENTITIES = (
    "衣服", "服装", "上衣", "下装", "外套", "裤子", "裙子", "鞋子", "配饰", "围巾",
    "衬衫", "牛仔裤", "T恤", "t恤", "风衣", "毛衣", "针织衫", "卫衣", "连衣裙", "西装",
    "夹克", "羽绒服", "运动鞋", "靴子", "衣橱", "衣柜", "穿搭",
)


def _has_strong_domain_signal(text: str) -> bool:
    """本地可安全锁定为「穿搭在域」的强信号：衣物实体 / 方案短语 / 套号。

    与 _has_recommend_signal 的区别：后者含「推荐」「搭配一下」等泛化词，
    会把「推荐旅行目的地」「搭配菜谱」误判在域，不能作为免 LLM 短路的依据。
    """
    t = (text or "").strip()
    if not t:
        return False
    if any(w in t for w in _STRONG_RECOMMEND_PHRASES):
        return True
    if any(w in t for w in _STRONG_DOMAIN_ENTITIES):
        return True
    if _extract_outfit_index(t) is not None:
        return True
    return False


# ==========================================================================
# 意图路由三层门控（2026-12-02 Vivian 拍板）
# 设计原则：
#   L1 只负责「保守取消短路」，不承担最终语义判断（中文省略/倒装多，宾语窗口
#      只做负向信号）；最终语义始终由结构化分类器（LLM + 本地窄修正）裁决。
#   L2 是高精度本地规则层，只认明确表达；模糊表达一律回退 LLM，不试图覆盖开放集。
#   L3 = L1 + L2 + 「服饰/衣橱实体 AND 搭配诉求」双成立，才允许免 LLM 短路。
# 所有新常量独立定义，绝不修改 _STRONG_DOMAIN_ENTITIES / _has_strong_domain_signal
# 的既有语义（它们被 refine/lock/意图兜底三处复用，改了会炸已过门禁的用例）。
# ==========================================================================

# 只给门控层用的扩展实体表（旧表不含「大衣/半身裙/乐福鞋」等常见具体款）
_GATE_DOMAIN_ENTITIES = _STRONG_DOMAIN_ENTITIES + (
    "大衣", "半身裙", "西裤", "休闲裤", "阔腿裤", "乐福鞋", "托特包", "棒球帽",
    "针织围巾", "运动服", "羽绒服", "衬衫", "Polo衫", "polo衫", "配饰",
)

# L1-a 第三方对象：衣橱只属于当前用户，不得替他人生成个性化搭配
_THIRD_PARTY_WORDS = (
    "男朋友", "女朋友", "男友", "女友", "朋友", "同事", "同学", "室友",
    "孩子", "儿子", "女儿", "家人", "爸爸", "妈妈", "父亲", "母亲", "妈", "爸",
    "老公", "老婆", "对象", "别人", "对方", "老师", "老板", "领导",
)
_SELF_ONLY_WORDS = ("我自己", "本人", "咱自己", "自己穿")
# 学习/请教类咨询合法（「我想学怎么给女朋友搭衣服」），不当成物件请求硬拦
_THIRD_PARTY_LEARN_HINTS = ("怎么给", "如何给", "学给", "教我给", "怎么帮", "如何帮", "能不能给")
_THIRD_PARTY_OUTFIT_ACTS = ("搭配", "搭一套", "搭个", "配一套", "来一套", "推荐一套",
                            "穿什么", "穿啥", "着装", "衣服", "穿搭")

# L1-b 非服饰宾语：动作短语后 1–6 字窗口内无任何服饰实体 → 保守取消短路
_NON_CLOTHING_OBJECT_PAT = re.compile(
    r"(?:搭配|搭一套|搭个|配一套|来一套|推荐一套|推荐几套)"
    r"(?:一套|一件|一杯|一份|一个|几套)?\s*([\u4e00-\u9fa5A-Za-z]{1,6})"
)
_WHAT_OBJECTS = ("什么", "啥", "哪", "哪个", "哪些")
# 量词不是宾语：「衣橱里搭一套」后面没有宾语，不能当非服饰宾语误拦
_QUANTIFIER_OBJECTS = ("一套", "一件", "一杯", "一份", "一个", "几套", "一双", "一条", "一件衣服")

# L1-c 引用/文学片段：无疑问、无指令、无服饰实体，且有句读节奏
_QUOTE_PUNCT = ("，", ",", "。", "；", ";")

# L2 选款咨询判据（高精度，模糊表达不覆盖）
_SELECTION_HINTS = (
    "适合穿什么", "适合什么", "什么版型", "什么长度", "怎么选", "如何选",
    "选什么", "挑什么", "适合我", "适不适合", "哪种适合", "个子", "身材",
    "显高", "显瘦", "版型", "肩线",
)
_OUTFIT_DEMAND_HINTS = (
    "搭一套", "搭配一套", "配一套", "来一套", "帮我搭", "给我搭",
    "推荐一套", "推荐几套", "换一批", "穿什么", "穿啥", "怎么穿", "怎么搭",
)
_FULL_OUTFIT_HINTS = ("搭一套", "搭配一套", "配一套", "推荐一套", "推荐几套", "来一套")


def _detect_third_party(text: str) -> str | None:
    """是否已明确表达「替第三方搭配」。返回第三方称谓，非此类请求返回 None。

    注意「我想学怎么给女朋友搭衣服」是知识咨询，不是要求用当前衣橱替对方搭，
    这里主动放掉，交回 LLM 裁决，避免误伤合法提问。
    """
    t = (text or "").strip()
    if not t:
        return None
    if any(h in t for h in _THIRD_PARTY_LEARN_HINTS) or any(w in t for w in _SELF_ONLY_WORDS):
        return None
    hits = [w for w in _THIRD_PARTY_WORDS if w in t]
    # 单字代词只在「给/帮/替/为他」结构里算第三方，避免「其他」误伤
    if re.search(r"(?:给|帮|替|为)(他|她)", t):
        hits.append("他/她")
    if not hits:
        return None
    if not any(a in t for a in _THIRD_PARTY_OUTFIT_ACTS):
        return None
    return max(hits, key=len)


def _has_non_clothing_object(text: str) -> bool:
    """保守信号：动作后的宾语窗口没有任何服饰实体，且宾语不是疑问代词。

    中文短句省略/修饰语多，本函数只用于「取消短路」，绝不直接判 off_topic；
    最终语义由 _judge / _classify_verdict 收口。
    """
    t = (text or "").strip()
    if not t:
        return False
    for m in _NON_CLOTHING_OBJECT_PAT.finditer(t):
        obj = m.group(1)
        if obj in _QUANTIFIER_OBJECTS:
            continue
        if any(w in obj for w in _WHAT_OBJECTS):
            continue
        if any(w in obj for w in _GATE_DOMAIN_ENTITIES):
            continue
        tail = t[m.end():m.end() + 8]
        if any(w in tail for w in _GATE_DOMAIN_ENTITIES):
            continue
        return True
    return False


def _is_quote_like(text: str) -> bool:
    """歌词/诗句节奏：无穿搭诉求、无疑问、有句读，且不点名任何服饰实体。"""
    t = (text or "").strip()
    if not t:
        return False
    if any(w in t for w in _RECOMMEND_WORDS) or "搭配" in t:
        return False
    if "?" in t or "？" in t or t.endswith(("吗", "呢", "吧")):
        return False
    if any(w in t for w in _GATE_DOMAIN_ENTITIES):
        return False
    return any(p in t for p in _QUOTE_PUNCT)


def _gate_l1_safe(text: str) -> bool:
    """L1 安全拦截：False = 取消快速短路，交回结构化分类器（不做终判）。"""
    t = (text or "").strip()
    if not t:
        return False
    if _detect_third_party(t) or _has_non_clothing_object(t) or _is_quote_like(t):
        return False
    return True


def _gate_task_type(text: str) -> str:
    """L2 高精度本地规则层：selection_advice / outfit_from_wardrobe / ''（回退 LLM）。

    「适合穿什么版型」是咨询原则，「搭一套」是索取方案；单有动作词或单有实体
    都不足以定性，避免本地规则越权覆盖开放表达。
    """
    t = (text or "").strip()
    if not t:
        return ""
    has_entity = any(w in t for w in _GATE_DOMAIN_ENTITIES)
    if not has_entity:
        return ""
    if any(h in t for h in _SELECTION_HINTS) and not any(h in t for h in _FULL_OUTFIT_HINTS):
        return "selection_advice"
    if any(h in t for h in _OUTFIT_DEMAND_HINTS):
        return "outfit_from_wardrobe"
    return ""


# ---------- 与穿搭无关的问题：委婉拒答 ----------
# 只列明显属于其他领域的词，避免误伤「吃完饭穿什么」这类仍要出方案的话。
_OFF_TOPIC_WORDS = (
    # 美食 / 餐饮
    "吃什么", "吃啥", "今天吃", "午餐", "晚餐", "早餐", "夜宵", "菜单", "菜谱",
    "食谱", "美食", "餐厅", "外卖", "做饭", "做菜", "卡路里",
    # 星座 / 命理
    "星座", "运势", "塔罗", "算命", "八字", "风水", "周公解梦", "生肖",
    "白羊座", "金牛座", "双子座", "巨蟹座", "狮子座", "处女座", "天秤座",
    "天蝎座", "射手座", "摩羯座", "水瓶座", "双鱼座",
    # 其他典型无关领域
    "股票", "基金", "炒股", "数学题", "作业", "论文", "考试", "翻译", "写代码",
    "感冒", "发烧", "吃药", "看病",
)
# 即使命中上面的词，只要落点仍是穿搭，就不算无关问题。
_OFF_TOPIC_FASHION_GOAL = (
    "穿什么", "穿啥", "配什么", "搭什么", "怎么穿", "怎么搭", "搭配", "衣橱",
    "穿搭", "衣服", "配饰", "上装", "下装", "外套", "鞋子",
)

_OFF_TOPIC_REPLY = (
    "这个问题我就不硬答啦～我是今遂的专属穿搭顾问遂遂子，平时能帮你："
    "按天气、场合和衣橱里的单品搭出可直接照穿的整套方案，讲清搭配原理和风格思路，"
    "帮你整理衣橱、给购买前的建议，聊最近的流行色、热门风格和时尚资讯，"
    "还能告诉你今天或未来几天的天气。换个我擅长的问题，我马上帮你安排～"
)


def _detect_off_topic(text: str) -> bool:
    """是否是与穿搭/时尚完全无关的问题（美食、星座、医疗、股票等）。

    反向白名单必须用「强在域信号」——裸「搭配」会豁免「搭配菜谱」这类域外句，
    只有带衣物实体/方案短语（吃完饭穿什么）才算真落点穿搭。
    """
    t = (text or "").strip()
    if not t:
        return False
    if _has_strong_domain_signal(t) or any(w in t for w in _OFF_TOPIC_FASHION_GOAL
                                           if w not in ("搭配", "怎么搭")):
        return False
    return any(w in t for w in _OFF_TOPIC_WORDS)


# ---------- 人设问答：身份与能力介绍 ----------
_PERSONA_INTRO = (
    "我是你的专属穿搭顾问，我来自今遂，我有个很可爱的形象哦~我的开发者喜欢叫我遂遂子。"
    "我平时可以帮你按天气、场合和衣橱里的单品来搭衣服——像今天厦门21.4℃这种不冷不热的天，"
    "帮你定「松弛感通勤」那套白T+深蓝直筒牛仔裤+卡其风衣，就是我的活儿。"
    "如果你想了解最近流行的穿搭思路和时尚趋势，我也可以帮你解答。"
    "我的名字固定就是遂遂子，没有别的称呼；你喊「遂遂子」我就答应。"
)
_PERSONA_CAPABILITY = (
    "我能帮你做的，主要围绕「穿搭」这件事："
    "① 每日穿搭推荐——结合当天天气、场合和你衣橱里的单品，直接搭出可照着穿的成套方案，"
    "并说明为什么这么配，像「松弛感通勤」那套白T+深蓝直筒牛仔裤+卡其风衣，就是我的活儿；"
    "② 时尚资讯与潮流风向——最近流行什么颜色、哪些风格当红（奶油色系、松弛感通勤、老钱风、"
    "运动休闲混搭）、哪些单品值得关注，我帮你梳理思路，再落到你自己的衣橱上；"
    "③ 风格解读与搭配原理——三色原则、洋葱式叠穿、显高显瘦这些方法，讲清楚怎么用在你身上；"
    "④ 衣橱管理与购买前评估——盘点能搭出多少组合、哪些单品重复，想买新衣服时按可搭配度"
    "给「建议买/不建议买」的结论。简单说：告诉我天气、场合、想要的风格，或者直接问"
    "「今年流行什么」「这件外套值不值得买」，我就能给出具体到颜色和单品的方案。"
)
_PERSONA_TRIGGERS = (
    (("你叫什么", "叫什么名字", "你的名字", "你是谁", "怎么称呼你", "你叫什么呀"),
     _PERSONA_INTRO),
    (("你可以做什么", "你可以做些", "你能做什么", "你能做些", "你能干什么",
      "你可以干什么", "你能干嘛", "可以做些什么", "能做些什么", "会些什么",
      "你有什么功能", "你会什么", "你能帮我做什么", "介绍一下你自己", "介绍下你自己"),
     _PERSONA_CAPABILITY),
)


def _persona_answer(text: str) -> str | None:
    """身份/能力介绍类问题的标准答案；其他问题返回 None 走正常链路。"""
    t = (text or "").strip()
    if not t:
        return None
    for words, answer in _PERSONA_TRIGGERS:
        if any(w in t for w in words):
            return answer
    return None


# 固定称呼：只允许喊「遂遂子」。其他昵称（小米/小冻/李教授…）一律不认、不记忆。
_NAME_CALL_REPLY = (
    "我在呢～遂遂子收到！我是你的专属穿搭顾问，来自今遂。"
    "想让我帮你搭一套、查今天的天气，还是聊聊最近的流行色和热门风格？直接说就行。"
)


def _detect_name_call(text: str) -> bool:
    """是否只是呼唤固定名字。允许「遂遂子」「遂遂子你好」「你好遂遂子」「遂遂子在吗」。"""
    t = (text or "").strip()
    if not t:
        return False
    s = re.sub(r"[\s，,。！!？?~～、：:；;]", "", t)
    s = re.sub(r"^(你好呀|你好|哈喽|嗨|hi|hello)+", "", s, flags=re.I)
    s = re.sub(r"(你好呀|你好|在吗|在不在|在么|呀|啊|呢|哦|哈)+$", "", s)
    return s == "遂遂子"


_OTHER_NAME_SAFE = {"你好", "您好", "在吗", "在不在", "嗨", "哈喽", "hi", "hello",
                    "谢谢", "好的", "收到", "是的", "嗯嗯"}

# 多轮微调短指令：用户在对上一套方案下指令，不是"喊别的助手名字"。
# "换成裙子" / "不要黑色" / "更休闲" 都只有 3-4 字且不含穿搭关键词，
# 旧规则会把它们误判成 name-call，短路成 off_topic 直接拒答（Q17/Q18）。
_TWEAK_SIGNALS = (
    "换", "改成", "改为", "改掉", "不要", "别要", "别用", "去掉", "删掉", "不想要",
    "加", "添", "配", "来个", "来件", "来条", "来双", "来套", "来一",
    "更", "再", "太", "有点", "稍", "一点", "一些", "点儿",
    "还是", "这", "那",
)


def _detect_other_name_call(text: str) -> bool:
    """像在喊别的名字（小米/小冻/李教授…）：不承认、不复述，走通用拒答。

    注意：多轮微调常是 3-4 字的短指令（"换成裙子""不要黑色""更休闲"），
    语义是在改上一套方案，绝不能当成 name-call 拒答。
    """
    s = re.sub(r"[\s，,。！!？?~～、：:；;]", "", (text or "").strip())
    if not s or len(s) > 4 or s in _OTHER_NAME_SAFE:
        return False
    # 「想去旅游」「看演唱会」是澄清卡场合选项，4 字以内且无穿搭词，
    # 会被本函数误判成「喊别的名字」直接拒答（2026-11-30 审计实测）。
    if _is_pure_travel_short(text):
        return False
    if _preset_answer(s):
        return False
    if any(w in s for w in ("穿", "搭", "衣", "天气", "流行", "颜色", "风格")):
        return False
    if any(w in s for w in _TWEAK_SIGNALS):
        return False
    # 4 字以内的结构化短指令（「就第一套」「加个配饰」「换一批」）会被当成
    # 喊别人名字直接拒答。本地已能确定性识别这些动作，一律放行（2026-12-01）。
    if (_detect_refine(s) or _detect_add(s) or _detect_recolor(s)
            or _is_bare_recommend(s) or _detect_lock(s)
            or _detect_reject(s) or _extract_outfit_index(s) is not None
            or s in ("就要这套", "就它", "好", "行", "可以")):
        return False
    return True


def _preset_answer(text: str) -> str | None:
    """人设问答与固定名字呼唤：都不检索、不调 LLM。"""
    return _persona_answer(text) or (_NAME_CALL_REPLY if _detect_name_call(text) else None)


# ---------- 天气询问（第五项能力）：问天气本身，不是问穿搭 ----------
_WEATHER_QUERY_WORDS = (
    "天气", "气温", "温度", "多少度", "几度", "几℃", "多少℃", "度左右",
    "冷不冷", "热不热", "冷吗", "热吗", "凉不凉", "暖和吗", "冻不冻",
    "下雨", "下雨吗", "会下雨", "要下雨", "有雨", "无雨", "晴天", "雨天", "阴天",
    "刮风", "风大", "降温", "回暖", "预报", "紫外线", "空气湿度",
)
_WEATHER_FUTURE_WORDS = ("明天", "后天", "未来", "这几天", "这周", "下周", "接下来", "两天", "三天", "一周")


def _detect_weather_query(text: str) -> bool:
    """是否是「问天气本身」。要穿搭方案的（今天穿什么）不算，由 recommend 优先拿走。"""
    t = (text or "").strip()
    if not t:
        return False
    if _has_recommend_signal(t):
        return False
    return any(w in t for w in _WEATHER_QUERY_WORDS)


# ---------- 能力白名单门禁：本地明确信号 + LLM 开放集兜底 ----------
# 本地在域信号用具体穿搭词，不用「怎么/什么/为什么」这类过宽词（否则「吃什么」会被放行）。
_DOMAIN_KNOWLEDGE_WORDS = (
    "穿搭", "搭配", "衣服", "服装", "上衣", "下装", "外套", "裤子", "裙子", "鞋子",
    "配饰", "围巾", "颜色", "深色", "浅色", "亮色", "素色", "色彩", "风格", "款式",
    "面料", "材质", "体型", "身材", "显瘦", "显高", "三色原则", "洋葱", "叠穿",
    "保养", "清洗", "收纳", "护理", "衣橱", "衣柜", "值不值得买", "该不该买",
    "整理衣橱", "买衣服", "买外套", "穿搭思路",
)


def _domain_allows(text: str, use_llm: bool = True) -> bool | None:
    """问题是否属于助手能力范围（白名单思路）。

    返回 True=明确在域 / False=明确域外 / None=模糊。
    同步路径复用意图分类的 off_topic 标签（use_llm=False 只跑本地），
    SSE 路径在模糊时才额外调一次轻量门禁（4 token）。
    """
    t = (text or "").strip()
    if not t:
        return True
    # 裸「推荐」与换色调是明确在域动作，不能被 LLM 的域外判断带偏
    if _is_bare_recommend(t) or _detect_recolor(t):
        return True
    # 1) LLM 主裁决（与 _classify_intent 共用同一次调用，靠 _judge 缓存）。
    #    use_llm=False 仅供离线回归用，跳过 LLM。
    if use_llm:
        verdict = _judge(t)
        if verdict["domain"] == "out":
            return False
        if verdict["domain"] == "in":
            return True
    # 2) LLM 不可用/被跳过 → 本地保守兜底：只认黑名单与强在域实体，不裸词放行。
    if _detect_off_topic(t):
        return False
    if (_detect_weather_query(t) or _detect_trend(t) or _preset_answer(t)
            or _has_strong_domain_signal(t)
            or any(w in t for w in _DOMAIN_KNOWLEDGE_WORDS)):
        return True
    return None


def _weather_answer_text(query: str, session, user, passed_w=None,
                         history=None, db=None) -> str:
    """基于真实天气数据生成天气回答。取不到数据就如实说，绝不编造温度。"""
    city = ""
    if isinstance(passed_w, dict):
        city = (passed_w.get("city") or "").strip()
    city = city or (getattr(session, "weather_city", "") or "").strip()
    city = city or (getattr(user, "city", "") or "").strip() or "福州"

    future = any(w in query for w in _WEATHER_FUTURE_WORDS)
    info: dict = {"城市": city}

    if future:
        days = 3
        m = re.search(r"([1-9一二三四五六七两])\s*天", query)
        if m:
            days = _ORDINAL.get(m.group(1), days) or days
        forecast = _fetch_forecast(city, days)
        summary = forecast_summary(forecast, days) if forecast else None
        if summary:
            info.update({
                "日期区间": f"{summary['start_date']} 至 {summary['end_date']}",
                "代表温度": f"{summary['temp']}°C",
                "最低温": f"{summary['temp_min']}°C",
                "最高温": f"{summary['temp_max']}°C",
                "天气": summary["rain"],
                "降雨概率": summary["rain_probability"],
                "数据来源": summary["source"],
            })
        else:
            info["预报状态"] = "暂时取不到未来天气预报"

    # 当前天气：优先前端传值 > 会话缓存 > 后端实时抓取
    if not future or not info.get("代表温度"):
        temp = getattr(session, "weather_temp", None)
        rain = getattr(session, "weather_rain", None)
        prob = getattr(session, "weather_rain_prob", None)
        source = getattr(session, "weather_source", None)
        if isinstance(passed_w, dict) and passed_w.get("temp") is not None:
            temp = passed_w.get("temp")
            rain = passed_w.get("rain") or rain
            prob = passed_w.get("rain_probability")
            source = "passed"
        if temp is None:
            try:
                data = _fetch_weather(city)
                if data and data.get("temp") is not None:
                    temp = data.get("temp")
                    rain = data.get("rain") or rain
                    prob = data.get("rain_probability")
                    source = data.get("source") or "open-meteo"
            except Exception:
                pass
        if temp is not None:
            info.update({
                "当前温度": f"{temp}°C", "天气": rain or "未知",
                "降雨概率": prob, "数据来源": source or "实时",
            })
        else:
            info["当前状态"] = "暂时取不到实时天气"

    has_data = any(k in info for k in ("当前温度", "代表温度"))
    content = weather_reply(query, info, history=history) if has_data else None
    if content:
        return content

    # 本地兜底模板（LLM 未启用/失败），只用真实数据
    if not has_data:
        return (f"我这边暂时没拿到{city}的实时天气，不想瞎编一个温度误导你。"
                f"你可以告诉我大概多少度、下不下雨，或允许页面取天气，我就能按 26℃ 穿衣法给你建议。")
    if "代表温度" in info:
        return (f"{city}{info['日期区间']} 的天气预报：代表温度 {info['代表温度']}，"
                f"最低 {info['最低温']}、最高 {info['最高温']}，{info['天气']}。"
                f"要我按这个温度帮你搭一套吗？")
    t = float(str(info["当前温度"]).replace("°C", ""))
    hint = ("厚外套加毛衣" if t < 10 else "薄外套或针织衫" if t < 16 else
            "长袖加件薄外套" if t < 22 else "单件长袖或 T 恤" if t < 26 else "清凉夏装")
    return (f"{city}现在 {info['当前温度']}，{info['天气']}"
            + (f"，降雨概率 {info['降雨概率']}%" if info.get("降雨概率") is not None else "")
            + f"。这个温度{hint}就舒服。要我按这个天气帮你搭一套吗？")

# ---------- 旅游目的地场景 ----------
# 旅游链路总时限：剩余时间向下传递给天气和文案模型，超时即模板化回复。
# 诊断数据只写结构化日志，不写 session.constraints（那是业务状态）。
_TRAVEL_TOTAL_BUDGET = 12.0
_TRAVEL_FORECAST_BUDGET = 5.0


def _diag_logger(name: str):
    """独立诊断日志：自带 handler，确保分段计时真的落日志而不是被默认级别吞掉。"""
    log = logging.getLogger(name)
    log.setLevel(logging.INFO)
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"))
        log.addHandler(handler)
        log.propagate = False
    return log


_TRAVEL_LOG = _diag_logger("wardrobe.chat.travel")
_RECOMMEND_LOG = _diag_logger("wardrobe.chat.recommend")

# 旅游语义词：出现这些且带「穿搭诉求」时判 travel，走目的地未来天气推荐。
_TRAVEL_WORDS = ("旅游", "旅行", "出游", "去玩", "出去玩", "游玩", "出差", "度假",
                 "滑雪", "爬山", "徒步", "露营", "海边", "玩几天", "玩三天", "去...玩")
# 目的地引导词：用于从句子里定位城市（「去厦门」「到北京」「下周在上海」）。
_DEST_MARKERS = ("去", "到", "往", "飞", "抵达", "下一站", "目的地是")


def _extract_dest_city(text: str) -> str | None:
    """从用户话里抽取旅游目的地城市名。

    优先匹配内置城市表（覆盖产品常见城市），再尝试「去/到+2~4字」并通过
    Geocoding 验证，避免把「去吃饭」误当城市。
    """
    t = (text or "").strip()
    if not t:
        return None
    # 1) 内置城市表： longest-first 避免「西安」被「西」类误匹配
    for city in sorted(_CITY_COORDS, key=len, reverse=True):
        if city in t:
            return city
    # 2) 引导词后的候选词 -> Geocoding 验证
    for marker in _DEST_MARKERS:
        for m in re.finditer(re.escape(marker) + r"([一-龥]{2,6})", t):
            cand = m.group(1)
            # 去掉常见的非城市后缀
            cand = re.sub(r"(玩|旅游|出差|度假|游玩|逛逛|几天|三天|两天|一周|市|玩儿).*$", "", cand)
            cand = cand.strip()
            if len(cand) >= 2 and _geocode_city(cand):
                return cand
    return None


# 出发日期偏移：与「持续天数」是两件事，不能混为一谈（2026-12-02 Vivian 纠偏）
_DEPARTURE_OFFSETS = {
    "今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3,
}


def _extract_departure_offset(text: str) -> int | None:
    """出发日相对今天的偏移（0=今天，1=明天，2=后天）；没说日期返回 None。

    「下周」不知道具体周几，不猜偏移；先匹配长词避免「后天」被「明天」类短词吃掉。
    """
    t = (text or "").strip()
    if not t:
        return None
    for word in sorted(_DEPARTURE_OFFSETS, key=len, reverse=True):
        if word in t:
            return _DEPARTURE_OFFSETS[word]
    m = re.search(r"([1-9]|一|二|三|四|五|六|七)\s*天后", t)
    if m:
        return _ORDINAL.get(m.group(1), 1)
    return None


def _extract_travel_days(text: str) -> int:
    """出差/旅行「持续天数」；未说明时给首日方案（1 天），不再默认聚合 3 天。

    「一周/七天」要先于「周末」判定，否则「周末去厦门玩一周」会被截成 2 天。
    「N天后」是出发偏移，不当持续天数。
    """
    t = (text or "")
    if "一周" in t or "七天" in t:
        return 7
    m = re.search(r"([1-9]|一|二|三|四|五|六|七)\s*天(?!后)", t)
    if m:
        return _ORDINAL.get(m.group(1), 1)
    if "周末" in t:
        return 2
    return 1


# 天气取不到时的可解释季节估算（不是实时数据，文案必须标注来源）
_SEASON_NORTH = {1: -5, 2: -2, 3: 6, 4: 14, 5: 20, 6: 25,
                 7: 28, 8: 27, 9: 21, 10: 14, 11: 5, 12: -2}
_SEASON_SOUTH = {1: 12, 2: 13, 3: 17, 4: 22, 5: 26, 6: 29,
                 7: 31, 8: 31, 9: 28, 10: 24, 11: 19, 12: 14}


def _season_estimate(city: str, offset: int = 0) -> dict:
    """按目的月份与城市纬度估算代表温度；标明是估算而非实时预报。"""
    date = datetime.now() + timedelta(days=max(0, int(offset or 0)))
    month = date.month
    coords = _CITY_COORDS.get(city)
    north = bool(coords and len(coords) >= 1 and coords[0] >= 35)
    rep = (_SEASON_NORTH if north else _SEASON_SOUTH).get(month, 20)
    return {
        "month": month,
        "temp": float(rep),
        "temp_min": float(rep - 5),
        "temp_max": float(rep + 4),
        "north": north,
    }


def _detect_travel(text: str) -> bool:
    """本地检测旅游意图（无 LLM 时也能生效）。需同时有旅游词与穿搭诉求。"""
    t = (text or "").strip()
    if not t:
        return False
    has_travel = any(w in t for w in _TRAVEL_WORDS if "..." not in w) or bool(
        re.search(r"去[一-龥]{2,6}(玩|旅游|出差|度假|逛)", t))
    if not has_travel:
        return False
    # 穿搭诉求：穿/搭/带什么衣服等；或本来就点到城市名
    has_outfit = any(w in t for w in ("穿", "搭", "衣服", "带什么", "着装", "什么好"))
    return has_outfit or _extract_dest_city(t) is not None


def _is_pure_travel_short(text: str) -> bool:
    """是否是「纯出行意图」的短句（澄清卡场合选项的兜底）。

    背景：澄清卡把「旅游」作为场合选项之一，用户点选/口述「想去旅游」
    「看演唱会」时，句子不含穿搭诉求也不含城市名，`_detect_travel` 判 False，
    LLM 又因「旅游地/景点」等域外词表判 off_topic，导致能力内的场合被拒答。

    这里用极窄白名单：整句去掉语气/标点后，必须是「旅游/旅行/出游/去玩」
    这类纯出行词，或「看演唱会/看演出/参加婚礼」这类纯场合词，且**不得**
    含任何攻略/推荐/怎么写等求内容信号（那些是真域外）。
    """
    t = (text or "").strip()
    if not t or len(t) > 12:
        return False
    # 真域外求内容信号：先判，出现即不放行
    if any(w in t for w in ("攻略", "推荐", "怎么写", "是什么", "哪里", "哪里好",
                            "好玩", "景点", "酒店", "机票", "路线", "作文", "介绍")):
        return False
    stripped = re.sub(r"[，。！？~～\s·、,!?]", "", t)
    # 核心出行/场合词：至少命中一个
    pure = ("旅游", "旅行", "出游", "去玩", "出去玩", "玩几天", "度假",
            "演唱会", "看演出", "演出", "婚礼", "出差", "见家长", "聚会", "逛街")
    if not any(w in stripped for w in pure):
        return False
    # 逐词剥离：核心词 + 允许前缀/语气词之外若有残留实词，说明夹带其他诉求，不放行
    allowed = pure + ("我想", "我要", "想去", "去", "看", "参加", "打算", "准备",
                      "今天", "明天", "周末", "一下", "看看", "玩玩", "呀", "呢",
                      "吧", "了", "啊", "哦")
    rest = stripped
    for w in sorted(allowed, key=len, reverse=True):
        rest = rest.replace(w, "")
    return rest == ""


def _detect_reject(text: str) -> bool:
    """本地检测否定/换一批意图（2026-11-17 补回：此前实现未落盘）。

    「这些都不喜欢/不满意/换一批/不要这些」= reject，要换掉上一批方案；
    「第二套把鞋换成靴子」是 refine，不能混进来（refine 有 _detect_refine 独立判定，
    且本函数不含「换成」这类单改一个件的词）。
    """
    t = (text or "").strip()
    if not t:
        return False
    dislike = (
        "不喜欢", "不满意", "不想要", "不行", "不好看", "太丑", "不要这些",
        "都不喜欢", "都不满意", "都不行", "这几套都不", "这些都不", "换一批",
        "重新推荐", "重新搭", "重来", "再换", "换别的", "换个别的", "别推这些",
    )
    return any(w in t for w in dislike)


def _classify_intent_rules(text: str) -> str:
    """关键词兜底规则（无 LLM / 模型失败时使用）。"""
    t = (text or "").strip()
    if not t:
        return "free_text"
    # 2.4 反事实对比：先于 refine 判定，否则「换成黑色会怎样」会被当成换单品
    if any(w in t for w in ("会怎样", "怎么样", "对比", "比较一下", "如果换", "换成")):
        if any(w in t for w in ("会怎样", "怎么样", "对比", "比较一下", "如果换")):
            return "compare"
    # 三层门控的本地兜底（无 LLM 时也要生效）：对象归属 / 选款咨询 / 非服饰宾语
    if _detect_third_party(t):
        return "third_party_wardrobe"
    if _gate_task_type(t) == "selection_advice":
        return "selection_advice"
    if _detect_refine(t):
        return "refine"
    # 对话式锁定/追加：用户说「第1套不错」「加个配饰」时不该重新出三套
    if _detect_add(t):
        return "augment"
    if _detect_recolor(t):
        return "recolor"
    # 非服饰宾语放在专门动作之后，避免「再加个配饰」被「配」字误伤
    if _has_non_clothing_object(t):
        return "off_topic"
    if _is_bare_recommend(t):
        return "recommend"
    if _detect_lock(t) and (_extract_outfit_index(t) is not None or _has_strong_domain_signal(t)):
        return "lock"
    # 旅游先于推荐：「去厦门玩3天穿什么」含「穿什么」，必须先被 travel 拿走
    if _detect_travel(t):
        return "travel"
    if _detect_reject(t):
        return "reject"
    if _has_recommend_signal(t) and _has_strong_domain_signal(t):
        return "recommend"
    if _detect_trend(t):
        return "trend"
    if _detect_weather_query(t):
        return "weather"
    if _detect_off_topic(t):
        return "off_topic"
    if t.endswith(("?", "？", "吗", "呢", "吧")):
        return "knowledge"
    # 纯知识问法：问概念/能不能/原理，要的是解释而非搭配方案
    if any(h in t for h in ("有哪些种类", "有哪些类型", "什么种类", "能一起穿",
                            "能不能一起", "可以一起穿", "三色原则", "是什么", "什么意思")):
        return "knowledge"
    if t.startswith(_KNOWLEDGE_HEADS) or any(h in t for h in ("怎么选", "如何选", "为什么")):
        return "knowledge"
    return "recommend"


def _fast_recommend(text: str) -> bool:
    """本地安全短路：三层门控全部通过才跳过 LLM 意图裁决。

    准入（全部满足）：
      L1 安全：第三方对象 / 非服饰宾语 / 引用片段 → 一律取消短路，交回分类器；
      L2 任务类型必须是「要现有衣橱方案」，选款咨询与模糊表达都不放行；
      L3 明确服饰/衣橱实体 AND 搭配诉求同时成立——单有「穿什么/搭一套」不放行。
    另保留更专门意图（微调/锁定/资讯/天气/旅游/对比）与裸「推荐」按钮的历史口径。
    历史教训：2026-11-18「搭配今天的菜谱」、2026-12-02「搭配一套煎饼/给男朋友搭」
    都是被动作短语短路吃掉的，本函数宁可漏短路，不可误短路。
    """
    t = (text or "").strip()
    if not t:
        return False
    # 裸「推荐」是按钮式输入，界面没有推荐按钮，必须直接走推荐链路；
    # 但「搭一套/来一套」单独出现没有实体证据，仍需过门控（2026-12-02 修正）。
    if _is_bare_recommend(t) and not any(w in t for w in ("搭一套", "来一套")):
        return True
    if not _gate_l1_safe(t):
        return False
    if _gate_task_type(t) != "outfit_from_wardrobe":
        return False
    # 更专门的意图一律不短路，交给结构化分类器判定
    if (_detect_refine(t) or _detect_add(t) or _detect_recolor(t)
            or _detect_lock(t) or _detect_reject(t)
            or _detect_trend(t) or _detect_weather_query(t) or _detect_travel(t)):
        return False
    if any(w in t for w in ("会怎样", "怎么样", "对比", "比较一下", "如果换")):
        return False
    # 纯知识问法：问概念/种类/原则，要的是解释而非搭配方案
    if any(h in t for h in ("有哪些种类", "有哪些类型", "什么种类", "能一起穿",
                            "能不能一起", "可以一起穿", "三色原则", "是什么", "什么意思",
                            "怎么选", "如何选", "为什么", "优点", "缺点")):
        return False
    return True


_JUDGE_CACHE: dict[tuple[str, str], dict] = {}


def _judge(text: str, context: str = "") -> dict:
    """统一裁决：一次调用判「域 + 意图 + 槽位」，进程内缓存避免重复调用。

    返回 {"domain": "in"|"out"|"unknown", "intent": 标签|None, "slots": {...}}。
    context 为当前方案单品清单，参与缓存 key——同一句话在不同方案下指代不同。
    LLM 不可用（无 key / 失败）时 domain=unknown，由调用方退回本地规则兜底。
    """
    key = ((text or "").strip(), context or "")
    if key in _JUDGE_CACHE:
        return _JUDGE_CACHE[key]
    t = key[0]
    if not t:
        verdict = {"domain": "in", "intent": "free_text", "slots": {}}
    else:
        got = classify(t, context=context or None)
        verdict = got if got else {"domain": "unknown", "intent": None, "slots": {}}
    if len(_JUDGE_CACHE) >= 512:
        _JUDGE_CACHE.clear()
    _JUDGE_CACHE[key] = verdict
    return verdict


def _classify_verdict(text: str, context: str = "") -> dict:
    """完整裁决：返回 {"domain", "intent", "slots"}。

    架构原则（2026-12-01 升级）：
    - LLM 一次输出域 + 意图 + 槽位，context 带上当前方案单品用于指代消解。
    - 本地词表从「主裁决」降级为「窄修正 + 离线兜底」：LLM 给了明确槽位就采信，
      不再因为「本地词表没这个词」把正确的 refine 打回 recommend。
    - LLM 明确判 out 仍然最高优先，本地词表无权翻案。
    """
    t = (text or "").strip()
    if not t:
        return {"domain": "in", "intent": "free_text", "slots": {}}

    # 裸「推荐」只表示「再来一套」，不能让 LLM 判成域外（实测会回人设拒答）
    if _is_bare_recommend(t):
        return {"domain": "in", "intent": "recommend", "slots": {}}
    # 对象归属由本地层定义（不依赖 LLM 输出新标签，也不让它拿当前衣橱替他人搭）
    if _detect_third_party(t):
        return {"domain": "in", "intent": "third_party_wardrobe", "slots": {}}
    # 换色微调同样必须在 LLM 之前锁定：LLM 常判成 free_text 导致兜底空回复
    if _detect_recolor(t) and not _detect_refine(t):
        return {"domain": "in", "intent": "recolor", "slots": {}}

    # 纯出行短句是澄清卡选项，LLM 常误判域外，极窄短路放行
    if _is_pure_travel_short(t):
        return {"domain": "in", "intent": "travel", "slots": {}}

    raw = dict(_judge(t, context))
    slots = raw.get("slots") or {}
    domain, intent = raw.get("domain"), raw.get("intent")

    if domain == "out":
        return {"domain": "out", "intent": "off_topic", "slots": {}}
    if domain == "unknown":
        return {"domain": "unknown", "intent": _classify_intent_rules(t), "slots": {}}

    # domain=in：本地只做窄修正，且必须本地检测确认。
    if _detect_refine(t):
        intent = "refine"
    elif _detect_add(t):
        intent = "augment"
    elif _detect_recolor(t):
        # 「整体颜色有些单调」是本地可确定性识别的换色微调，LLM 常判成
        # free_text/knowledge，必须在这里纠正，否则走兜底「请输入推荐」。
        intent = "recolor"
    elif _detect_lock(t) and (_extract_outfit_index(t) is not None or _has_strong_domain_signal(t)):
        intent = "lock"
    elif _detect_travel(t) and _extract_dest_city(t) is not None:
        intent = "travel"
    elif _detect_reject(t):
        intent = "reject"
    elif _detect_weather_query(t):
        intent = "weather"
    elif _gate_task_type(t) == "selection_advice" and not _detect_refine(t):
        # 选款咨询（适合什么版型/怎么挑大衣）要的是原则 + 衣橱接近选择，
        # 不是整套卡片，也不能被 LLM 的「推荐」标签带偏。
        intent = "selection_advice"
    elif intent == "compare" or any(w in t for w in ("会怎样", "对比", "比较一下", "如果换")):
        intent = "compare"

    # LLM 偶尔把「今天穿什么?」判成 knowledge，只在明确穿搭请求信号存在时纠
    if intent == "knowledge" and _has_recommend_signal(t) and _has_strong_domain_signal(t):
        intent = "recommend"

    # 结构化动作缺槽位时的处理：
    # 过去本地词表抽不到就打回本地规则（「毛线帽」因此被判 recommend）。
    # 现在 LLM 能直接给 target_ref/unresolved_ref/city，有槽位就采信。
    if intent in ("refine", "reject") and not (
            _detect_refine(t) if intent == "refine" else _detect_reject(t)):
        if not (slots.get("target_ref") or slots.get("unresolved_ref")):
            intent = _classify_intent_rules(t)
    if intent == "travel" and _extract_dest_city(t) is None and not slots.get("city"):
        intent = _classify_intent_rules(t)

    return {"domain": "in", "intent": intent or _classify_intent_rules(t), "slots": slots}


def _classify_intent(text: str, context: str = "") -> str:
    """意图识别（兼容入口）：完整裁决后只取 intent 标签。"""
    return _classify_verdict(text, context)["intent"]


def _parse_free_text(text: str) -> tuple[str, dict]:
    """关键词+槽位解析自由文本。"""
    text = text.strip()
    lower = text.lower()

    # 排除颜色：不要黑 / 排除红色
    color_families = ["黑", "白", "灰", "红", "蓝", "绿", "黄", "棕", "米", "粉", "紫", "卡其"]
    if "不要" in text or "排除" in text or "别" in text:
        colors = [c for c in color_families if c in text]
        if colors:
            return "exclude_color", {"colors": colors}

    # 替换品类：换条裙子 / 把长裤换成半身裙
    categories = ["上装", "下装", "外套", "鞋", "连衣裙", "配饰"]
    sub_cats = ["长裤", "半身裙", "A字裙", "包臀裙", "短裤", "直筒裤", "阔腿裤", "衬衫", "针织衫", "卫衣"]
    if "换" in text:
        to_sub = [s for s in sub_cats if s in text]
        if to_sub:
            return "replace_category", {"from": "下装", "to": to_sub[0]}

    # 临时偏好：亮色 / 暗色 / 基础款 / 设计款
    if "亮" in text or "浅" in text:
        return "temp_pref_color", {"color": "亮色"}
    if "暗" in text or "深" in text:
        return "temp_pref_color", {"color": "暗色"}
    if "基础" in text or "简单" in text:
        return "temp_pref_style", {"style": "基础款"}
    if "设计" in text or "特别" in text:
        return "temp_pref_style", {"style": "设计款"}
    # 「温柔/柔和」等氛围词不再落到这里（已改为走 2.2b 氛围澄清），
    # 落回 free_text 由上层 _detect_vibe 接管，避免被误判成「设计款」。

    return "free_text", {"text": text}


def _last_recommended_cores(db: Session, session_id: str, exclude_message_id: str | None = None) -> list[str]:
    """取最近一轮推荐的搭配核心签名（上装+下装/连衣裙组合）。

    用户说「这些都不喜欢」时，把上一轮卡片里的核心组合记入 rejected_cores，
    之后整组排除——只排除整套指纹不够，换个鞋又会出同样的上装+下装。
    从历史 response 的 outfits 反算签名，与引擎过滤端共用 outfit_core_signature
    （response 的 item 无 sub_category，签名函数只用归一化 category）。
    """
    q = (db.query(ChatMessage)
         .filter(ChatMessage.session_id == session_id,
                 ChatMessage.role == "agent",
                 ChatMessage.action == "recommend")
         .order_by(ChatMessage.created_at.desc()))
    rows = q.limit(3).all()
    cores: list[str] = []
    for msg in rows:
        if exclude_message_id and msg.message_id == exclude_message_id:
            continue
        for o in (msg.payload or {}).get("outfits") or []:
            c = outfit_core_signature(o)
            if c:
                cores.append(c)
        if cores:
            break  # 只取最近一轮（有方案的那条）
    return cores


def _items_to_dicts(items: list[ClothingItem]) -> list[dict]:
    """ClothingItem 行 → 引擎输入字典。主链路与启动预热共用，避免口径漂移。"""
    return [{
        "item_id": i.item_id,
        "name": i.name,
        "category": i.category,
        "sub_category": i.sub_category,
        "color": i.color,
        "color_brightness": i.color_brightness,
        "season": i.season,
        "fit_snug": i.fit_snug,
        "fit_silhouette": i.fit_silhouette,
        "fabric": i.fabric,
        "style": i.style,
        "occasion": i.occasion or [],
        "warmth_level": i.warmth_level,
        "formality_level": i.formality_level,
        "image_url": i.image_url,
        "tags": i.tags or [],
    } for i in items]


def _build_recommend_ctx(session: ChatSession, user: User, item_dicts: list[dict],
                         recommendation_profile: dict, profile_source: str) -> RecommendContext:
    """构造推荐上下文。首页 scene=home 时 occasion 置空（天气驱动）。主链路与预热共用。"""
    _effective_occasion = ("" if (session.constraints or {}).get("scene") == "home"
                           else session.occasion)
    return RecommendContext(
        user_id=session.user_id,
        occasion=_effective_occasion,
        weather_temp=session.weather_temp,
        weather_temp_min=getattr(session, "weather_temp_min", None),
        weather_temp_max=getattr(session, "weather_temp_max", None),
        weather_rain=session.weather_rain,
        weather_rain_prob=getattr(session, "weather_rain_prob", None),
        climate=(session.constraints or {}).get("climate"),
        temp_pref={"color": session.temp_pref_color, "style": session.temp_pref_style}
        if (session.temp_pref_color or session.temp_pref_style) else {},
        constraints=session.constraints or {},
        shown_outfit_ids=session.shown_outfit_ids or [],
        rejected_cores=(session.constraints or {}).get("rejected_cores") or [],
        body_shape=user.body_shape or "匀称",
        long_term_prefs={
            "color": user.pref_color,
            "style": user.pref_style,
            "comfort": user.pref_comfort,
            "occasion": user.pref_occasion,
            "fabric": user.pref_fabric,
        },
        user_profile=recommendation_profile,
        profile_source=profile_source,
    )


def _run_recommend(db: Session, request: Request, session: ChatSession, user: User,
                   deduct: int | None = None, user_text: str = "",
                   llm_timeout: float | None = None) -> tuple[list, str]:
    """推荐主链路：拉衣橱 -> 引擎推荐 -> 更新会话 -> 持久化方案快照。

    返回 (outfits, content)。deduct 为本次消耗的剩余次数，统一由本函数扣减
    （1.3-E：调用方只传 cost，避免 reject 扣减散落在调用方导致漏扣）。
    """
    if deduct is None:
        deduct = config.CHAT_COST_RECOMMEND
    items = db.query(ClothingItem).filter(ClothingItem.user_id == session.user_id).all()
    if not items:
        return [], "衣橱还是空的，先去「衣物管理」添加几件单品吧。"

    item_dicts = _items_to_dicts(items)

    engine = request.app.state.engine
    recommendation_profile, profile_source = utils.recommendation_profile(
        user.profile_prefs or {}, user.styles or [], item_dicts
    )
    # 首页今日穿搭（scene=home）：天气驱动、完全不带场合。
    # ctx.occasion 置空后，引擎里所有场合分支（F003/F004 硬过滤、S016 正式度
    # 加减分、「符合XX场景」理由点）自然全部失效，只剩天气/偏好/身材规则。
    # AI 对话推荐不带 scene 标记，仍按「场合 + 天气」原机制工作。
    ctx = _build_recommend_ctx(session, user, item_dicts,
                               recommendation_profile, profile_source)
    # 缓存：首页复用「结果 + 文案」，对话只复用「引擎结果」（文案按本轮输入重生成）。
    # 两条 key 用不同哨兵隔离，且覆盖全部会影响 ctx 的会话/用户/衣橱状态。
    _is_home = (session.constraints or {}).get("scene") == "home"
    _cache_key = (
        _home_cache_key(session.user_id, items, session, user,
                        recommendation_profile, ctx.temp_pref)
        if _is_home else
        _dialogue_cache_key(session, items, user, recommendation_profile,
                            profile_source, ctx.temp_pref)
    )
    _cached = _home_cache_get(_cache_key) if _cache_key else None
    # P0.5 singleflight：miss 时先抢文件级占位，只有一个进程真正跑引擎；
    # 其余并发请求短暂等待缓存落地，超时则降级各自计算（避免长时间阻塞）。
    _owner = None
    if _cache_key and _cached is None:
        _owner = f"{os.getpid()}:{utils.gen_id('c')}"
        if not recommend_cache.try_own(_cache_key, _owner):
            _owner = None  # 别人在算，不占坑
            _cached = recommend_cache.wait_for(_cache_key)

    _engine_t0 = time.perf_counter()
    if _cached is not None:
        outfits, cached_content = _cached
        # 对话文案带 user_text / 上一轮 history 语义，绝不能复用别人的回答；
        # 置 None 让下方按本轮上下文重新生成（首页才整段复用）。
        content = cached_content if _is_home else None
        result = {}
        _engine_ms = 0.0
    else:
        result = engine.recommend(ctx, item_dicts)
        _engine_ms = round((time.perf_counter() - _engine_t0) * 1000, 1)
        outfits = result.get("outfits", [])
        content = None

    # 极端寒冷告警必须按「本轮结果」同步：有则覆盖，无则清掉旧状态。
    # 否则用户从哈尔滨回杭州后，约束里残留的 alert 会让每轮文案前置
    # 【保暖不足提醒】，API 的 climate_alert 也一直非空。
    # 缓存命中时 result 为空字典，同样是「本轮无告警」，一律清理；
    # 带告警的结果下面不写缓存，所以不会出现「命中缓存却漏掉警告」。
    _alert_now = result.get("climate_alert") if isinstance(result, dict) else None
    if _alert_now:
        _set_constraint(session, "climate_alert", _alert_now)
    elif "climate_alert" in (session.constraints or {}):
        _pop_constraint(session, "climate_alert")

    # 更新会话：扣减剩余次数、记录已展示
    session.remaining_count = max(0, session.remaining_count - deduct)
    _append_shown_outfits(session, [o["outfit_id"] for o in outfits])

    # 持久化方案快照：衣物后续修改/删除不影响历史回溯
    for o in outfits:
        db.merge(OutfitRecord(
            outfit_id=o["outfit_id"],
            user_id=session.user_id,
            session_id=session.session_id,
            items=o["items"],
            score=o["score"],
            reason_summary=o["reason"]["summary"],
            reason_points=o["reason"]["points"],
            is_diff=1,
        ))

    # 回复文案：优先由大模型结合本轮需求与方案生成，避免机械模板句
    weather_info = {
        "city": session.weather_city,
        "temp": session.weather_temp,
        # 最低/最高温直接喂给文案模型：让「早晚 12℃」这类信息出现在回复里，
        # 与引擎的低温硬规则口径保持一致，避免嘴上说冷、卡片却推吊带。
        "temp_min": getattr(session, "weather_temp_min", None),
        "temp_max": getattr(session, "weather_temp_max", None),
        "rain": session.weather_rain,
        "rain_probability": getattr(session, "weather_rain_prob", None),
    }
    # 旅游场景：把目的地与温度区间带进文案，明确这是按当地未来天气搭的
    _travel = (session.constraints or {}).get("travel")
    if _travel:
        weather_info["travel"] = _travel
    # 衣橱可用配饰：回答「有什么配饰可以搭配」等问题时给具体建议用
    accessories = [
        (i.name or "").strip() for i in items
        if (i.category == "配饰" or i.sub_category in ("帽子", "围巾", "腰带", "包包", "首饰"))
        and (i.name or "").strip()
    ]
    if content is None:
        # 1.2：把上一轮对话带给模型，避免「换成裙子」时丢失前文语境
        history = _recent_history(db, session.session_id)
        _reply_timeout = llm_timeout
        if _reply_timeout is None or not (session.constraints or {}).get("travel"):
            # 普通推荐文案 8 秒封顶。原 25 秒上限叠加在 27 秒引擎之后，
            # 是「卡片问题」体感最慢的一段；超时/失败由下方模板兜底，卡片内容不变。
            # 旅游场景传入的是总预算剩余时间，保留原逻辑不动。
            _reply_timeout = min(
                _reply_timeout if _reply_timeout is not None else config.LLM_TIMEOUT,
                _RECOMMEND_REPLY_TIMEOUT)
        _llm_t0 = time.perf_counter()
        content = llm_reply(user_text, weather_info, outfits, history=history,
                            accessories=accessories,
                            timeout=_reply_timeout) if outfits else None
        _llm_ms = round((time.perf_counter() - _llm_t0) * 1000, 1)
    else:
        _llm_ms = 0.0
    # 诊断只进结构化日志：session.constraints 是业务状态，不塞计时数据。
    _RECOMMEND_LOG.info(
        "recommend_stage session=%s scene=%s items=%d engine_ms=%s llm_ms=%s outfits=%d cache=%s",
        session.session_id, (session.constraints or {}).get("scene", "chat"),
        len(item_dicts), _engine_ms, _llm_ms, len(outfits),
        "hit" if _cached is not None else "miss",
    )
    if _cached is None and _engine_ms > 8000:
        _RECOMMEND_LOG.warning(
            "recommend_slow session=%s engine_ms=%s items=%d — 组合枚举/硬过滤耗时过高",
            session.session_id, _engine_ms, len(item_dicts),
        )

    if not content:
        if outfits:
            if _travel:
                tmin, tmax = _travel.get("temp_min"), _travel.get("temp_max")
                span = (f"{tmin}~{tmax}°C" if tmin is not None and tmax is not None
                        else f"{_travel.get('temp')}°C")
                if _travel.get("estimated"):
                    content = (f"没取到 {_travel.get('city')} 的实时预报，"
                               f"按 {_travel.get('month')} 月季节常态估算（{span}，非实时数据），"
                               f"先给你搭了 {len(outfits)} 套：")
                else:
                    label = _travel.get("departure_label") or (
                        f"未来 {_travel.get('day_count', 3)} 天")
                    content = (f"按 {_travel.get('city')} {label}天气"
                               f"（{span}，代表温度 {_travel.get('temp')}°C，26℃ 穿衣法）"
                               f"给你搭了 {len(outfits)} 套：")
            else:
                content = f"为你推荐 {len(outfits)} 套搭配："
        else:
            content = result.get("reason", "暂时没有满足条件的搭配，建议放宽约束。")
    # 模型文案不一定带出发日信息：统一补一句，保证「后天/首日」语义不丢
    if _travel and content:
        _label = _travel.get("departure_label") or ""
        if _label and _label not in content:
            content = f"这是按{_label}的天气给你搭的。\n\n" + content
    # 极端寒冷：诚实播报衣橱能力上限，措辞只说「建议到当地补装备」，
    # 温和天气（春秋差几度）绝不走这条分支，避免变成天天弹窗的推销员。
    _alert = (session.constraints or {}).get("climate_alert")
    if isinstance(_alert, dict) and _alert.get("message") and content:
        _prefix = f"【保暖不足提醒】{_alert['message']}\n\n"
        if _prefix not in content:
            content = _prefix + content
    # 缓存必须写最终文案：LLM 失败时模板兜底在上方才生成，提前写会存进空 content。
    # 只有持有占位的计算者写缓存；无论成功失败都释放占位，别让并发方白等整个 lease。
    if _owner is not None:
        try:
            # 带极端寒冷告警的结果不进缓存：缓存只存 (outfits, content)，
            # 命中端拿不到 alert；不写缓存才能保证每轮都重算并同步告警状态。
            if _cache_key and content and outfits and not _alert_now:
                _home_cache_put(_cache_key, outfits, content)
        finally:
            recommend_cache.release(_cache_key, _owner)
    return outfits, content


def _resolve_weather(req_weather, user):
    """确定本次会话使用的天气。

    优先级：前端显式传入 > 用户常用城市的实时天气 > 空（不编造温度）。
    返回 (weather, source)；source 为 realtime / passed / unavailable。
    """
    if req_weather is not None:
        return req_weather, "passed"

    city = (getattr(user, "city", "") or "").strip()
    if not city:
        return None, "unavailable"

    try:
        data = _fetch_weather(city)
    except Exception:
        data = None

    if not data or data.get("temp") is None:
        # 取不到实时天气时，明确标记不可用，而不是硬编码一个假温度
        class _Empty:
            def __init__(self, c):
                self.city = c
                self.temp = None
                self.temp_min = None
                self.temp_max = None
                self.rain = "未知"
                self.rain_probability = None
                self.source = "unavailable"

        return _Empty(city), "unavailable"

    class _W:
        def __init__(self, d):
            self.city = d.get("city") or city
            self.temp = d.get("temp")
            self.rain = d.get("rain") or "未知"
            self.temp_max = d.get("temp_max")
            self.temp_min = d.get("temp_min")
            self.rain_probability = d.get("rain_probability")
            # 地域气候修正（灰度）：后端自取天气时把气候维度一并带给会话。
            self.humidity = d.get("humidity")
            self.wind_kmh = d.get("wind_kmh")
            self.apparent_temp = d.get("apparent_temp")
            self.latitude = d.get("latitude")
            self.source = d.get("source") or "open-meteo"

    return _W(data), "realtime"


# 出方案前实时天气刷新缓存：session_id -> (抓取时间, city, temp, rain, rain_prob, source)
# 用内存缓存而非数据库字段，避免改 schema；服务重启后缓存清空，下次自然重取。
_WEATHER_REFRESH_CACHE: dict[str, tuple] = {}
# 正在后台预热的会话集合 + 锁：避免多请求并发时重复提交同一会话的天气抓取任务。
_WEATHER_PREFETCHING: set[str] = set()
_WEATHER_PREFETCH_LOCK = threading.Lock()


def _prefetch_weather_bg(session_id: str, city: str) -> None:
    """后台线程拉取天气写入预热缓存，不阻塞主链路。

    _fetch_weather 是「地理编码 + 天气」两次外网串行（实测约 1.3s），放在请求线程里
    会直接拖慢出方案。改为后台预热后：首次未命中沿用会话已有天气，后台写完缓存，
    下一次请求即可命中。失败静默，不影响推荐。
    """
    try:
        from datetime import datetime
        data = _fetch_weather(city)
        if data and data.get("temp") is not None:
            _WEATHER_REFRESH_CACHE[session_id] = (
                datetime.now(), city, data.get("temp"), data.get("rain") or "未知",
                data.get("rain_probability"), data.get("source") or "realtime",
                data.get("temp_min"), data.get("temp_max"),
            )
    except Exception:
        pass
    finally:
        with _WEATHER_PREFETCH_LOCK:
            _WEATHER_PREFETCHING.discard(session_id)


def _refresh_session_weather(db: Session, session: ChatSession, user: User) -> None:
    """出方案前刷新会话天气（非阻塞版）。

    缓存命中（10 分钟内、同城）→ 直接写入 session，耗时≈0；
    未命中 → 提交后台线程预热，本次请求沿用 session 已有天气，不再同步等外网。
    这样把实测 1.3s 的外网延迟从主链路移除，代价是首次未命中时可能用会话旧温度
    （建会话时已拉过一次天气，通常已有值），后台补齐后下次即准。
    """
    from datetime import datetime, timedelta
    try:
        city = (getattr(user, "city", "") or getattr(session, "weather_city", "") or "").strip()
        if not city:
            return
        now = datetime.now()
        hit = _WEATHER_REFRESH_CACHE.get(session.session_id)
        if hit and now - hit[0] < timedelta(minutes=10) and hit[1] == city:
            # 兼容迁移前写入的 6 元旧缓存：缺 min/max 时留 None，不误判低温
            temp, rain, prob, source = hit[2], hit[3], hit[4], hit[5]
            session.weather_temp = temp
            session.weather_rain = rain or "未知"
            session.weather_rain_prob = prob
            session.weather_source = source
            if len(hit) >= 8:
                session.weather_temp_min = hit[6]
                session.weather_temp_max = hit[7]
            _remember_climate(session, cached_weather(city), city)
            return

        # 缓存未命中：默认交给后台线程预热，本次沿用 session 已有天气值。
        # 但最低温是 F017 低温夏装禁令的关键输入（实测「代表 22℃ / 最低 12℃」
        # 若缺 min，引擎回落到代表温度会把吊带放行）。因此会话缺 min/max 时
        # 同步补取一次天气，确保规则有真实早晚温差可用；正常有值时不吃外网延迟。
        if session.weather_temp_min is None or session.weather_temp_max is None:
            data = _fetch_weather(city)
            if data and data.get("temp") is not None:
                if data.get("temp_min") is not None:
                    session.weather_temp_min = data["temp_min"]
                if data.get("temp_max") is not None:
                    session.weather_temp_max = data["temp_max"]
                if session.weather_temp is None:
                    session.weather_temp = data["temp"]
                _WEATHER_REFRESH_CACHE[session.session_id] = (
                    datetime.now(), city, session.weather_temp,
                    data.get("rain") or "未知", data.get("rain_probability"),
                    data.get("source") or "realtime",
                    session.weather_temp_min, session.weather_temp_max,
                )
                _remember_climate(session, data, city)
                return

        with _WEATHER_PREFETCH_LOCK:
            if session.session_id not in _WEATHER_PREFETCHING:
                _WEATHER_PREFETCHING.add(session.session_id)
                threading.Thread(
                    target=_prefetch_weather_bg,
                    args=(session.session_id, city),
                    daemon=True,
                    name=f"weather-prefetch-{session.session_id[:8]}",
                ).start()
    except Exception:
        # 天气刷新失败不影响主链路：保留会话原有天气，引擎按已知/默认处理
        pass


def warm_home_cache(user_id: str | None = None) -> dict:
    """P0.5 启动预热：为指定用户（默认演示账号）预跑一次首页推荐并写入共享缓存。

    只在后台线程调用，不阻塞服务就绪；不创建 ChatSession、不写任何业务表，
    只复用与首页完全相同的天气/衣橱/画像口径构造 key 与 ctx，避免污染会话状态。
    天气取不到时跳过（不编造温度），缓存未命中时下一次真实请求照常计算。
    """
    stat = {"user_id": user_id, "status": "skip", "outfits": 0}
    if not recommend_cache.ENABLED:
        stat["reason"] = "cache_disabled"
        return stat
    db = None
    try:
        from app.db import SessionLocal
        db = SessionLocal()
        if user_id:
            user = db.query(User).filter(User.user_id == user_id).first()
        else:
            # 优先演示账号（与 seed_demo 的 username 对齐）；本地未跑 seed 时
            # 退而预热有衣橱的真实用户，避免预热形同虚设。
            user = db.query(User).filter(User.username == "wardrobe_demo").first()
            if not user:
                user = (db.query(User)
                        .join(ClothingItem, ClothingItem.user_id == User.user_id)
                        .order_by(ClothingItem.updated_at.desc()).first())
        if not user:
            stat["reason"] = "no_user"
            return stat
        stat["user_id"] = user.user_id
        city = (getattr(user, "city", "") or "").strip()
        if not city:
            stat["reason"] = "no_city"
            return stat
        # 与首页 create_session 同源：_fetch_weather(city) 的缓存快照
        data = _fetch_weather(city)
        if not data or data.get("temp") is None:
            stat["reason"] = "weather_unavailable"
            return stat
        items = db.query(ClothingItem).filter(ClothingItem.user_id == user.user_id).all()
        if not items:
            stat["reason"] = "empty_wardrobe"
            return stat
        item_dicts = _items_to_dicts(items)
        profile, source = utils.recommendation_profile(
            user.profile_prefs or {}, user.styles or [], item_dicts)
        # 构造与首页一致的伪 session（不落库）：scene=home、无临时偏好、shown 为空。
        # 气候快照必须与 create_session 同源，否则首页缓存键对不上、预热白跑。
        _warm_snap = _climate_snapshot(data, city)
        pseudo = SimpleNamespace(
            user_id=user.user_id,
            constraints=({"scene": "home", "climate": _warm_snap}
                         if _warm_snap is not None else {"scene": "home"}),
            shown_outfit_ids=[],
            weather_temp=data.get("temp"),
            weather_temp_min=data.get("temp_min"),
            weather_temp_max=data.get("temp_max"),
            weather_rain=data.get("rain") or "未知",
            weather_rain_prob=data.get("rain_probability"),
            weather_city=data.get("city") or city,
            temp_pref_color="",
            temp_pref_style="",
            occasion="",
        )
        key = _home_cache_key(user.user_id, items, pseudo, user, profile, {})
        if key is None:
            stat["reason"] = "key_rejected"
            return stat
        # 已命中则不重复跑 28s 引擎
        if _home_cache_get(key) is not None:
            stat["status"] = "already_cached"
            return stat
        ctx = _build_recommend_ctx(pseudo, user, item_dicts, profile, source)
        from app.agent.engine import RecommendEngine, rule_repo as _rule_repo
        _rule_repo.load()
        eng = RecommendEngine(_rule_repo)
        result = eng.recommend(ctx, item_dicts)
        outfits = result.get("outfits", [])
        content = f"为你推荐 {len(outfits)} 套搭配：" if outfits else "暂时没有满足条件的搭配。"
        _home_cache_put(key, outfits, content)
        stat.update(status="ok", outfits=len(outfits))
        _RECOMMEND_LOG.info("home_cache_warm user=%s city=%s outfits=%d",
                            user.user_id, city, len(outfits))
    except Exception as e:
        stat.update(status="error", reason=str(e)[:120])
        _RECOMMEND_LOG.warning("home_cache_warm failed: %s", e)
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
    return stat


@router.post("/session", response_model=schemas.APIResponse)
def create_session(req: schemas.ChatSessionCreate, request: Request, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == req.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")

    weather, weather_source = _resolve_weather(req.weather, user)
    # 首页今日穿搭（scene=home）是「天气驱动、不带场合」的独立机制；
    # 把场景标记存进 constraints，供 _run_recommend 把 ctx.occasion 置空。
    # 对话推荐（scene 空/chat）不写这个标记，保持「场合 + 天气」原机制。
    _initial_constraints: dict = {}
    if (req.scene or "") == "home":
        _initial_constraints["scene"] = "home"
    # 地域气候修正（灰度）：建会话即冻结气候快照，后续所有推荐读到同一份。
    _weather_dict = (weather.model_dump() if hasattr(weather, "model_dump")
                     else vars(weather) if weather is not None else None)
    _snap = _climate_snapshot(_weather_dict, weather.city if weather else (user.city or ""))
    if _snap is not None:
        _initial_constraints["climate"] = _snap
    session = ChatSession(
        session_id=utils.gen_id("s"),
        user_id=req.user_id,
        status="active",
        occasion=req.occasion or "",
        weather_city=weather.city if weather else (user.city or "福州"),
        # 天气未知必须落 NULL 而非 22.0：db.py 的 weather_temp 列有 default=22.0，
        # 显式传 None 会在 flush 时被 default 填成 22.0，导致「卡片显示无天气、
        # 推荐却按 22°C 出文案」的矛盾。用 sql_null() 绕过 default，如实保持未知。
        weather_temp=weather.temp if (weather and weather.temp is not None) else sql_null(),
        weather_temp_min=getattr(weather, "temp_min", None) if weather else None,
        weather_temp_max=getattr(weather, "temp_max", None) if weather else None,
        # 天气未知时写「未知」，不要伪装成「无降雨」影响雨天鞋履判断
        weather_rain=weather.rain if (weather and weather.rain) else "未知",
        weather_rain_prob=getattr(weather, "rain_probability", None) if weather else None,
        weather_source=weather_source,
        temp_pref_color=req.temp_pref.color if req.temp_pref else "",
        temp_pref_style=req.temp_pref.style if req.temp_pref else "",
        constraints=_initial_constraints,
        shown_outfit_ids=[],
        remaining_count=config.CHAT_SESSION_QUOTA,
    )
    db.add(session)
    db.commit()
    db.refresh(session)

    # 建会话时 _resolve_weather 已花 1.3s 拉过实时天气（或前端传入），顺手预热进缓存，
    # 这样第一条推荐消息命中缓存、不再重复打外网。仅 realtime/passed 且有 temp 才预热。
    if weather is not None and getattr(weather, "temp", None) is not None and weather_source in ("realtime", "passed"):
        try:
            from datetime import datetime
            _WEATHER_REFRESH_CACHE[session.session_id] = (
                datetime.now(), session.weather_city or (user.city or ""),
                weather.temp, getattr(weather, "rain", None) or "未知",
                getattr(weather, "rain_probability", None), weather_source,
                getattr(weather, "temp_min", None), getattr(weather, "temp_max", None),
            )
        except Exception:
            pass

    return ok(data=_session_to_response(session))


# ---------- 锁定方案 + 单品级改良 ----------
_REFINE_VERB = ("换成", "改成", "换一件", "换条", "换个", "换双", "替换", "不要这个", "换掉")
_ORDINAL = {"一": 1, "二": 2, "三": 3, "1": 1, "2": 2, "3": 3}

_CAT_WORDS = [
    ("连衣裙", "连衣裙"), ("裤子", "下装"), ("长裤", "下装"), ("短裤", "下装"), ("裙", "下装"),
    ("外套", "外套"), ("风衣", "外套"), ("大衣", "外套"), ("羽绒服", "外套"), ("夹克", "外套"),
    ("鞋", "鞋"), ("靴", "鞋"), ("板鞋", "鞋"), ("皮鞋", "鞋"), ("运动鞋", "鞋"),
    ("配饰", "配饰"), ("围巾", "配饰"), ("帽子", "配饰"), ("包", "配饰"), ("腰带", "配饰"),
    ("首饰", "配饰"), ("项链", "配饰"), ("手表", "配饰"), ("墨镜", "配饰"), ("手套", "配饰"),
    ("上衣", "上装"), ("上装", "上装"), ("T恤", "上装"), ("衬衫", "上装"), ("毛衣", "上装"),
    ("针织", "上装"), ("卫衣", "上装"),
]
# 细化到子品类：用户点名「换成裙子/短靴/风衣」时，替代也限定在同一子品类，
# 否则「换成裙子」会在「下装」里按保暖配色挑到另一条牛仔裤（Q17）。
_SUB_WORDS = (
    ("连衣裙", "连衣裙"),
    ("半身裙", "半身裙"), ("短裙", "半身裙"), ("长裙", "半身裙"), ("裙子", "半身裙"),
    ("阔腿裤", "阔腿裤"), ("直筒裤", "直筒裤"), ("工装裤", "工装裤"),
    ("短靴", "短靴"), ("帆布鞋", "帆布鞋"), ("板鞋", "板鞋"), ("运动鞋", "运动鞋"),
    ("风衣", "风衣"), ("羽绒服", "羽绒服"), ("皮衣", "皮衣"),
    ("帽子", "帽子"), ("围巾", "围巾"), ("项链", "项链"), ("墨镜", "墨镜"),
    ("托特包", "包包"), ("斜挎包", "包包"), ("单肩包", "包包"),
    ("链条包", "包包"), ("手提包", "包包"), ("包包", "包包"),
)
# 具体单品名 -> (大类, 子类)。2026-11-30 实测：「毛线帽怪怪的」「把毛线帽换掉」
# 过去既不在 _CAT_WORDS（只有「帽子」）也不在 _SUB_WORDS，结果被判成
# recommend/lock，重新出三套卡片。具体词必须优先于「配饰/帽子」这类泛词命中。
_REFINE_ITEM_WORDS = (
    ("毛线帽", "配饰", "帽子"), ("针织帽", "配饰", "帽子"), ("保暖帽", "配饰", "帽子"),
    ("棒球帽", "配饰", "帽子"), ("渔夫帽", "配饰", "帽子"), ("贝雷帽", "配饰", "帽子"),
    ("遮阳帽", "配饰", "帽子"),
    ("丝巾", "配饰", "围巾"), ("围脖", "配饰", "围巾"),
    ("皮带", "配饰", "腰带"),
    ("托特包", "配饰", "包包"), ("斜挎包", "配饰", "包包"),
    ("单肩包", "配饰", "包包"), ("链条包", "配饰", "包包"),
    ("手提包", "配饰", "包包"), ("背包", "配饰", "包包"), ("包", "配饰", "包包"),
    ("耳环", "配饰", "耳环"), ("戒指", "配饰", "戒指"), ("手链", "配饰", "手链"),
    ("手套", "配饰", "手套"), ("耳罩", "配饰", "耳罩"),
    ("乐福鞋", "鞋", "乐福鞋"), ("靴子", "鞋", "靴子"), ("拖鞋", "鞋", "拖鞋"),
    ("凉鞋", "鞋", "凉鞋"), ("针织衫", "上装", "针织衫"),
)
# 这些是泛类名，不能当「点名哪一件」的 name_hint（「黑色毛线帽」不含「帽子」）
_GENERIC_ITEM_HINTS = {"帽子", "围巾", "腰带", "包", "配饰", "鞋", "上装", "下装", "外套"}
# 吐槽某单品 = 换掉它：「这帽子不太搭」「鞋太丑了」不必明说「换」也算单品级微调。
# 必须是**单数/具体单品**的否定；「这些都不喜欢/换一批」由 _detect_reject 先行拦截。
_ITEM_DISLIKE = ("不搭", "不太搭", "不好看", "不好看", "不协调", "突兀", "太丑", "难看",
                 "不喜欢这个", "不喜欢这", "不满意这个", "怪怪的", "违和", "不顺眼",
                 "太正式", "太休闲", "太花", "太素", "太土", "太成熟", "太幼稚", "太夸张")


def _detect_refine(text: str):
    """识别「对某套满意，只想改某个单品」的意图。返回 {"index", "category"} 或 None。

    两条路径：
    1. 明确换的动词 + 品类词：「第二套把鞋换成靴子」「换个帽子」
    2. 否定某具体单品（含锁定时）：「这个帽子好像不太搭」= 换掉帽子
    """
    t = (text or "").strip()
    if not t:
        return None
    cat = None
    sub = None
    name_hint = None
    # 长词优先：「把毛线帽换成其他配饰」要先认出毛线帽，不能被「配饰」抢走子类。
    for word, mapped_cat, mapped_sub in sorted(_REFINE_ITEM_WORDS, key=lambda x: len(x[0]), reverse=True):
        if word in t:
            cat, sub = mapped_cat, mapped_sub
            name_hint = None if word in _GENERIC_ITEM_HINTS else word
            break
    if cat is None:
        for word, mapped in _CAT_WORDS:
            if word in t:
                cat = mapped
                break
    if not cat:
        return None

    has_verb = any(v in t for v in _REFINE_VERB)
    has_dislike = any(v in t for v in _ITEM_DISLIKE)
    # 整批否定（都不喜欢/换一批）不是单品微调，交给 reject。
    # 注意不能用 _detect_reject——它含「不好看/太丑」，那些在单品语境下正是 refine。
    _BATCH_REJECT = ("都不喜欢", "都不满意", "都不行", "这几套都不", "这些都不",
                     "换一批", "重新推荐", "重新搭", "重来", "不要这些", "别推这些")
    if any(v in t for v in _BATCH_REJECT):
        return None
    if not (has_verb or has_dislike):
        return None

    idx = None
    # 方案 2 / 第 2 套 / LOOK 2 / 第二套
    m = re.search(r"(?:方案|第)\s*([1-3一二三])\s*(?:套|个)?", t) or re.search(r"look\s*([1-3])", t, re.I)
    if m:
        key = m.group(1)
        idx = _ORDINAL.get(key)
    if sub is None:
        sub = next((mapped for word, mapped in _SUB_WORDS if word in t), None)
    return {"index": idx, "category": cat, "sub_category": sub, "name_hint": name_hint}


# ---------- 对话式锁定某套 + 追加单品 ----------
# 用户不点卡片上的按钮，而是在对话里说「第1套不错 / 就选这套 / 我挺喜欢第二套」，
# 这类话要识别为锁定，把那一套单独调出来，后续微调都基于它。
_LOCK_WORDS = ("喜欢", "满意", "中意", "看好", "选中", "就选", "就要", "定了",
               "就用这", "就这套", "就它", "这套不错", "这套好", "这个不错", "这个好",
               "套不错", "套好", "可以就要", "就定", "选这个", "要这个")
_ADD_VERBS = ("加个", "加一件", "加一双", "加条", "加一顶", "加一块", "加上",
              "添个", "添一件", "添条", "添件", "配个", "配一件", "配条",
              "来个", "搭个", "来一件", "搭一件")

# 时尚资讯：用户想了解趋势/热门色/风格，重点不是搭配自己的衣橱。
_TREND_WORDS = ("流行", "趋势", "时尚", "热门穿搭", "热门色", "流行色", "今年穿",
                "这季", "本季", "时装周", "什么风格火", "穿搭风格", "穿搭资讯",
                "最近火", "现在流行", "潮流")


def _detect_trend(text: str) -> bool:
    """识别「想了解时尚资讯」话语。要搭配自己的衣橱不算（走 recommend）。"""
    t = (text or "").strip()
    if not t:
        return False
    # 明确要方案的词优先排除：「今天穿什么」「帮我搭」即使带「流行」也要出卡片
    if _has_recommend_signal(t):
        return False
    return any(w in t for w in _TREND_WORDS)


# 中文问题 -> 标签同义词扩展。用于把「今年流行什么颜色」映射到采集时打的英文来源标签。
_TREND_TAG_SYNONYMS: dict[str, tuple[str, ...]] = {
    # 泛问：问「流行什么颜色/风格/单品」时展开为整个类别，而不是落空取最新
    # 泛问「潮流趋势/最近流行什么」：展开成颜色+风格+单品代表词，避免落空只取最新两张图
    "潮流趋势": ("酒红", "奶油色", "黑色", "极简风", "老钱风", "通勤", "针织", "包袋", "春季"),
    "最近流行": ("酒红", "奶油色", "黑色", "极简风", "老钱风", "通勤", "针织", "包袋", "春季"),
    "流行什么": ("酒红", "奶油色", "黑色", "极简风", "老钱风", "通勤", "针织", "包袋", "春季"),
    "什么颜色": ("红色", "酒红", "粉色", "橙色", "黄色", "绿色", "蓝色",
                 "紫色", "棕色", "灰色", "白色", "奶油色", "米色", "黑色", "中性色"),
    "哪个颜色": ("红色", "酒红", "粉色", "橙色", "黄色", "绿色", "蓝色",
                 "紫色", "棕色", "灰色", "白色", "奶油色", "米色", "黑色", "中性色"),
    "流行色": ("红色", "酒红", "粉色", "橙色", "黄色", "绿色", "蓝色",
               "紫色", "棕色", "灰色", "白色", "奶油色", "米色", "黑色", "中性色"),
    "什么风格": ("极简风", "老钱风", "复古风", "街头风", "浪漫风", "运动风", "波西米亚", "暗黑风"),
    "哪种风格": ("极简风", "老钱风", "复古风", "街头风", "浪漫风", "运动风", "波西米亚", "暗黑风"),
    "什么单品": ("针织", "毛衣", "牛仔", "外套", "西装", "连衣裙", "半裙", "鞋履", "包袋", "配饰"),
    "哪些单品": ("针织", "毛衣", "牛仔", "外套", "西装", "连衣裙", "半裙", "鞋履", "包袋", "配饰"),
    "红": ("红色", "酒红"), "粉": ("粉色",), "橙": ("橙色",), "黄": ("黄色",),
    "绿": ("绿色",), "蓝": ("蓝色", "牛仔"), "紫": ("紫色",), "棕": ("棕色", "美拉德"),
    "灰": ("灰色",), "白": ("白色", "奶油色"), "黑": ("黑色",), "米": ("米色", "中性色"),
    "奶油": ("奶油色", "米色"), "美拉德": ("棕色", "美拉德"), "多巴胺": ("黄色", "粉色", "橙色"),
    "针织": ("针织", "毛衣"), "牛仔": ("牛仔", "蓝色"), "西装": ("西装", "通勤"),
    "通勤": ("通勤", "西装"), "外套": ("外套", "西装"), "裙": ("连衣裙", "半裙"),
    "鞋": ("鞋履",), "包": ("包袋",), "首饰": ("首饰", "配饰"), "配饰": ("配饰",),
    "复古": ("复古风",), "极简": ("极简风", "老钱风"), "老钱": ("老钱风", "极简风"),
    "运动": ("运动风",), "街头": ("街头风",), "浪漫": ("浪漫风", "印花"),
    "度假": ("度假风",), "婚礼": ("婚礼",), "红毯": ("明星红毯",),
    "秋": ("秋季",), "冬": ("冬季",), "春": ("春季",), "夏": ("夏季",),
}


def _trend_query_tags(text: str) -> list[str]:
    """从中文问题里抽出用于匹配灵感图的中文标签。"""
    t = (text or "")
    tags: list[str] = []
    for key, syn in _TREND_TAG_SYNONYMS.items():
        if key in t:
            for s in syn:
                if s not in tags:
                    tags.append(s)
    # 用户直接说出完整标签（如「想看针织」）
    for known in {s for group in _TREND_TAG_SYNONYMS.values() for s in group}:
        if known in t and known not in tags:
            tags.append(known)
    return tags


# 离线趋势兜底：模型不可用（欠费/超时/无 key）时，从已采集的中文趋势卡里组织回答。
# 只复述资讯库里已有的 zh_title/zh_summary，不二次编造趋势结论。
_TREND_OFFLINE_GROUPS = (
    ("流行色", ("红", "粉", "橙", "黄", "绿", "蓝", "紫", "棕", "灰", "白", "黑",
              "米", "奶油", "美拉德", "中性色")),
    ("热门单品", ("针织", "毛衣", "牛仔", "外套", "西装", "风衣", "衬衫", "裙", "裤",
                "鞋履", "包袋", "首饰", "配饰", "上装", "下装")),
    ("风格方向", ("风", "通勤", "度假", "婚礼", "节日", "时装周", "极简", "老钱", "复古", "运动")),
)


def _trend_offline_group(tag: str) -> str:
    for name, words in _TREND_OFFLINE_GROUPS:
        if any(w in tag for w in words):
            return name
    return "搭配灵感"


def _trend_offline_text(rows, query: str, tags: list[str]) -> str:
    """用本地中文趋势卡生成回答。rows 为 FashionInspo 列表。

    命中用户问题的标签优先；泛问取近期条目。分组呈现，文案只来自库内已有内容。
    """
    usable = [r for r in rows if (getattr(r, "zh_title", "") or "").strip()
              and (getattr(r, "zh_summary", "") or "").strip()]
    if not usable:
        return ("我这边暂时没有采集到可用的潮流资讯，没法给你具体的趋势方向。"
                "可以换个具体一点的问题，比如「今年流行什么颜色」或「通勤怎么穿显高级」，"
                "我会基于穿搭知识帮你分析。")

    scored = []
    for i, r in enumerate(usable):
        hit = sum(1 for t in tags if t in (r.tags or []))
        scored.append((hit, -i, r))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    picked = scored[:12]

    buckets: dict[str, list[str]] = {}
    seen: set[str] = set()
    for hit, _, r in picked:
        title = r.zh_title.strip()
        if title in seen:
            continue
        seen.add(title)
        # 按「流行色→热门单品→风格方向」的固定优先级归类，不能按标签在句子里的先后，
        # 否则「通勤阔腿裤」会因为先出现「通勤」被塞进风格组。
        candidates = [t for t in (r.tags or []) if t in tags] or list(r.tags or [])
        group = next((name for name in
                      [g[0] for g in _TREND_OFFLINE_GROUPS] + ["搭配灵感"]
                      if any(_trend_offline_group(t) == name for t in candidates)), "搭配灵感")
        summary = r.zh_summary.strip().rstrip("。")
        # 命中用户问题的条目排前；泛问取来的近期条目只作补充。
        buckets.setdefault(group, []).append((0 if hit > 0 else 1,
                                              f"• {title}：{summary}。"))

    order = [name for name, _ in _TREND_OFFLINE_GROUPS] + ["搭配灵感"]
    parts: list[str] = []
    for name in order:
        lines = sorted(buckets.get(name) or [], key=lambda x: x[0])
        if lines:
            parts.append(f"**{name}**\n\n" + "\n".join(text for _, text in lines[:3]))

    _realtime = any(w in (query or "") for w in ("今天", "这周", "实时", "热搜", "最近", "当下"))
    any_hit = any(hit > 0 for hit, _, _ in picked)
    if tags and not any_hit:
        lead = (f"资讯库里暂时没有严格匹配「{'、'.join(tags[:3])}」的趋势卡，"
                "不能瞎编。先给你近期采集到的几个方向参考：")
    elif _realtime:
        lead = "我查不到此刻的实时榜单，不过从近期采集到的时尚资讯看，有几个方向值得留意："
    else:
        lead = "从近期采集到的时尚资讯看，有几个方向值得留意："
    tail = "\n\n以上来自近期时尚资讯，具体怎么穿还要看你的衣橱和天气。"
    return lead + "\n\n" + "\n\n".join(parts) + tail


def _query_gender(text: str) -> str | None:
    """从问题里抽性别指向：male / female / None（中性不筛）。

    只在明确说出男/女时过滤，避免「男生穿搭」错配女模特图这类图文不符。
    """
    t = (text or "").lower()
    if any(w in t for w in ("男生", "男士", "男人", "男装", "男性", "男士穿搭", "男孩子", "men's", "menswear", "for men")):
        return "male"
    if any(w in t for w in ("女生", "女士", "女人", "女装", "女性", "女孩子", "women's", "womenswear", "for women")):
        return "female"
    return None


# 性别判定：标题/摘要/标签里出现强性别词即归类，冲突时女装词优先（采集源以女装为主，宁缺勿错配）
_MALE_HINT = re.compile(
    r"menswear|men'?s|men\b|male|gentleman|^\bhis\b|\bhis\b|guy|boys|tailoring"
    r"|tom ford|dsquared2|suit", re.I)
_FEMALE_HINT = re.compile(
    r"women|woman|female|ladies|lady|bride|bridal|wedding"
    r"|dress|skirt|manicure|makeup|lipstick|heels|feminine|her\b|she\b|girls", re.I)


def _inspo_gender(r) -> str | None:
    """单条灵感图的性别：male / female / None（不确定）。"""
    text = " ".join(str(x or "") for x in (r.title, r.summary, " ".join(r.tags or [])))
    male = bool(_MALE_HINT.search(text))
    female = bool(_FEMALE_HINT.search(text))
    if female and not male:
        return "female"
    if male and not female:
        return "male"
    return None


def _trend_images(db: Session, query: str, user_id: str) -> dict:
    """装配双栏图片：左栏=采集到的时尚资讯灵感图，右栏=衣橱里真实可穿的单品。

    问「男生/女士穿搭」时左栏只取对应性别的图；库里没有对应性别图时
    宁可留空，也不塞相反性别的模特图（图文不符比没图更糟）。
    两栏都失败/为空时返回空列表，前端只显示文字，不影响主回答。
    """
    result: dict[str, list[dict]] = {"inspo": [], "wardrobe": []}
    tags = _trend_query_tags(query)
    gender = _query_gender(query)

    try:
        rows = (db.query(FashionInspo)
                  .order_by(FashionInspo.fetched_at.desc())
                  .limit(120).all())
        if gender:
            # 强过滤：只保留同性别 + 不确定的中性图；明确相反性别的一律排除
            opposite = "female" if gender == "male" else "male"
            rows = [r for r in rows if _inspo_gender(r) != opposite]
        scored: list[tuple[int, int, FashionInspo]] = []
        for i, r in enumerate(rows):
            hit = sum(1 for t in tags if t in (r.tags or []))
            # 同分时新的优先；没命中标签时也带一批最新图兜底
            scored.append((hit, -i, r))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        # 命中的优先；命中不足 2 张时只补 1~2 张近期图，并标记「近期」避免图文脱节
        matched = [x for x in scored if x[0] > 0][:4]
        if len(matched) < 2:
            recent = [x for x in scored if x[0] == 0][:2 - len(matched)]
            matched = matched + recent
        for hit, _, r in matched:
            result["inspo"].append({
                "title": r.title, "image": r.image_path, "link": r.link,
                "source": {
                    "vogue": "VOGUE", "elle": "ELLE", "bazaar": "BAZAAR",
                    "cosmo": "COSMO", "marieclaire": "MARIE CLAIRE",
                    "fashionista": "FASHIONISTA", "refinery29": "REFINERY29",
                    "guardian": "THE GUARDIAN", "highsnobiety": "HIGHNOBIETY",
                }.get((r.source or "").lower(), (r.source or "TREND").upper()),
                "tags": (r.tags or [])[:4],
                "match": bool(hit > 0),
            })
    except Exception:
        pass

    try:
        items = (db.query(ClothingItem)
                   .filter(ClothingItem.user_id == user_id)
                   .filter(ClothingItem.image_url != "")
                   .all())
        scored_items: list[tuple[int, ClothingItem]] = []
        for it in items:
            hay = " ".join(str(x or "") for x in (
                it.color, it.style, it.category, it.sub_category,
                it.name, " ".join(it.tags or []),
            ))
            hit = sum(1 for t in tags if t in hay)
            scored_items.append((hit, it))
        scored_items.sort(key=lambda x: x[0], reverse=True)
        for _, it in scored_items[:4]:
            result["wardrobe"].append({
                "name": it.name, "image": it.image_url,
                "color": it.color or "", "category": it.category or "",
            })
    except Exception:
        pass

    return result


def _extract_outfit_index(text: str) -> int | None:
    """从「第2套 / 方案一 / look 3」抽套号，无号返回 None。"""
    m = re.search(r"(?:第|方案|look|LOOK)\s*([1-3一二三])\s*(?:套|个)?", text)
    return _ORDINAL.get(m.group(1)) if m else None


def _detect_lock(text: str) -> dict | None:
    """识别「锁定某套」话语，返回 {"index": n} 或 None。

    必须有明确锁定词；单独一句「不错」不算，避免误伤。
    「都不喜欢」由 _detect_reject 先行拦截，不会进这里。
    """
    t = (text or "").strip()
    if not t or _detect_reject(t):
        return None
    # 指代「这套/这个」：有套号取套号，没有默认第 1 套
    idx = _extract_outfit_index(t)
    # 「就第一套」「就要第二套」「用第1套」：套号 + 采纳语气也是锁定，
    # 过去只认 _LOCK_WORDS 里的固定短语，这类短指令被判成喊别人名字。
    if idx is not None and any(w in t for w in ("就", "要", "用", "选", "定", "来", "这套")):
        return {"index": idx}
    if not any(w in t for w in _LOCK_WORDS):
        return None
    return {"index": idx or 1}


def _detect_add(text: str) -> dict | None:
    """识别「在锁定套上加一件某品类」，返回 {"category": ...} 或 None。"""
    t = (text or "").strip()
    if not t or not any(v in t for v in _ADD_VERBS):
        return None
    for word, mapped in _CAT_WORDS:
        if word in t:
            return {"category": mapped}
    return None


# 2026-12-01 Vivian 拍板：「整体颜色有些单调」是换色微调，必须直接换 SKU，
# 不能回「请输入推荐」（界面根本没有推荐按钮），也不能重新出三套。
_RECOLOR_SIGNALS = (
    "颜色单调", "色彩单调", "颜色有些单调", "色调单调", "太单调", "颜色单一",
    "色系单一", "没颜色", "颜色太素", "太素了", "一身黑", "全黑", "都是黑的",
    "颜色太深", "太暗", "沉闷", "颜色太花", "太花", "太艳", "太亮",
    "换个颜色", "换点颜色", "换颜色", "换个色系", "调整色调", "整体色调",
    "色调", "颜色丰富", "亮点", "亮一点", "鲜亮", "明亮一点", "素一点",
    "柔和一点", "清爽一点", "换色",
)
_RECOLOR_LIGHT = ("太深", "太暗", "沉闷", "亮一点", "亮点", "鲜亮", "明亮一点", "颜色丰富")
_RECOLOR_DARK = ("太花", "太艳", "太亮", "素一点")
_RECOLOR_SOFT = ("柔和", "温柔", "清爽")
_COLOR_FAMILIES = ("黑", "白", "灰", "红", "蓝", "绿", "黄", "棕", "米", "粉", "紫", "卡其")


def _detect_recolor(text: str) -> dict | None:
    """识别「换色/改色调」类微调，返回 {"tone": ..., "colors": [...]}。"""
    t = (text or "").strip()
    if not t:
        return None
    # 反事实询问不是换色指令：「如果换成黑色会怎样」要的是对比分析，
    # 不能被「换成黑色」抢走。与 _classify_intent_rules 的 compare 判定同源。
    if any(w in t for w in ("会怎样", "怎么样", "对比", "比较一下", "如果换", "会不会")):
        return None
    # 「不要黑色」是排除色约束，走既有 exclude_color 链路，别被换色抢走
    if any(v in t for v in ("不要", "排除", "别用", "别要")) and any(
            c in t for c in _COLOR_FAMILIES):
        return None
    named = re.search(r"(?:换|改)(?:成|为)?\s*(" + "|".join(_COLOR_FAMILIES)
                      + r")(?:色|系)?", t)
    if not named and not any(w in t for w in _RECOLOR_SIGNALS):
        return None
    tone = "丰富"
    if any(w in t for w in _RECOLOR_LIGHT):
        tone = "亮色"
    elif any(w in t for w in _RECOLOR_DARK):
        tone = "暗色"
    elif any(w in t for w in _RECOLOR_SOFT):
        tone = "柔和"
    colors = [named.group(1)] if named else [c for c in _COLOR_FAMILIES if c in t]
    return {"tone": tone, "colors": colors}


_BARE_RECOMMEND = ("推荐", "再推荐", "给我推荐", "推荐一套", "推荐几套",
                   "帮我推荐", "来一套", "搭一套", "给我搭一套", "再来一套")


def _is_bare_recommend(text: str) -> bool:
    """裸「推荐」按钮式输入：必须走推荐链路，不能被 LLM 判成域外。"""
    s = re.sub(r"[\s，,。！!？?~～、：:；;]", "", (text or "").strip())
    return s in _BARE_RECOMMEND


def _current_outfit(db: Session, session):
    """取当前正在讨论的方案：优先锁定套，否则最近一轮推荐的第一套。

    裁决器需要它做指代消解——「那顶黑的」「毛线帽」必须映射到方案里的真实单品。
    """
    cons = session.constraints or {}
    locked = cons.get("locked_outfit")
    if locked:
        return locked
    msg = (db.query(ChatMessage)
           .filter(ChatMessage.session_id == session.session_id,
                   ChatMessage.role == "agent",
                   ChatMessage.action.in_(["recommend", "refine", "augment", "lock"]))
           .order_by(ChatMessage.created_at.desc()).first())
    outfits = (msg.payload or {}).get("outfits") or [] if msg else []
    return outfits[0] if outfits else None


def _routing_context(outfit) -> str:
    """把当前方案压成给裁决器的短上下文，模型据此做指代消解。"""
    if not outfit:
        return ""
    lines = []
    for it in (outfit.get("items") or [])[:8]:
        name = it.get("name") or ""
        if not name:
            continue
        cat = it.get("category") or ""
        lines.append(f"- {name}（{cat}）")
    return "\n".join(lines)


def _resolve_ref_in_outfit(db: Session, user_id: str, outfit, ref: str):
    """把用户指代解析成方案内真实单品。 nl 指代 → 精确名 > 包含 > 品类/子类。

    只在该方案内找，绝不从衣橱别处捞一件——否则「这套里没有毛线帽」
    会被悄悄换成衣橱里另一顶，用户看到的还是莫名其妙的替换。
    """
    if not ref or not outfit:
        return None
    items = outfit.get("items") or []
    ids = [it.get("item_id") for it in items if it.get("item_id")]
    if not ids:
        return None
    rows = (db.query(ClothingItem)
            .filter(ClothingItem.user_id == user_id, ClothingItem.item_id.in_(ids)).all())
    by_id = {r.item_id: r for r in rows}

    def pack(r):
        return {"name": r.name, "category": r.category, "sub_category": r.sub_category}

    for it in items:
        r = by_id.get(it.get("item_id"))
        if r and r.name and r.name == ref:
            return pack(r)
    for it in items:
        r = by_id.get(it.get("item_id"))
        if r and r.name and (ref in r.name or r.name in ref):
            return pack(r)
    for it in items:
        r = by_id.get(it.get("item_id"))
        if r and (ref == (r.sub_category or "") or ref == (r.category or "")):
            return pack(r)
    return None


_CAT_CHARS = set("帽鞋裤裙衣巾包衫袜")
_SLOT_STOP_CHARS = set("的一件那个这顶条双只看不错有点感觉还是颜色挺搭怪")


def _ref_supported(text: str, ref: str) -> bool:
    """用户原话是否给这个指代提供了字面支撑。

    不靠模型自觉——模型会把不存在的「毛线帽」硬套到方案里唯一的围巾上。
    用户明确说了品类字（帽/鞋/围巾…）时，解析出的单品必须同品类且另有共同实词；
    只说「那顶黑的」这类无品类指代时，允许按颜色/特征字解析。
    """
    a = {c for c in (text or "") if "\u4e00" <= c <= "\u9fff"} - _SLOT_STOP_CHARS
    b = {c for c in (ref or "") if "\u4e00" <= c <= "\u9fff"} - _SLOT_STOP_CHARS
    common = a & b
    if not common:
        return False
    said_cat = a & _CAT_CHARS
    if said_cat:
        if not (said_cat & b):
            return False
        # 用户点名了具体款（毛线帽）而候选是另一款（棒球帽）时，
        # 具体款实词必须出现在指代里，否则仍是错误解析。
        for word, _, _ in _REFINE_ITEM_WORDS:
            if word in _GENERIC_ITEM_HINTS or word not in (text or "") or word in (ref or ""):
                continue
            distinctive = {c for c in word if c not in _CAT_CHARS and c not in _SLOT_STOP_CHARS}
            if distinctive and not (distinctive & b):
                return False
        # 2026-12-01：「换个包」指代「黑色托特包（配饰）」曾在这里被拒——
        # 用户只说品类字，单品名自带「托特/斜挎」等实词，属于有效指代。
        return (bool(common - _CAT_CHARS)
                or len(said_cat & b) >= 2
                or len(b - _CAT_CHARS) >= 2)
    return True


def _merge_llm_slots(payload: dict, action: str, slots: dict,
                     db: Session, user_id: str, outfit) -> dict:
    """把 LLM 槽位落到 payload；本地词表结果作底，槽位只在有证据时覆盖。"""
    if not slots:
        return payload
    out = dict(payload)
    idx = slots.get("index")
    if action == "refine":
        info = dict(out.get("refine") or {})
        ref = slots.get("target_ref")
        unresolved = slots.get("unresolved_ref") or ref
        resolved = _resolve_ref_in_outfit(db, user_id, outfit, ref) if ref else None
        # 字面支撑校验：模型把「毛线帽」硬套成围巾时，拒绝采信
        if resolved and ref and not _ref_supported(out.get("text", ""), ref):
            resolved = None
            unresolved = unresolved if unresolved != ref else (slots.get("target_ref") or ref)
        if resolved:
            info.update({"category": resolved["category"],
                         "sub_category": resolved["sub_category"],
                         "name_hint": resolved["name"]})
            info.pop("unresolved_ref", None)
        elif unresolved:
            # 方案里没有这件：透传原话给引擎，明确提示，不静默换成别的
            info.update({"category": info.get("category") or "配饰",
                         "name_hint": unresolved})
        if idx and not info.get("index"):
            info["index"] = idx
        out["refine"] = info
    elif action == "augment":
        info = dict(out.get("augment") or {})
        if idx and not info.get("index"):
            info["index"] = idx
        out["augment"] = info
    elif action in ("lock", "accept"):
        info = dict(out.get("lock") or {})
        if idx and not info.get("index"):
            info["index"] = idx
        out["lock"] = info
    elif action == "travel":
        text = out.get("text", "")
        # 模型抽到城市但原文没写（「去那边玩三天穿什么」）时补进文本，复用既有解析
        if slots.get("city") and not _extract_dest_city(text):
            out["text"] = f"{slots['city']} {text}".strip()
        if slots.get("days"):
            out["travel_days"] = slots["days"]
    return out


def _load_base_outfit(db: Session, session, index):
    """取出会话中最近一轮推荐的第 index 套（默认第 1 套）。

    若会话已锁定某套（constraints.locked_outfit），优先返回锁定的那套——
    用户说「就这套，加个配饰」时必须接着这一套改，而不是最近一轮的第 1 套。
    """
    cons = session.constraints or {}
    locked = cons.get("locked_outfit")
    # 有锁定套且用户没指定别的套号（或指定的就是第1套=默认锁定套）时沿用锁定态。
    # 用户明确说「第二套」时仍走历史，避免把锁定的第1套硬塞给第二套。
    if locked and (index is None or index == 1):
        return locked
    msgs = db.query(ChatMessage).filter(
        ChatMessage.session_id == session.session_id,
        ChatMessage.action.in_(["recommend", "refine", "augment", "lock"]),
    ).order_by(ChatMessage.created_at.desc()).all()
    for m in msgs:
        outfits = (m.payload or {}).get("outfits") or []
        if not outfits:
            continue
        i = max(0, min((index or 1) - 1, len(outfits) - 1))
        return outfits[i]
    return None


def _item_dicts(db: Session, user_id: str) -> list[dict]:
    """衣橱单品 -> 引擎输入结构。"""
    rows = db.query(ClothingItem).filter(ClothingItem.user_id == user_id).all()
    return [{
        "item_id": i.item_id, "name": i.name, "category": i.category,
        "sub_category": i.sub_category, "color": i.color,
        "color_brightness": i.color_brightness, "season": i.season,
        "fit_snug": i.fit_snug, "fit_silhouette": i.fit_silhouette,
        "fabric": i.fabric, "style": i.style, "occasion": i.occasion or [],
        "warmth_level": i.warmth_level, "formality_level": i.formality_level,
        "image_url": i.image_url, "tags": i.tags or [],
    } for i in rows]


def _closet_inventory_context(items: list[dict]) -> list[str]:
    """构造给 LLM 的衣橱上下文：分类统计 + 逐件清单 + 检索判断规则。

    旧实现只把「上衣18件、下装10件」这类统计塞进上下文，模型因此回答
    「看不到每件单品的具体名称」。用户问「衣橱里有没有某件衣服」时必须能
    检索到具体单品，故逐件列出名称/品类/子品类/颜色/风格/季节。
    """
    if not items:
        return []
    cats: dict[str, int] = {}
    for it in items:
        cat = it.get("category") or "其他"
        cats[cat] = cats.get(cat, 0) + 1
    lines = [
        f"用户衣橱共 {len(items)} 件："
        + "、".join(f"{k}{v}件" for k, v in cats.items()),
        "【衣橱单品清单：你能完整查看用户衣橱；用户问有没有某件衣服时，必须逐件检索本清单】",
    ]
    for idx, it in enumerate(items[:80], start=1):
        name = str(it.get("name") or "").strip()
        if not name:
            name = str(it.get("color") or "") + str(it.get("sub_category") or "单品")
        meta: list[str] = []
        cat, sub = it.get("category"), it.get("sub_category")
        if cat or sub:
            meta.append("/".join(str(x) for x in (cat, sub) if x))
        for key in ("color", "style", "season", "fabric"):
            val = it.get(key)
            if val and str(val) not in ("未知", "四季"):
                meta.append(str(val))
        line = f"{idx}. {name}"
        if meta:
            line += "｜" + "｜".join(meta)
        lines.append(line)
    if len(items) > 80:
        lines.append(f"（以上仅列出前 80 件，衣橱共 {len(items)} 件）")
    lines.append(
        "检索判断规则：名称/品类/子品类/颜色明确对应就说「有」并列出是哪几件；"
        "只有同品类或相近颜色/款式、记录缺少领型等细节时说「有相近的/疑似有」并说明依据；"
        "确实没有才说没有。不要回答「看不到具体单品」「只能看到总数」。"
    )
    return lines


def _make_ctx(session, user) -> RecommendContext:
    """按会话状态构造推荐上下文（与 _run_recommend 保持一致）。"""
    return RecommendContext(
        user_id=session.user_id,
        occasion=session.occasion,
        weather_temp=session.weather_temp,
        weather_temp_min=getattr(session, "weather_temp_min", None),
        weather_temp_max=getattr(session, "weather_temp_max", None),
        weather_rain=session.weather_rain,
        weather_rain_prob=getattr(session, "weather_rain_prob", None),
        climate=(session.constraints or {}).get("climate"),
        temp_pref={"color": session.temp_pref_color, "style": session.temp_pref_style}
        if (session.temp_pref_color or session.temp_pref_style) else {},
        constraints=session.constraints or {},
        shown_outfit_ids=session.shown_outfit_ids or [],
        rejected_cores=(session.constraints or {}).get("rejected_cores") or [],
        body_shape=user.body_shape or "匀称",
        long_term_prefs={
            "color": user.pref_color, "style": user.pref_style,
            "comfort": user.pref_comfort, "occasion": user.pref_occasion,
            "fabric": user.pref_fabric,
        },
        user_profile=utils.effective_profile(user.profile_prefs or {}),
    )


@router.post("/{session_id}/message", response_model=schemas.APIResponse)
def send_message(session_id: str, req: schemas.ChatMessagePayload, request: Request, db: Session = Depends(get_db)):
    session = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    security.assert_owner(session.user_id, request)
    if session.status == "ended":
        raise HTTPException(status_code=400, detail="会话已结束")

    user = db.query(User).filter(User.user_id == session.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")

    action = req.action
    payload = req.payload or {}

    # 上一轮刚问过澄清：这一句就是回答，不能被意图分流抢先判成域外拒答。
    # 「旅游」「看演唱会」都不含穿搭词，裸分类必挂，必须先放行给回收段。
    _awaiting_clarify = bool((session.constraints or {}).get("clarify_pending"))

    # 1.5 意图分流收到后端单点：前端只传原文（action="auto"）时由后端统一判定
    # 固定名字呼唤 / 人设问答走预设答案，不参与关键词或 LLM 分类。
    preset_answer = _preset_answer(payload.get("text", ""))
    other_name_call = _detect_other_name_call(payload.get("text", ""))
    llm_slots: dict = {}
    routing_outfit = None

    def classify_with_outfit():
        """带当前方案上下文裁决——指代消解的关键入口。"""
        nonlocal llm_slots, routing_outfit
        routing_outfit = _current_outfit(db, session)
        verdict = _classify_verdict(payload.get("text", ""), _routing_context(routing_outfit))
        llm_slots = verdict.get("slots") or {}
        return verdict["intent"]

    if _awaiting_clarify and action == "auto":
        # 正在等澄清回答：跳过预设/呼唤/域外三类短路，原文先当回答处理。
        # 例外①：点名单品吐槽（「毛线帽怪怪的」）是微调，不能当场合回答后重出三套。
        # 例外②：用户改口给出带目的地的旅游请求（「后天去北京出差穿什么」），
        #        该切回旅游链路，不能被当成一个「出差」场合回答掉。
        _now_text = payload.get("text", "")
        action = (classify_with_outfit()
                  if (_detect_refine(_now_text)
                      or (_detect_travel(_now_text) and _extract_dest_city(_now_text)))
                  else "free_text")
    elif preset_answer:
        action = "persona"
    elif other_name_call:
        action = "off_topic"
    elif action == "auto":
        # 性能短路：明确的首次穿搭方案请求无需 LLM 裁决意图，直接判 recommend，
        # 省一次 classify 往返（约 0.85s）。条件极保守，见 _fast_recommend。
        if _fast_recommend(payload.get("text", "")):
            action = "recommend"
        else:
            action = classify_with_outfit()
        if _awaiting_clarify and action in ("off_topic", "knowledge", "free_text", "echo"):
            action = "free_text"
        # 能力白名单门禁：本地没明确在域/域外的模糊问题，让 LLM 按五项能力判一次。
        # 只拦「准备走知识问答/echo」这类会硬答的分支，结构化动作已由本地规则锁定。
        if (action in ("knowledge", "free_text") and not _awaiting_clarify
                and _domain_allows(payload.get("text", "")) is False):
            action = "off_topic"

    # 本地词表抽槽位作兜底，LLM 槽位有证据时覆盖（2026-12-01 起）
    if action == "refine" and not payload.get("refine"):
        payload = {**payload, "refine": _detect_refine(payload.get("text", ""))}
    if action in ("lock", "accept") and not payload.get("lock"):
        payload = {**payload, "lock": _detect_lock(payload.get("text", ""))}
    if action == "augment" and not payload.get("augment"):
        payload = {**payload, "augment": _detect_add(payload.get("text", ""))}
    if action == "recolor" and not payload.get("recolor"):
        payload = {**payload, "recolor": _detect_recolor(payload.get("text", "")) or {}}
    if llm_slots:
        payload = _merge_llm_slots(payload, action, llm_slots, db,
                                   session.user_id, routing_outfit or _current_outfit(db, session))

    # 离线兜底：本地词表抽到子类但方案里根本没有这件时，不能静默换成同品类第一件
    # （「毛线帽怪怪的」把围巾换掉）。带上 name_hint 让引擎走「这套里没有它」分支；
    # 「把鞋换成靴子」这类带目标动词的句子不动，sub 是目标不是原单品。
    if action == "refine" and not llm_slots:
        _info = dict(payload.get("refine") or {})
        _sub = _info.get("sub_category")
        _text = payload.get("text", "")
        if _sub and not any(v in _text for v in ("换成", "改成", "换为", "替换为")):
            _info.setdefault("name_hint", _sub)
            payload = {**payload, "refine": _info}

    # 澄清回答回收：上一轮问了「什么场合/多少度」，用户答「聚会」「18-25℃」这类词
    # 常被判成 free_text。这里把场合/温度写回 session，避免下一轮又缺信息无限反问。
    # 只在尚未展示过方案时回收，避免把推荐流程里的随口一提误当成回答。
    text_now = payload.get("text", "")
    _pending = (session.constraints or {}).get("clarify_pending")
    # 有一轮展示过方案后本来不做回收；但「帮我搭一套」会强制重问场合，
    # 此时必须允许回收，否则用户答了场合却没人接，直接死循环。
    if not session.shown_outfit_ids or _pending:
        _missing = _pending.get("missing", []) if isinstance(_pending, dict) else []
        if _pending:
            _pop_constraint(session, "clarify_pending")
        # 澄清选项里的「旅游」是【场合答案】，先把场合落位，绝不能只转旅游、
        # 把答案丢掉：否则下一轮补上城市转回 recommend 时 _clarify_needs 又判缺场合，
        # 用户再点「旅游」又转 travel 问城市——问城市/问场合无限闭环（2026-12-03 实测）。
        if _pending and any(w in text_now for w in ("旅游", "旅行", "出游")):
            session.occasion = "旅游"
            _set_constraint(session, "occasion_confirmed", True)
            # 已经问到过目的地就直接出方案；只有还没城市时才转旅游追问。
            _travel_done = bool((session.constraints or {}).get("travel"))
            action = "recommend" if _travel_done else "travel"
        else:
            # 场合落位：只要用户还没确认过场合，本句里的场合词/自定义场景都写回 session，
            # 并打上 occasion_confirmed，之后不再重复反问。
            # 不再看 session.occasion 是否有值——首页预设的「日常」不是用户提供的，
            # 用户答「聚会」时必须能覆盖它。
            _occ_in_text = any(w in text_now for w in _OCCASION_WORDS)
            if not _occasion_confirmed(session) or (_pending and "occasion" in _missing):
                _occ = _match_occasion(text_now)
                if not _occ and _pending and "occasion" in _missing:
                    # 选项没覆盖的自定义场景：整句落位为场合。先剥掉温度片段，
                    # 避免「生日宴 25℃」把温度写进 occasion。
                    _custom = re.sub(r"\s*-?\d+(?:\s*[-~到至]\s*\d+)?\s*(?:℃|°C|度)\s*", " ", text_now)
                    _occ = _custom.strip(" ，,。！!？?、；;：:")[:30] or None
                if _occ and (_pending or _occ_in_text
                             or _classify_intent(text_now) in ("free_text", "echo")):
                    session.occasion = _occ
                    _set_constraint(session, "occasion_confirmed", True)
                    # 出差是异地出行场合：本句没带城市时，先挂待追问槽位，
                    # 不能拿当前城市天气直接推荐（杭州→哈尔滨会严重误导）。
                    if _is_business_trip(_occ) and not _extract_dest_city(text_now):
                        _set_constraint(session, "destination_pending", True)
                        _set_constraint(session, "destination_confirmed", False)
                    if action in ("free_text", "echo", "recommend", "weather"):
                        action = "recommend"
            if session.weather_temp is None or (_pending and "weather" in _missing):
                _temp = _match_temperature(text_now)
                if _temp is not None and (_pending or _classify_intent(text_now) in ("free_text", "echo")):
                    session.weather_temp = _temp
                    # 用户口述单一温度：早晚按同一温度保守处理，低温规则照样生效
                    session.weather_temp_min = _temp
                    session.weather_temp_max = _temp
                    session.weather_source = session.weather_source or "clarify"
                    if action in ("free_text", "echo", "recommend", "weather"):
                        action = "recommend"

    # 氛围澄清回收：上一轮问了「温柔想的是哪种」，用户答「颜色浅一点/材质柔和/换裙子」。
    # 把落位写回临时偏好或约束，并转成推荐继续；未命中则清掉 pending 标记，不再追问。
    _vibe_pending = bool((session.constraints or {}).get("vibe_pending"))
    _vibe_landed = False
    if _vibe_pending and not session.shown_outfit_ids:
        _landed = _apply_vibe_answer(session, text_now)
        _pop_constraint(session, "vibe_pending")
        if _landed:
            _vibe_landed = True
            action = "recommend"

    # 旅游场景：会话级「等待目的地」状态。用户先说「想去旅游」但没给城市时反问，
    # 下一句补上城市名后，即使被判成别的意图也要回到旅游流程。
    constraints = session.constraints or {}
    travel_pending = bool(constraints.get("travel_pending"))

    if travel_pending and action in ("recommend", "free_text", "knowledge", "travel", "off_topic", "echo"):
        action = "travel"

    # 记录用户消息
    msg = ChatMessage(
        message_id=utils.gen_id("m"),
        session_id=session_id,
        role="user",
        action=action,
        content=(payload.get("text") or payload.get("display_text")
                 or _USER_ACTION_LABELS.get(action, "")),
        payload=payload,
    )
    db.add(msg)

    # 出差目的地门禁（2026-12-03 业务漏洞）：出差默认是异地，不能用用户当前城市
    # 天气直接出方案。澄清选项答「出差」或首句说「出差穿什么」但没给城市时，
    # 统一落到 waiting_slots=['destination']，问到城市后再走既有 travel 天气链路。
    # 本地出差在此直接收口，不进 travel，继续用本地天气。
    _dest_state = session.constraints or {}
    if (action in ("recommend", "free_text", "echo", "weather")
            and _is_business_trip(session.occasion)
            and not _dest_state.get("destination_confirmed")
            and not _extract_dest_city(text_now)):
        if _is_local_destination_answer(text_now, session, user):
            _finish_local_destination(session, user)
        else:
            _resp = _travel_clarify_response(session, text_now, occasion="出差")
            db.commit()
            return ok(data=_resp)

    # 人设/呼唤：固定答案，不检索、不调 LLM、不走推荐流程。
    if action == "persona":
        content = preset_answer or _NAME_CALL_REPLY
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="persona", content=content, payload={"preset": True},
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent", "action": "persona",
            "content": content, "outfits": [], "passages": [],
            "llm_enabled": config.is_llm_enabled(), "answer_source": "preset",
            "degraded": False, "degraded_reason": "",
            "remaining_count": session.remaining_count,
        })

    # third_party_wardrobe：对象归属明确属于他人时，绝不拿当前用户衣橱生成方案。
    # 这是产品行为而非暖场文案——本地门控定义，不依赖 LLM 是否输出新标签。
    if action == "third_party_wardrobe":
        who = _detect_third_party(text_now) or "对方"
        content = (
            f"这里要先说清楚：这份衣橱只属于你本人，我没法直接用你的衣服给{who}生成个性化搭配。"
            "身材比例、肤色和风格偏好都不一样，硬套容易搭错。\n\n"
            "先给你几条通用思路：\n"
            "1. 先看体型定版型：肩宽选落肩或正肩，梨形身材上浅下深、用直筒或阔腿平衡。\n"
            "2. 再看场合定正式度：通勤以西装、衬衫、直筒裤为骨架，休闲再加针织和运动鞋。\n"
            "3. 按肤色挑颜色：暖皮偏米棕卡其，冷皮偏黑白蓝灰，先用中性色打底再点缀。\n\n"
            f"如果你真想按{who}的实际情况细搭，可以让对方也建立一份个人资料和衣橱，我再分别帮你们搭。"
        )
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="third_party_wardrobe", content=content, payload={"preset": True},
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent",
            "action": "third_party_wardrobe", "content": content,
            "outfits": [], "passages": [], "llm_enabled": config.is_llm_enabled(),
            "answer_source": "preset", "degraded": False, "degraded_reason": "",
            "remaining_count": session.remaining_count,
        })

    # selection_advice：选款咨询走知识链路 + 衣橱映射，不出整套卡片、不反问场合。
    if action == "selection_advice":
        payload = {**payload, "selection_advice": True}
        action = "knowledge"

    # 本地出差兜底：答「就本地出差 / 不去外地 / 本地城市名」时不进 travel，
    # 保持出差场合并用本地天气继续推荐；等待槽位在这里一次性清干净。
    if (action == "travel" and _is_business_trip(session.occasion)
            and _is_local_destination_answer(text_now, session, user)):
        _finish_local_destination(session, user)
        action = "recommend"

    # 旅游场景：目的地未来天气驱动推荐。
    # 用户去的是另一座城市，绝不能用当前城市的实时天气，也不用前端传来的天气。
    travel_info: dict | None = None
    travel_llm_timeout: float | None = None
    if action == "travel":
        _t0 = time.perf_counter()
        _stages: dict[str, float] = {}
        _s = time.perf_counter()
        dest = _extract_dest_city(text_now)
        _stages["dest_parse_ms"] = round((time.perf_counter() - _s) * 1000, 1)
        if not dest:
            # 与上面的澄清卡同理：先写 travel_pending，再提交，否则下一句补城市时收不到状态
            _resp = _travel_clarify_response(session, text_now,
                                             occasion=session.occasion or "旅游")
            db.commit()
            return ok(data=_resp)

        # 出发日期和持续天数是两件事：「后天去北京出差」= 2 天后出发、未说几天 → 首日方案
        offset = _extract_departure_offset(text_now) or 0
        days = _extract_travel_days(text_now)
        if llm_slots.get("days"):
            days = min(14, max(1, int(llm_slots["days"])))
        request_days = min(16, max(1, days + offset))

        # 剩余总时限下传：天气最多 5s，不启动假取消的线程池；不够就缩短等待/放弃重试
        _elapsed = time.perf_counter() - _t0
        forecast_budget = max(1.5, min(_TRAVEL_FORECAST_BUDGET,
                                       _TRAVEL_TOTAL_BUDGET - _elapsed))
        _s = time.perf_counter()
        forecast = _fetch_forecast(dest, request_days, timeout=forecast_budget)
        _stages["forecast_fetch_ms"] = round((time.perf_counter() - _s) * 1000, 1)

        # 只取出发日起的持续天数，不再把「后天出发」误当「从今天起聚合 3 天」
        if forecast:
            _all_days = forecast.get("days") or []
            forecast = {**forecast, "days": _all_days[offset:offset + days]}
        summary = forecast_summary(forecast, days) if forecast else None
        if not summary:
            # 抓不到实时预报：用可解释的季节估算继续出方案，明确标注非实时，
            # 不再空卡，也不回落到当前城市天气（会误导）。
            est = _season_estimate(dest, offset)
            summary = {
                "city": dest,
                "temp": est["temp"], "temp_min": est["temp_min"],
                "temp_max": est["temp_max"],
                "rain": "未知", "rain_probability": None,
                "source": "season-estimate", "day_count": days,
                "start_date": None, "end_date": None,
                "estimated": True, "month": est["month"],
            }
            _stages["season_fallback"] = 1

        _departure_words = {0: "今天", 1: "明天", 2: "后天", 3: "大后天"}
        _dw = _departure_words.get(offset, f"{offset}天后")
        summary["departure_label"] = (
            f"{_dw}（出发首日）" if days == 1 else f"{_dw}起 {days} 天")
        summary["departure_offset"] = offset
        # 地域气候修正（灰度）：目的地体感/风速/纬度取代本地快照。
        _remember_climate(session, summary, dest)

        # 用目的地代表温度覆盖会话天气（26℃ 法按体感均温计算）
        session.weather_city = summary["city"]
        session.weather_temp = summary["temp"]
        # 旅游按未来几天的真实温差判定低温，不能只看代表温度
        session.weather_temp_min = summary.get("temp_min")
        session.weather_temp_max = summary.get("temp_max")
        session.weather_rain = summary["rain"]
        session.weather_rain_prob = summary["rain_probability"]
        session.weather_source = ("travel-season-estimate" if summary.get("estimated")
                                  else "travel-forecast")
        # 旅游/出差本身已经是场合：拿到目的地就落位并标记「用户确认过」，
        # 否则转回 recommend 后 _clarify_needs 会再问「今天是什么场合」，
        # 用户再点「旅游」又转 travel 问城市——闭环死循环（2026-12-03 实测）。
        _occ_now = _match_occasion(text_now)
        session.occasion = _occ_now or session.occasion or "旅游"
        travel_info = summary
        # 清掉等待标记，记录旅游上下文供回复文案标注。
        # 必须逐个走 _set_constraint：session.constraints 是普通 dict，原地改会污染
        # SQLAlchemy 的原始值快照，后面整体赋回同一个对象不会生成 UPDATE，
        # travel_pending 会永远留在库里，后续任意提问都被强制拉回旅游流程。
        _set_constraint(session, "travel_pending", False)
        _set_constraint(session, "travel_days", days)
        _set_constraint(session, "travel_departure_offset", offset)
        _set_constraint(session, "travel", summary)
        _set_constraint(session, "destination", dest)
        _set_constraint(session, "destination_pending", False)
        _set_constraint(session, "destination_confirmed", True)
        _set_constraint(session, "destination_is_local", False)
        _set_constraint(session, "occasion_confirmed", True)
        _pop_constraint(session, "waiting_slots")
        _pop_constraint(session, "clarify_pending")
        # LLM 文案只拿剩余时间；超时由 _run_recommend 内的模板回复兜底
        travel_llm_timeout = max(2.0, min(
            config.LLM_TIMEOUT, _TRAVEL_TOTAL_BUDGET - (time.perf_counter() - _t0)))
        _stages["total_ms"] = round((time.perf_counter() - _t0) * 1000, 1)
        _TRAVEL_LOG.info(
            "travel_stage session=%s city=%s offset=%s days=%s forecast_days=%s "
            "source=%s estimated=%s stages=%s",
            session_id, dest, offset, days, request_days,
            summary.get("source"), bool(summary.get("estimated")), _stages,
        )
        action = "recommend"  # 转入既有推荐链路，ctx/过滤/打分/文案全部复用

    # 出方案类动作：先确定本次会话天气，再判断澄清与推荐。
    # 优先级：前端传来的真实天气（浏览器能联网取到）> 后端自取实时天气 > 会话旧值。
    # 避免「页面 19℃、卡片按 mock 22℃ 搭」的错位。
    # 注意：旅游场景已用目的地天气覆盖，必须跳过这里的当前城市天气覆盖。
    if action in ("recommend", "refine", "compare", "reject") and not travel_info:
        passed_w = payload.get("weather")
        if (isinstance(passed_w, dict) and passed_w.get("temp") is not None
                and str(passed_w.get("source", "")).startswith("open-meteo")):
            session.weather_city = passed_w.get("city") or session.weather_city
            session.weather_temp = passed_w.get("temp")
            # 前端传来的温差一起落库；老前端没传则保留会话原值，不臆造
            if passed_w.get("temp_min") is not None:
                session.weather_temp_min = passed_w.get("temp_min")
            if passed_w.get("temp_max") is not None:
                session.weather_temp_max = passed_w.get("temp_max")
            session.weather_rain = passed_w.get("rain") or "未知"
            session.weather_rain_prob = passed_w.get("rain_probability")
            session.weather_source = "realtime"
            _remember_climate(session, passed_w, session.weather_city)
        else:
            _refresh_session_weather(db, session, user)

    # 本地强约束兜底：LLM 偶尔把「不要黑色」判成普通 recommend，绕过约束解析，
    # 导致排除色写不进 session、照样推出黑色单品（Q18 实测踩坑）。
    # 只锁定「不要/排除/别 + 颜色」这类明确约束；「温柔/深色」等宽泛偏好
    # 仍交给 LLM，避免把「推荐一套温柔的穿搭」误当成偏好设置。
    if action in ("recommend", "free_text", "echo"):
        _pa, _pp = _parse_free_text(text_now)
        if _pa == "exclude_color":
            action = _pa
            payload = {**_pp, "text": text_now}

    # 先识别「锁定某套 + 只改一个单品」的改良意图
    if action == "free_text":
        _rf = _detect_refine(payload.get("text", ""))
        if _rf:
            action = "refine"
            payload = {**payload, "refine": _rf}

    # 处理自由文本解析
    if action == "free_text":
        parsed_action, parsed_payload = _parse_free_text(payload.get("text", ""))
        if parsed_action != "free_text":
            action = parsed_action
            # 保留原文：约束更新后要直接重算推荐，recommend 分支需要它生成文案
            payload = {**parsed_payload, "text": payload.get("text", "")}

    # 2.2 主动澄清：对话推荐里只要用户没提供过场合，一律先反问——
    # 会话残留首页预设场合、已展示过方案、文本很长，都不能成为跳过的理由。
    # 首页预览（payload.preview=true）是泛化展示，不反问，否则首页会空白。
    _needs = (_clarify_needs(payload.get("text", ""), session)
              if action == "recommend" and not payload.get("preview") else [])
    if _needs:
        # 先生成响应（内部会写 clarify_pending），再 commit。
        # 反过来写会因参数求值顺序把标记漏在事务外，下一轮收不到澄清回答。
        _resp = _clarify_response(session, _needs)
        db.commit()
        return ok(data=_resp)

    # 2.2b 氛围澄清：用户给「温柔/柔和」等模糊氛围词、且没给其他可落位的明确维度时，
    # 反问他想的是颜色/材质/款式中的哪种，而不是硬猜成某个临时偏好。
    # _vibe_landed：本轮刚回收完氛围回答（如「材质柔和一点」本身含「柔和」），
    # 不再二次追问，否则死循环。
    _vibe_word = _detect_vibe(payload.get("text", "")) if action in ("recommend", "free_text") else None
    if _vibe_word and not _vibe_landed and not _has_explicit_dimension(payload.get("text", "")):
        _set_constraint(session, "vibe_pending", True)
        db.commit()
        return ok(data=_vibe_clarify_response(session, _vibe_word))

    # 1.3 额度入口拦截：先校验后扣减，不再「扣到 0 还继续服务」
    cost = _quota_cost(action)
    if cost and session.remaining_count < cost:
        db.commit()
        return ok(data={
            "message_id": utils.gen_id("m"),
            "role": "agent",
            "action": "quota_exhausted",
            "content": (f"本次会话的推荐额度已用完（剩余 {session.remaining_count} 次，"
                        f"本次需要 {cost} 次）。点击「新对话」即可重置额度继续使用。"),
            "outfits": [],
            "remaining_count": session.remaining_count,
            "quota": {"denied": True, "required": cost, "remaining": session.remaining_count},
        })

    # 2.4 反事实对比：纯重算，不调模型，不扣额度
    if action == "compare":
        res = _run_compare(db, request, session, user, payload)
        db.commit()
        return ok(data={
            "message_id": utils.gen_id("m"),
            "role": "agent",
            "action": "compare",
            "content": res["content"],
            "compare": res.get("compare"),
            "outfits": res.get("outfits") or [],
            "remaining_count": session.remaining_count,
        })

    # 处理约束更新类动作。
    # 前端对 constraint_updated 没有二次请求逻辑——旧实现只回一句「重新推荐中...」
    # 就返回空卡，用户永远等不到新方案（Q18）。改为写入约束后直接转入 recommend
    # 重算并出卡，文案作为约束说明拼在推荐结果前面。
    # 换色但没有锁定套时，转成推荐并把说明带到推荐文案里
    recolor_note = ""
    constraint_note = recolor_note
    if action == "exclude_color":
        colors = payload.get("colors", [])
        _cur = list((session.constraints or {}).get("exclude_colors") or [])
        _set_constraint(session, "exclude_colors", list(set(_cur) | set(colors)))
        constraint_note = f"已按你的要求排除「{', '.join(colors)}」，重新搭了一套：\n"
        action = "recommend"

    if action == "replace_category":
        _cur = list((session.constraints or {}).get("replace") or [])
        _cur.append({"from": payload.get("from", ""), "to": payload.get("to", "")})
        _set_constraint(session, "replace", _cur)
        constraint_note = f"已把「{payload.get('from')}」换成「{payload.get('to')}」倾向，重新搭了一套：\n"
        action = "recommend"

    if action == "temp_pref_color":
        session.temp_pref_color = payload.get("color", "")
        constraint_note = f"已记下你偏好「{session.temp_pref_color}」，重新搭了一套：\n"
        action = "recommend"

    if action == "temp_pref_style":
        session.temp_pref_style = payload.get("style", "")
        constraint_note = f"已记下你偏好「{session.temp_pref_style}」风格，重新搭了一套：\n"
        action = "recommend"

    # weather：第五项能力，回答天气本身。用真实天气数据，不检索知识库、不硬答常识。
    if action == "weather":
        query = payload.get("text", "")
        history = _recent_history(db, session_id, exclude_message_id=msg.message_id)
        content = _weather_answer_text(query, session, user,
                                       passed_w=payload.get("weather"),
                                       history=history, db=db)
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="weather", content=content,
            payload={"query": query, "llm_enabled": config.is_llm_enabled()},
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent", "action": "weather",
            "content": content, "outfits": [],
            "llm_enabled": config.is_llm_enabled(),
            "remaining_count": session.remaining_count,
        })

    # trend：时尚资讯（流行趋势/热门色/风格）。重点是通用资讯，不绑衣橱、
    # 不检索本地知识库——知识库是穿搭原理，给不了「最近流行什么」。
    if action == "trend":
        query = payload.get("text", "")
        images = _trend_images(db, query, session.user_id)
        history = _recent_history(db, session_id, exclude_message_id=msg.message_id)
        content = None
        if config.is_llm_enabled():
            content = llm_trend(query, history=history)
        if not content:
            # 模型欠费/超时/无 key 时不能甩「无法获取」——本地已采集的中文趋势卡
            # 足够回答。只复述库内内容，不编造。
            try:
                rows = (db.query(FashionInspo)
                          .order_by(FashionInspo.fetched_at.desc())
                          .limit(120).all())
                content = _trend_offline_text(rows, query, _trend_query_tags(query))
            except Exception:
                content = None
        if not content:
            content = (
                "我暂时没法获取实时时尚资讯。"
                "可以换个具体一点的问题，比如「今年流行什么颜色」或「通勤怎么穿显高级」，"
                "我会基于穿搭知识为你分析。"
            )
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="trend", content=content,
            payload={"query": query, "llm_enabled": config.is_llm_enabled(),
                     "images": images},
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent", "action": "trend",
            "content": content, "outfits": [], "images": images,
            "llm_enabled": config.is_llm_enabled(),
            "remaining_count": session.remaining_count,
        })

    # knowledge：知识问答（BM25 + LLM）
    if action == "knowledge":
        # 构造用户上下文：天气 + 长期偏好 + 衣橱概况，让无检索命中时也能具体作答
        _ctx_lines: list[str] = []
        if session.weather_city or session.weather_temp is not None:
            _ctx_lines.append(
                f"当前天气：{session.weather_city or '未知城市'} "
                f"{session.weather_temp if session.weather_temp is not None else '温度未知'}°C，"
                f"降雨：{session.weather_rain or '未知'}（来源：{getattr(session, 'weather_source', '未知')}）"
            )
        if session.occasion:
            _ctx_lines.append(f"本次场合：{session.occasion}")
        _prefs = [
            f"{k}={getattr(user, 'pref_' + k, '')}"
            for k in ("color", "style", "comfort", "occasion", "fabric")
            if getattr(user, "pref_" + k, "")
        ]
        if _prefs:
            _ctx_lines.append("用户长期偏好：" + "、".join(_prefs))
        _vibe_note = (session.constraints or {}).get("vibe_note")
        if _vibe_note:
            _ctx_lines.append(f"用户对氛围的落位要求：{_vibe_note}")
        _ctx_lines.extend(_closet_inventory_context(_item_dicts(db, session.user_id)))
        if payload.get("selection_advice"):
            _ctx_lines.append(
                "【本轮任务：选款咨询】先直接回答适合什么版型、长度、肩线等选款原则，"
                "再从上面的衣橱清单里点出最接近的几件作为可选参考；"
                "不要生成整套穿搭方案，也不要反问场合。"
            )
        _closet_context = "\n".join(_ctx_lines)
        query = payload.get("text", "")
        if not query:
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"),
                "role": "agent",
                "action": "knowledge",
                "content": "请输入你想了解的穿搭问题。",
                "passages": [],
                "llm_enabled": config.is_llm_enabled(),
            })

        # 人设问答（你叫什么 / 你能做什么）：固定标准答案，不检索、不编造
        persona = _persona_answer(query)
        if persona:
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"),
                "role": "agent",
                "action": "knowledge",
                "content": persona,
                "passages": [],
                "llm_enabled": config.is_llm_enabled(),
                "answer_source": "llm",
                "degraded": False,
                "degraded_reason": "",
                "remaining_count": session.remaining_count,
            })

        kb: KnowledgeIndex = request.app.state.kb
        passages = kb.search(query, top_k=5)

        # 1.2 多轮上下文：把最近几轮对话带给模型，支持「那秋天呢」这类追问
        history = _recent_history(db, session_id, exclude_message_id=msg.message_id)

        # 检索是增强项而非开关：有模型就调，片段为空时让模型结合上下文与常识作答。
        llm_on = config.is_llm_enabled()
        answer = None
        if llm_on:
            answer = ask(query, passages, history=history, context=_closet_context)
            if answer is None and passages:
                # 重试超时封顶：原始 1.5×LLM_TIMEOUT 在 25s 配置下最坏 25+37.5=62.5s，
                # 用户遇到模型抖动会干等一分钟。封顶 30s 后最坏 25+30=55s，且可通过
                # 下调 LLM_TIMEOUT 进一步控制；正常首调失败多为快速报错，不会走到满额。
                answer = ask(query, passages, history=history, context=_closet_context,
                             timeout=min(config.LLM_TIMEOUT * 1.5, 30))

        content = ""
        if answer:
            content = normalize_answer_text(answer["answer"])
        elif passages:
            content = "我找到以下参考资料：\n" + "\n\n".join(
                f"[{i+1}] {p['title']}\n{p['text'][:300]}...\n出处：{p['source']}"
                for i, p in enumerate(passages[:3])
            )
        elif _closet_context:
            content = ("根据你目前的天气、偏好和衣橱情况，我暂时没法给出可靠建议。"
                       "可以换个更具体的问法，比如「这种天气通勤怎么穿」或「配饰怎么搭」。")
        else:
            content = "可以换个更具体的问法，比如「今天通勤怎么穿」或「配饰怎么搭」。"

        # 1.4 显式四态：模型生成 / 原文摘录 / 降级简答 / 无资料，并给出降级原因
        if answer:
            answer_source, degraded, degraded_reason = "llm", False, ""
        elif passages and not llm_on:
            answer_source, degraded, degraded_reason = "passages", True, "no_key"
        elif passages:
            answer_source, degraded, degraded_reason = "passages", True, "llm_failed"
        elif llm_on:
            answer_source, degraded, degraded_reason = "none", True, "llm_failed_no_kb"
        else:
            answer_source, degraded, degraded_reason = "none", True, "no_key_no_kb"

        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"),
            session_id=session_id,
            role="agent",
            action="knowledge",
            content=content,
            payload={
                "query": query,
                "passages": passages[:5],
                "llm_answer": answer,
                "answer_source": answer_source,
                "degraded": degraded,
                "degraded_reason": degraded_reason,
            },
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id,
            "role": "agent",
            "action": "knowledge",
            "content": content,
            "passages": passages[:5],
            "llm_enabled": config.is_llm_enabled(),
            "llm_answer": answer,
            "answer_source": answer_source,
            "degraded": degraded,
            "degraded_reason": degraded_reason,
            "remaining_count": session.remaining_count,
        })

    # accept / reject 简单响应
    if action == "accept":
        db.commit()
        return ok(data={
            "message_id": utils.gen_id("m"),
            "role": "agent",
            "action": "accept",
            "content": "已记录你的选择，祝你穿出好心情！",
            "outfits": [],
            "remaining_count": session.remaining_count,
        })

    if action == "reject":
        # 负反馈：把最近一轮搭配的核心组合（上装+下装/连衣裙）记入排除名单。
        # 只排除整套指纹不够——换个鞋/配饰又会出同样的上装+下装，用户会感觉没换。
        cores = _last_recommended_cores(db, session_id, exclude_message_id=msg.message_id)
        if cores:
            cons = dict(session.constraints or {})
            rejected = list(cons.get("rejected_cores") or [])
            for c in cores:
                if c and c not in rejected:
                    rejected.append(c)
            cons["rejected_cores"] = rejected
            cons.pop("locked_outfit", None)  # 换一批=放弃锁定
            session.constraints = cons
            db.commit()
        else:
            # 即便没取到核心签名，也要清掉锁定态
            cons = dict(session.constraints or {})
            if cons.pop("locked_outfit", None) is not None:
                session.constraints = cons
                db.commit()

        # 换一套：成本统一由 _run_recommend 扣减，调用方只传 cost（1.3-E）
        outfits, content = _run_recommend(db, request, session, user,
                                          deduct=config.CHAT_COST_REJECT,
                                          user_text=payload.get("text", ""))
        if cores:
            content = "已换掉刚才那几套的核心搭配（上装+下装不再重复）。\n" + (content or "")
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"),
            session_id=session_id,
            role="agent",
            action="recommend",
            content=content,
            outfits=[o["outfit_id"] for o in outfits],
            payload={"outfits": outfits},
        )
        db.add(agent_msg)
        db.commit()
        db.refresh(session)
        return ok(data={
            "message_id": agent_msg.message_id,
            "role": "agent",
            "action": "recommend",
            "content": agent_msg.content,
            "outfits": outfits,
            "remaining_count": session.remaining_count,
        })

    # lock：用户在对话里表达「喜欢/选中第X套」——把那套单独调出来，记入会话锁定态。
    # 只回这一套卡片，不再铺三套；后续 refine/augment 都基于它。
    if action == "lock":
        info = payload.get("lock") or {}
        base = _load_base_outfit(db, session, info.get("index"))
        if not base:
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"), "role": "agent", "action": "echo",
                "content": "还没找到可以锁定的方案，先让我给你推荐几套吧。",
                "outfits": [], "remaining_count": session.remaining_count,
            })
        cons = dict(session.constraints or {})
        cons["locked_outfit"] = base
        session.constraints = cons
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="lock", content="已锁定这一套。接下来可以直接说「加个配饰」「把鞋换成靴子」，我在这套上帮你改。",
            outfits=[base.get("outfit_id", "")], payload={"outfits": [base]},
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent", "action": "lock",
            "content": agent_msg.content, "outfits": [base],
            "remaining_count": session.remaining_count,
        })

    # augment：用户在锁定套上说「加个配饰 / 添件外套」——只追加一件，回单套卡片。
    if action == "augment":
        info = payload.get("augment") or {}
        base = _load_base_outfit(db, session, info.get("index"))
        if not base:
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"), "role": "agent", "action": "echo",
                "content": "还没找到可以修改的方案，先让我给你推荐几套吧。",
                "outfits": [], "remaining_count": session.remaining_count,
            })
        all_items = _item_dicts(db, session.user_id)
        ctx = _make_ctx(session, user)
        eng = request.app.state.engine
        res = eng.augment(base.get("items", []), info.get("category", "配饰"), all_items, ctx)
        if not res.get("outfit"):
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"), "role": "agent", "action": "augment",
                "content": res.get("reason", "暂时没有可添加的单品。"),
                "outfits": [], "remaining_count": session.remaining_count,
            })
        resp = eng.to_response(res["outfit"])
        # 同步锁定态到修改后的这套，支持连续多轮微调
        cons = dict(session.constraints or {})
        cons["locked_outfit"] = resp
        session.constraints = cons
        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="augment", content=f"已在原来基础上加了「{res['added_name']}」。",
            outfits=[resp["outfit_id"]], payload={"outfits": [resp]},
        )
        db.add(agent_msg)
        db.commit()
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent", "action": "augment",
            "content": agent_msg.content, "outfits": [resp],
            "remaining_count": session.remaining_count,
        })

    # recolor：「整体颜色有些单调」= 直接换 SKU 的颜色，不重新出三套，
    # 更不回「请输入推荐」——界面根本没有推荐按钮（2026-12-01 Vivian 拍板）。
    if action == "recolor":
        info = payload.get("recolor") or {}
        base = _load_base_outfit(db, session, info.get("index"))
        if not base:
            # 没有锁定套可改：直接按色调偏好重新搭一套，不空回复
            if info.get("tone") in ("亮色", "暗色"):
                session.temp_pref_color = info["tone"]
            recolor_note = constraint_note = (
                "还没有锁定方案，先按你说的色调搭一套，之后可以接着让我换色：\n")
            action = "recommend"
        else:
            all_items = _item_dicts(db, session.user_id)
            ctx = _make_ctx(session, user)
            eng = request.app.state.engine
            res = eng.recolor(base.get("items", []), all_items, ctx,
                              tone=info.get("tone", ""),
                              color_hints=info.get("colors") or [])
            if not res.get("outfit"):
                db.commit()
                return ok(data={
                    "message_id": utils.gen_id("m"), "role": "agent", "action": "recolor",
                    "content": res.get("reason", "暂时没有能换色的单品。"),
                    "outfits": [], "remaining_count": session.remaining_count,
                })
            resp = eng.to_response(res["outfit"])
            cons = dict(session.constraints or {})
            cons["locked_outfit"] = resp
            session.constraints = cons
            content = f"已调整色调：{res['outfit']['reason']['summary']}"
            agent_msg = ChatMessage(
                message_id=utils.gen_id("m"), session_id=session_id, role="agent",
                action="recolor", content=content,
                outfits=[resp["outfit_id"]], payload={"outfits": [resp]},
            )
            db.add(agent_msg)
            db.commit()
            return ok(data={
                "message_id": agent_msg.message_id, "role": "agent", "action": "recolor",
                "content": content, "outfits": [resp],
                "remaining_count": session.remaining_count,
            })

    if action == "refine":
        info = payload.get("refine") or {}
        base = _load_base_outfit(db, session, info.get("index"))
        if not base:
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"), "role": "agent", "action": "echo",
                "content": "还没找到可以沿用的方案，先让我给你推荐几套吧。",
                "outfits": [], "remaining_count": session.remaining_count,
            })

        all_items = _item_dicts(db, session.user_id)
        ctx = _make_ctx(session, user)
        eng = request.app.state.engine
        res = eng.refine(base.get("items", []), info.get("category"), all_items, ctx,
                         sub_category=info.get("sub_category"),
                         name_hint=info.get("name_hint"))

        if not res.get("outfit"):
            db.commit()
            return ok(data={
                "message_id": utils.gen_id("m"), "role": "agent", "action": "refine",
                "content": res.get("reason", "暂时没有可替换的单品。"),
                "outfits": [], "remaining_count": session.remaining_count,
            })

        outfit = res["outfit"]
        if res.get("from_name"):
            _summary = f"在「{base.get('outfit_id', '')[:6]}」这套基础上，" \
                       f"把「{res['from_name']}」换成了「{res['to_name']}」。"
        else:
            _summary = f"这套里没有可替换的「{info.get('name_hint') or info.get('category') or '单品'}」，" \
                       f"按天气补上了「{res['to_name']}」。"
        outfit["reason"] = {"summary": _summary, "points": res.get("points", [])}
        resp = eng.to_response(outfit)
        # 同步锁定态到替换后的这套，支持「换鞋→再加个包」连续微调
        cons = dict(session.constraints or {})
        cons["locked_outfit"] = resp
        session.constraints = cons

        agent_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id, role="agent",
            action="refine",
            content=(f"保留其余 {res['kept_count']} 件，把「{res['from_name']}」换成了「{res['to_name']}」。"
                     if res.get("from_name") else
                     f"这套里没有「{info.get('name_hint') or info.get('category') or '那件单品'}」，"
                     f"按天气补上了「{res['to_name']}」。"),
            outfits=[resp["outfit_id"]], payload={"outfits": [resp]},
        )
        db.add(agent_msg)
        db.commit()
        db.refresh(session)
        return ok(data={
            "message_id": agent_msg.message_id, "role": "agent", "action": "refine",
            "content": agent_msg.content, "outfits": [resp],
            "remaining_count": session.remaining_count,
        })

    # off_topic：与穿搭无关的问题，委婉拒答并说明我能做什么
    if action == "off_topic":
        db.commit()
        return ok(data={
            "message_id": utils.gen_id("m"),
            "role": "agent",
            "action": "off_topic",
            "content": _OFF_TOPIC_REPLY,
            "outfits": [],
            "remaining_count": session.remaining_count,
        })

    # recommend：核心推荐链路
    if action != "recommend":
        db.commit()
        return ok(data={
            "message_id": utils.gen_id("m"),
            "role": "agent",
            "action": "echo",
            "content": "没太理解这句。可以直接说「换个颜色」「加个配饰」「换成裙子」或「重新推荐一套」，我接着在这套上改。",
            "outfits": [],
            "remaining_count": session.remaining_count,
        })

    outfits, content = _run_recommend(db, request, session, user,
                                     user_text=payload.get("intent") or payload.get("text", ""),
                                     llm_timeout=travel_llm_timeout)
    if constraint_note:
        content = constraint_note + content

    # 重新推荐（含「换一批」）= 放弃锁定，清掉锁定态，避免之后「加个配饰」还接着旧套改
    cons = dict(session.constraints or {})
    if cons.pop("locked_outfit", None) is not None:
        session.constraints = cons

    # 记录 Agent 消息
    agent_msg = ChatMessage(
        message_id=utils.gen_id("m"),
        session_id=session_id,
        role="agent",
        action="recommend",
        content=content,
        outfits=[o["outfit_id"] for o in outfits],
        payload={"outfits": outfits},
    )
    db.add(agent_msg)
    db.commit()
    db.refresh(session)

    return ok(data={
        "message_id": agent_msg.message_id,
        "role": "agent",
        "action": "recommend",
        "content": agent_msg.content,
        "outfits": outfits,
        "remaining_count": session.remaining_count,
        # 结构化信号：前端可据此展示「衣橱挡不住严寒」的提示条；
        # 无告警时为 None，不影响前端契约。
        "climate_alert": (session.constraints or {}).get("climate_alert"),
    })


@router.get("/sessions", response_model=schemas.APIResponse)
def list_sessions(user_id: str, request: Request, limit: int = 20, offset: int = 0,
                  db: Session = Depends(get_db)):
    """按用户列出历史会话（倒序）。归属校验复用统一的 assert_owner 写法。"""
    security.assert_owner(user_id, request)

    base = db.query(ChatSession).filter(ChatSession.user_id == user_id)
    total = base.count()

    rows = (base.order_by(ChatSession.updated_at.desc())
                .offset(max(0, offset))
                .limit(min(max(1, limit), 50))
                .all())

    return ok(data={
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_session_brief(s) for s in rows],
    })


def _purge_sessions(db: Session, session_ids: list[str]) -> None:
    """物理删除会话及其消息，并清掉会话级天气刷新缓存。"""
    ids = list(dict.fromkeys(session_ids))
    if not ids:
        return
    db.query(ChatMessage).filter(ChatMessage.session_id.in_(ids)).delete(
        synchronize_session=False)
    db.query(ChatSession).filter(ChatSession.session_id.in_(ids)).delete(
        synchronize_session=False)
    for sid in ids:
        _WEATHER_REFRESH_CACHE.pop(sid, None)
    db.commit()


@router.delete("/{session_id}", response_model=schemas.APIResponse)
def delete_session(session_id: str, request: Request, db: Session = Depends(get_db)):
    """删除单条历史对话（连同其中的消息）。只能删自己的会话。"""
    session = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    security.assert_owner(session.user_id, request)
    _purge_sessions(db, [session_id])
    return ok(data={"deleted": [session_id], "deleted_count": 1})


@router.post("/sessions/batch-delete", response_model=schemas.APIResponse)
def batch_delete_sessions(req: schemas.SessionBatchDelete, request: Request,
                          db: Session = Depends(get_db)):
    """批量删除 / 清空历史对话。越权 id 直接忽略，不做任何删除。"""
    security.assert_owner(req.user_id, request)
    if req.clear_all:
        ids = [s.session_id for s in db.query(ChatSession.session_id)
               .filter(ChatSession.user_id == req.user_id).all()]
    else:
        ids = list(dict.fromkeys(x for x in req.session_ids if x))
        if len(ids) > 200:
            raise HTTPException(status_code=400, detail="单次最多删除 200 条对话")
    if not ids:
        return ok(data={"deleted": [], "deleted_count": 0, "requested_count": 0})
    rows = (db.query(ChatSession.session_id)
            .filter(ChatSession.user_id == req.user_id,
                    ChatSession.session_id.in_(ids)).all())
    found = [r.session_id for r in rows]
    _purge_sessions(db, found)
    return ok(data={"deleted": found, "deleted_count": len(found),
                    "requested_count": len(ids)})


@router.get("/{session_id}", response_model=schemas.APIResponse)
def get_session(session_id: str, request: Request, db: Session = Depends(get_db)):
    session = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    # 只能查看自己的会话，防止按 session_id 越权读取他人对话
    security.assert_owner(session.user_id, request)
    return ok(data=_session_to_response(session))


@router.post("/{session_id}/end", response_model=schemas.APIResponse)
def end_session(session_id: str, request: Request, db: Session = Depends(get_db)):
    session = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    # 只能结束自己的会话，防止越权终止他人咨询
    security.assert_owner(session.user_id, request)
    session.status = "ended"
    db.commit()
    return ok(data={"session_id": session_id, "status": "ended"})

# ============ 2.5 流式问答（SSE） ============
def _sse(obj: dict) -> str:
    """SSE 单帧：必须是 `data: {...}\n\n`，缺换行会让客户端一直等行结束。"""
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


@router.post("/{session_id}/message/stream")
def send_message_stream(session_id: str, user_id: str,
                        req: schemas.ChatMessagePayload, request: Request):
    """知识问答的流式版本。

    与同步版共用同一套三态语义：模型可用则逐字推送，不可用则一次性推送原文摘录
    并带上 degraded 标记，前端据此显示「原文摘录（模型未启用）」。
    落库放在流结束之后，避免 SSE 过程中持有写事务。
    """
    security.assert_owner(user_id, request)

    text = ((req.payload or {}).get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="内容不能为空")

    # 拦截要在检索之前：无关问题不该借知识库片段硬答，人设问答也不该被检索带偏。
    # 用能力白名单门禁（本地快判 + LLM 开放集兜底）替换纯黑名单，弥补 SSE 不过意图分类的盲区。
    persona_answer = _preset_answer(text)
    other_name_call = _detect_other_name_call(text)
    domain_hit = _domain_allows(text) if persona_answer is None else True
    off_topic_hit = persona_answer is None and (other_name_call or domain_hit is False)

    from app.db import SessionLocal

    db = SessionLocal()
    try:
        session = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
        if not session:
            raise HTTPException(status_code=404, detail="会话不存在")
        if session.user_id != user_id:
            raise HTTPException(status_code=403, detail="无权访问该会话")
        user = db.query(User).filter(User.user_id == session.user_id).first()

        kb: KnowledgeIndex = request.app.state.kb
        passages = [] if (persona_answer or off_topic_hit) else kb.search(text, top_k=5)
        history = _recent_history(db, session_id)
        llm_on = config.is_llm_enabled()

        # 与同步版一致：构造天气/画像/衣橱上下文，检索未命中也能具体回答。
        _ctx_lines: list[str] = []
        if session.weather_city or session.weather_temp is not None:
            _ctx_lines.append(
                f"当前天气：{session.weather_city or '未知城市'} "
                f"{session.weather_temp if session.weather_temp is not None else '温度未知'}°C，"
                f"降雨：{session.weather_rain or '未知'}"
            )
        if session.occasion:
            _ctx_lines.append(f"本次场合：{session.occasion}")
        _prefs = [
            f"{k}={getattr(user, 'pref_' + k, '')}"
            for k in ("color", "style", "comfort", "occasion", "fabric")
            if getattr(user, "pref_" + k, "")
        ]
        if _prefs:
            _ctx_lines.append("用户长期偏好：" + "、".join(_prefs))
        _vibe_note = (session.constraints or {}).get("vibe_note")
        if _vibe_note:
            _ctx_lines.append(f"用户对氛围的落位要求：{_vibe_note}")
        _ctx_lines.extend(_closet_inventory_context(_item_dicts(db, session.user_id)))
        _closet_context = "\n".join(_ctx_lines)

        user_msg = ChatMessage(
            message_id=utils.gen_id("m"), session_id=session_id,
            role="user",
            action="persona" if persona_answer else ("off_topic" if off_topic_hit else "knowledge"),
            content=text,
        )
        db.add(user_msg)
        db.commit()
        uid_for_log = session.user_id
    finally:
        db.close()

    def _gen():
        from app.agent import llm as _llm

        src_stream = None
        canned = persona_answer or (_OFF_TOPIC_REPLY if off_topic_hit else None)
        if not canned and llm_on:
            src_stream = _llm.ask_stream(text, passages, history=history,
                                         context=_closet_context)

        if canned or src_stream is not None:
            answer_source, degraded, reason = "llm", False, ""
        elif passages and not llm_on:
            answer_source, degraded, reason = "passages", True, "no_key"
        elif passages:
            answer_source, degraded, reason = "passages", True, "llm_failed"
        elif llm_on:
            answer_source, degraded, reason = "none", True, "llm_failed_no_kb"
        else:
            answer_source, degraded, reason = "none", True, "no_key_no_kb"

        yield _sse({"type": "meta", "answer_source": answer_source,
                    "degraded": degraded, "degraded_reason": reason,
                    "preset": bool(canned),
                    "passages": [{"title": p["title"], "doc": p["doc"],
                                  "source": p["source"]} for p in passages[:5]]})

        collected: list[str] = []
        if canned:
            collected.append(canned)
            yield _sse({"type": "delta", "text": canned})
        elif src_stream is not None:
            try:
                for delta in src_stream:
                    collected.append(delta)
                    yield _sse({"type": "delta", "text": delta})
            except Exception:
                answer_source, degraded, reason = "passages", True, "stream_failed"

        # 入库与回显都用同一份清洗后的正文，避免「屏幕上一套、历史里一套」
        content = normalize_answer_text("".join(collected))
        if not content:
            if passages:
                content = "\n\n".join(
                    "%s（%s）\n%s" % (p["title"], p["source"], p["text"][:400])
                    for p in passages[:3]
                )
                if answer_source == "llm":
                    answer_source, degraded, reason = "passages", True, "llm_failed"
            else:
                content = ("可以换个更具体的问法，比如「今天通勤怎么穿」或「配饰怎么搭」，"
                           "我会结合天气和你的衣橱来答。")
                answer_source, degraded, reason = "none", True, "no_answer"
            yield _sse({"type": "delta", "text": content})
            content = normalize_answer_text(content)

        message_id = utils.gen_id("m")
        db2 = SessionLocal()
        try:
            db2.add(ChatMessage(
                message_id=message_id, session_id=session_id, role="agent",
                action="off_topic" if off_topic_hit else "knowledge", content=content,
                payload={"answer_source": answer_source, "degraded": degraded,
                         "degraded_reason": reason,
                         "passages": passages[:5], "llm_answer": None},
            ))
            sess = db2.query(ChatSession).filter(ChatSession.session_id == session_id).first()
            remaining = sess.remaining_count if sess else None
            db2.commit()
        finally:
            db2.close()

        yield _sse({"type": "done", "message_id": message_id,
                    "answer_source": answer_source, "degraded": degraded,
                    "degraded_reason": reason, "remaining_count": remaining,
                    "content": content})

    return StreamingResponse(_gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})
