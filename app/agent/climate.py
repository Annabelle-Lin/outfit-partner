# -*- coding: utf-8 -*-
"""地域气候修正（灰度开关：WARDROBE_CLIMATE_MODIFIER=1）。

背景：26℃ 穿衣法只拿气温算 need，同样的衣服在湿冷上海、大风北京、
极寒哈尔滨被当成同一种需求。本模块把湿冷/大风/高纬折算成 t_eff，
并把「用于过滤出图的 need_fit」和「用于诚实告警的 need_truth」拆开：
    t_eff      = temp - delta
    need_fit   = _warmth_need(t_eff)        # 引擎 F009/F010/F011/F012 用
    need_truth = max(1, 26 - t_eff)         # 衣橱保暖极值告警用

**以下系数都是经验值，待真实数据校准**；全部提到顶部常量，可用环境变量覆盖，
便于灰度期间按真实反馈调整，而不用改业务代码。默认开关为 1；显式设 0 才回退
旧的「只看气温」口径。
"""
from __future__ import annotations

import os

CLIMATE_MODIFIER = os.getenv("WARDROBE_CLIMATE_MODIFIER", "1") == "1"

# ---- 经验系数（待真实数据校准）-------------------------------------------
# 湿度：相对湿度高于 55% 后，每 1% 折算的魔法穿透温度。封顶 3℃。
HUMID_BASELINE = 55.0
DELTA_HUMID_COEF = float(os.getenv("WARDROBE_CLIMATE_HUMID_COEF", "0.12"))
DELTA_HUMID_MAX = float(os.getenv("WARDROBE_CLIMATE_HUMID_MAX", "3.0"))
# 风速：高于 8km/h 后每 1km/h 的穿透温度；封顶 4℃。
WIND_BASELINE = 8.0
DELTA_WIND_COEF = float(os.getenv("WARDROBE_CLIMATE_WIND_COEF", "0.15"))
DELTA_WIND_MAX = float(os.getenv("WARDROBE_CLIMATE_WIND_MAX", "4.0"))
# 纬度：高于 30°N 后每 1° 的寒冷修正；下限 -1℃、上限 3℃。
LAT_BASELINE = 30.0
DELTA_LAT_COEF = float(os.getenv("WARDROBE_CLIMATE_LAT_COEF", "0.15"))
DELTA_LAT_MIN = -1.0
DELTA_LAT_MAX = float(os.getenv("WARDROBE_CLIMATE_LAT_MAX", "3.0"))
# 三项合计封顶，防止极端参数把 need_fit 抬到「冬天无衣可穿」。
DELTA_TOTAL_MAX = float(os.getenv("WARDROBE_CLIMATE_TOTAL_MAX", "8.0"))
# need_fit 硬过滤封顶：极寒时 26-t_eff 会远超单套可达折算，若不封顶
# F010 会把全部搭配杀光（「越冷越没衣服穿」）。need_truth 不封顶，照实告警。
FIT_NEED_CAP = float(os.getenv("WARDROBE_CLIMATE_FIT_CAP", "20.0"))
# 有 Open-Meteo 体感温度时优先用物理值：temp - apparent_temp，允许 -2~8℃。
APPARENT_DELTA_MIN = -2.0
APPARENT_DELTA_MAX = 8.0

# 防风折扣软着陆：风速 < 20km/h 一律不折扣；大风时非防风外层打 0.88 折。
# 折扣只作用于外层，且外层明确带防风/冲锋衣/硬壳等语义时不打折。
WINDPROOF_WIND_START = float(os.getenv("WARDROBE_CLIMATE_WINDPROOF_WIND_START", "20.0"))
WINDPROOF_FACTOR = float(os.getenv("WARDROBE_CLIMATE_WINDPROOF_FACTOR", "0.88"))
_WINDPROOF_KEYWORDS = ("冲锋衣", "防风", "硬壳", "滑雪", "机能", "冲锋裤")

# 告警极端化：真实气温 < 0℃ 且 need_truth - max_capacity >= 8℃ 才弹硬提醒。
ALERT_GAP = float(os.getenv("WARDROBE_CLIMATE_ALERT_GAP", "8.0"))
ALERT_TEMP_CEIL = float(os.getenv("WARDROBE_CLIMATE_ALERT_TEMP_CEIL", "0.0"))


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _num(value) -> float | None:
    """天气回包里可能是 None/字符串；脏值按未知处理，绝不抛异常打断推荐。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def climate_delta(temp, humidity=None, wind_kmh=None, lat=None,
                  apparent_temp=None) -> dict:
    """返回湿冷/大风/纬度修正；apparent_temp 有值时优先用它。"""
    t = _num(temp)
    if t is None:
        return {"total": 0.0, "humid": 0.0, "wind": 0.0, "lat": 0.0,
                "source": "none"}
    apparent = _num(apparent_temp)
    if apparent is not None:
        total = _clip(t - apparent, APPARENT_DELTA_MIN, APPARENT_DELTA_MAX)
        return {"total": round(total, 1), "humid": 0.0, "wind": 0.0,
                "lat": 0.0, "source": "apparent"}

    rh = _num(humidity)
    wind = _num(wind_kmh)
    latitude = _num(lat)
    humid = _clip((rh - HUMID_BASELINE) * DELTA_HUMID_COEF, 0.0, DELTA_HUMID_MAX) \
        if rh is not None else 0.0
    wind_d = _clip((wind - WIND_BASELINE) * DELTA_WIND_COEF, 0.0, DELTA_WIND_MAX) \
        if wind is not None else 0.0
    lat_d = _clip((latitude - LAT_BASELINE) * DELTA_LAT_COEF,
                  DELTA_LAT_MIN, DELTA_LAT_MAX) if latitude is not None else 0.0
    total = _clip(humid + wind_d + lat_d, 0.0, DELTA_TOTAL_MAX)
    return {
        "total": round(total, 1),
        "humid": round(humid, 1),
        "wind": round(wind_d, 1),
        "lat": round(lat_d, 1),
        "source": "heuristic",
    }


def snapshot_from_weather(weather: dict | None, city: str = "",
                          latitude=None) -> dict | None:
    """把天气回包压缩成气候快照；无有效气温时返回 None（不猜气候）。"""
    data = weather if isinstance(weather, dict) else {}
    temp = _num(data.get("temp"))
    if temp is None:
        return None
    lat = latitude if latitude is not None else data.get("latitude")
    return {
        "city": str(city or data.get("city") or ""),
        "temp": temp,
        "humidity": _num(data.get("humidity") if data.get("humidity") is not None
                         else data.get("relative_humidity_2m")),
        "wind_kmh": _num(data.get("wind_kmh") if data.get("wind_kmh") is not None
                         else data.get("wind_speed_10m")),
        "apparent_temp": _num(
            data.get("apparent_temp")
            if data.get("apparent_temp") is not None
            else (data.get("apparent_temperature")
                  if data.get("apparent_temperature") is not None
                  else data.get("apparent_temperature_mean"))),
        "latitude": _num(lat),
        "delta": climate_delta(
            temp,
            humidity=data.get("humidity") if data.get("humidity") is not None
            else data.get("relative_humidity_2m"),
            wind_kmh=data.get("wind_kmh") if data.get("wind_kmh") is not None
            else data.get("wind_speed_10m"),
            lat=lat,
            apparent_temp=data.get("apparent_temp")
            if data.get("apparent_temp") is not None
            else (data.get("apparent_temperature")
                  if data.get("apparent_temperature") is not None
                  else data.get("apparent_temperature_mean")),
        ),
    }


def windproof_factor(item) -> float:
    """单品是否防风：防风/冲锋衣/硬壳等语义直接放行，否则大风天打 0.88 折。"""
    if isinstance(item, dict):
        text = " ".join(str(item.get(k) or "") for k in
                        ("name", "sub_category", "fabric", "category"))
    else:
        text = " ".join(str(getattr(item, k, "") or "") for k in
                        ("name", "sub_category", "fabric", "category"))
    return 1.0 if any(k in text for k in _WINDPROOF_KEYWORDS) else WINDPROOF_FACTOR
