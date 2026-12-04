# -*- coding: utf-8 -*-
"""天气模块（计划书 13.3）—— Open-Meteo 实时天气。

GET /weather       获取默认城市天气
GET /weather?city= 获取指定城市天气

数据源：Open-Meteo（https://open-meteo.com/，CC BY 4.0）。
零密钥、非商用免费；接口返回的数据如需公开展示，请署名
"Weather data by Open-Meteo.com"。

策略：
- 常用中国城市走内置坐标表，未知城市走 Open-Meteo Geocoding API；
- 内存缓存 30 分钟，避免频繁打外部 API；
- 常驻城市（个人资料里的城市）由后台任务定时预热：服务启动即预热一轮，
  之后每 30 分钟刷新；多个城市合并成一次请求，失败不覆盖旧缓存；
- 对话中临时提到的其他城市仍按需爬取，不做预热；
- 外部服务失败/超时时先用该城市上一次成功结果兜底并标注 stale，
  从未成功过才如实返回 unavailable + 空温度，绝不返回伪造温度。
"""
import asyncio
import json
import threading
import time

import httpx
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api import ok
from app.config import DATA_DIR
from app.db import User, get_db

router = APIRouter()

_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_CACHE_TTL = 30 * 60  # 当前温度缓存 30 分钟；daily 最高/最低随同一次请求返回，跨天自然更新
_PREFETCH_INTERVAL = 30 * 60  # 常驻城市预热周期，与缓存 TTL 对齐
_TIMEOUT = 8.0
_SHORT_TIMEOUT = 3.0  # 熔断期探活超时：避免长等待，又能在外部服务恢复后第一时间自愈

# 常用城市坐标表（纬度, 经度），覆盖产品说明中的可选城市
_CITY_COORDS = {
    "北京": (39.9042, 116.4074),
    "上海": (31.2304, 121.4737),
    "广州": (23.1291, 113.2644),
    "深圳": (22.5431, 114.0579),
    "杭州": (30.2741, 120.1551),
    "成都": (30.5728, 104.0668),
    "武汉": (30.5928, 114.3055),
    "南京": (32.0603, 118.7969),
    "西安": (34.3416, 108.9398),
    "福州": (26.0745, 119.2965),
    "厦门": (24.4798, 118.0894),
    "重庆": (29.5630, 106.5516),
    "天津": (39.0842, 117.2010),
    "苏州": (31.2989, 120.5853),
    "长沙": (28.2282, 112.9388),
    "青岛": (36.0671, 120.3826),
    "昆明": (24.8801, 102.8329),
    "哈尔滨": (45.8038, 126.5349),
    "沈阳": (41.8057, 123.4315),
    "郑州": (34.7466, 113.6254),
    # 珠三角 / 长三角常见城市：Open-Meteo geocoding 对中文名会解析错城市
    # （实测「珠海」落到山东日照、「东莞」落到湛江），必须走内置准确坐标。
    "珠海": (22.2710, 113.5767),
    "东莞": (23.0207, 113.7518),
    "佛山": (23.0218, 113.1214),
    "中山": (22.5626, 113.4220),
    "惠州": (23.1116, 114.4244),
    "汕头": (23.3541, 116.6816),
    "湛江": (21.2707, 110.3586),
    "无锡": (31.5689, 120.2886),
    "常州": (31.8108, 119.9736),
    "宁波": (29.8683, 121.5440),
    "温州": (27.9948, 120.6994),
    "合肥": (31.8206, 117.2272),
    "南昌": (28.6829, 115.8581),
    "济南": (36.6512, 117.1201),
    "太原": (37.8706, 112.5489),
    "石家庄": (38.0428, 114.5149),
    "长春": (43.8171, 125.3235),
    "大连": (38.9140, 121.6147),
    "贵阳": (26.6470, 106.6302),
    "南宁": (22.8170, 108.3665),
    "海口": (20.0440, 110.1999),
    "兰州": (36.0611, 103.8343),
    "乌鲁木齐": (43.8256, 87.6168),
    "西宁": (36.6171, 101.7782),
    "银川": (38.4872, 106.2309),
    "呼和浩特": (40.8426, 111.7492),
    "拉萨": (29.6520, 91.1721),
    "中国香港": (22.3193, 114.1694),
    "中国澳门": (22.1987, 113.5439),
}

# 地名归一化：用户在资料里写「上海市 / 北京市 / 纽约市」时，
# Open-Meteo geocoding 会把「上海市」解析到美国伊利诺伊州的一个小镇，
# 「北京市」干脆查无结果。去掉常见行政后缀后再查表/查外部接口。
_CITY_SUFFIXES = ("自治州", "地区", "市", "区", "县")

# 中文城市名 -> Open-Meteo 可识别的英文查询词。
# 官方文档把「纽约」列为可输入示例，但 geocoding 接口不认中文别名，必须显式映射。
_CITY_ALIAS = {
    "纽约": "New York",
    "伦敦": "London",
    "巴黎": "Paris",
    "首尔": "Seoul",
    "东京": "Tokyo",
    "新加坡": "Singapore",
    "泉州": "Quanzhou",
    "厦门": "Xiamen",
    "福州": "Fuzhou",
}


def _normalize_city(city: str) -> str:
    """去掉「市/区/县/地区/自治州」等后缀，保留核心城市名。"""
    name = (city or "").strip()
    for suffix in _CITY_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix) + 1:
            return name[:-len(suffix)]
    return name

# 内存缓存：{city: (timestamp, data)}
# 后台预热线程与请求线程同时读写，统一用一把锁保护。
_cache: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.RLock()
# 磁盘缓存：uvicorn --reload / 重启会清空内存，外网抖动时若刚好没有历史结果，
# 天气卡只能空白。把成功结果落盘，重启后仍能用真实历史值兜底（前端标注「缓存」）。
_CACHE_FILE = DATA_DIR / "weather_cache.json"
_PERSIST_TTL = 24 * 60 * 60  # 超过 1 天的旧缓存不再作为兜底


def _load_persistent_cache() -> None:
    try:
        raw = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    now = time.time()
    for city, item in (raw or {}).items():
        if not isinstance(item, dict) or "ts" not in item or "data" not in item:
            continue
        ts = float(item["ts"])
        if now - ts <= _PERSIST_TTL:
            data = item["data"]
            if isinstance(data, dict) and not data.get("fetched_at"):
                # 旧版本落盘的缓存没有抓取时间：用落盘时间戳补上，
                # 保证前端「更新于」不会空白，也不会把旧缓存误当成刚刚抓的。
                data = dict(data)
                data["fetched_at"] = time.strftime("%m-%d %H:%M", time.localtime(ts))
            _cache[city] = (ts, data)


def _save_persistent_cache() -> None:
    """持久化实时天气与逐日预报，供重启/外部失败时兜底。"""
    with _CACHE_LOCK:
        now = time.time()
        payload = {}
        for key, (ts, data) in _cache.items():
            if now - ts > _PERSIST_TTL:
                continue
            if ":" in key:
                # 逐日预报 key 形如 forecast:{city}:{days}
                if (data.get("source") or "").startswith("open-meteo"):
                    payload[key] = {"ts": ts, "data": data}
            elif data.get("source") == "open-meteo":
                payload[key] = {"ts": ts, "data": data}
        try:
            tmp = _CACHE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_CACHE_FILE)
        except Exception:
            pass


_load_persistent_cache()

# 失败熔断：{city: 上次失败时间戳}。
# 背景：外网不通时每次 _fetch_weather 都吃满 _TIMEOUT(8s) 才返回 None，
# 建会话/天气问答同步调用会导致用户干等 8 秒。失败后短时间内直接快速返回 None，
# 避免反复吃超时；熔断期比成功缓存 TTL 短，网络恢复后能较快重试。
_FAIL_COOLDOWN = 10 * 60  # 10 分钟
_fail_cache: dict[str, float] = {}


def _is_failing(city: str) -> bool:
    """该城市是否处于失败熔断期。"""
    ts = _fail_cache.get(city)
    return ts is not None and (time.time() - ts) < _FAIL_COOLDOWN


def _mark_fail(city: str) -> None:
    _fail_cache[city] = time.time()


def _geocode_city(city: str) -> tuple[float, float] | None:
    """城市名 -> 经纬度。

    先归一化去行政后缀，再查内置表；未命中依次用中文名、英文别名调
    Open-Meteo Geocoding API。中文名直查会误命中海外同名地名（上海市→美国），
    所以归一化必须在查表和外部查询之前做。
    """
    name = _normalize_city(city)
    if not name:
        return None
    if name in _CITY_COORDS:
        return _CITY_COORDS[name]

    queries = [(name, "zh")]
    alias = _CITY_ALIAS.get(name)
    if alias and alias != name:
        queries.append((alias, "en"))
    for query, language in queries:
        try:
            resp = httpx.get(
                _GEOCODE_URL,
                params={"name": query, "count": 5, "language": language, "format": "json"},
                timeout=_TIMEOUT,
            )
            resp.raise_for_status()
            results = resp.json().get("results") or []
            if results:
                hit = results[0]
                return hit["latitude"], hit["longitude"]
        except Exception:
            continue
    return None


def _rain_desc(precipitation: float, rain_prob: float | None) -> str:
    """把降水量/降水概率映射为前端友好的文案。"""
    if precipitation <= 0:
        return "无降雨"
    if precipitation < 2.5:
        return "小雨"
    if precipitation < 8:
        return "中雨"
    return "大雨"


def _num_or_none(value):
    """天气接口偶发返回 null/字符串；脏值按未知处理，不让气候修正打断推荐。"""
    if value is None or value == "":
        return None
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _parse_forecast(city: str, data: dict) -> dict | None:
    """把 Open-Meteo forecast 响应解析成前端/推荐共用的天气快照。"""
    current = data.get("current") or {}
    temp = current.get("temperature_2m")
    if temp is None:
        return None
    precipitation = current.get("precipitation", 0.0) or 0.0
    probs = (data.get("hourly") or {}).get("precipitation_probability") or []
    rain_prob = probs[0] if probs else None

    # 当天最低/最高温（daily 第 0 天即今天）
    daily = data.get("daily") or {}
    def _first(key):
        arr = daily.get(key) or []
        return arr[0] if arr else None
    t_max = _first("temperature_2m_max")
    t_min = _first("temperature_2m_min")
    d_code = _first("weather_code")
    weather_code = current.get("weather_code")
    if weather_code is None:
        weather_code = d_code

    return {
        "city": city,
        "temp": round(float(temp), 1),
        "temp_max": None if t_max is None else round(float(t_max), 1),
        "temp_min": None if t_min is None else round(float(t_min), 1),
        "weather_code": None if weather_code is None else int(weather_code),
        "rain": _rain_desc(float(precipitation), rain_prob),
        "rain_probability": rain_prob,
        # 地域气候修正（灰度）：湿冷/大风/体感温度，缺省 None 表示未知不折算。
        "humidity": _num_or_none(current.get("relative_humidity_2m")),
        "wind_kmh": _num_or_none(current.get("wind_speed_10m")),
        "apparent_temp": _num_or_none(current.get("apparent_temperature")),
        "latitude": _num_or_none(data.get("latitude")),
        "source": "open-meteo",
        "fetched_at": time.strftime("%m-%d %H:%M"),
    }


def _fetch_weather(city: str, timeout: float | None = None) -> dict | None:
    """调用 Open-Meteo 获取当前天气；失败返回 None。

    熔断期不再「直接返回 None」，而是用更短超时（_SHORT_TIMEOUT）继续尝试：
    外网抖动时仍避免吃满 8s，但外部服务恢复后能第一时间自愈，不会让首页
    天气卡因一次偶发超时空白整整 10 分钟。
    """
    if timeout is None:
        timeout = _SHORT_TIMEOUT if _is_failing(city) else _TIMEOUT
    coords = _geocode_city(city)
    if not coords:
        # 城市名无法识别通常是永久的，但同样纳入熔断避免反复 geocode
        _mark_fail(city)
        return None
    lat, lon = coords
    try:
        resp = httpx.get(
            _FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,precipitation,weather_code,"
                           "relative_humidity_2m,apparent_temperature,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,weather_code",
                "hourly": "precipitation_probability",
                "forecast_days": 1,
                "timezone": "Asia/Shanghai",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = _parse_forecast(city, resp.json())
        if data is None:
            _mark_fail(city)
            return None
        _fail_cache.pop(city, None)  # 成功即清熔断，网络恢复后立即生效
        return data
    except Exception:
        _mark_fail(city)
        return None


def _fetch_weather_batch(cities: list[str], timeout: float | None = None) -> dict[str, dict]:
    """一次请求抓取多个城市的当前天气，返回 {city: data}。

    Open-Meteo 支持逗号分隔多坐标，响应为数组且顺序与入参一致。
    单个城市解析失败只跳过该城市；整体失败返回空字典，由调用方降级逐城单查。
    """
    coord_map: dict[str, tuple[float, float]] = {}
    for city in cities:
        coords = _geocode_city(city)
        if coords:
            coord_map[city] = coords
    if not coord_map:
        return {}
    try:
        resp = httpx.get(
            _FORECAST_URL,
            params={
                "latitude": ",".join(str(v[0]) for v in coord_map.values()),
                "longitude": ",".join(str(v[1]) for v in coord_map.values()),
                "current": "temperature_2m,precipitation,weather_code,"
                           "relative_humidity_2m,apparent_temperature,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,weather_code",
                "hourly": "precipitation_probability",
                "forecast_days": 1,
                "timezone": "Asia/Shanghai",
            },
            timeout=timeout or _TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        results = payload if isinstance(payload, list) else [payload]
        out: dict[str, dict] = {}
        for city, raw in zip(coord_map.keys(), results):
            parsed = _parse_forecast(city, raw or {})
            if parsed:
                out[city] = parsed
        return out
    except Exception:
        return {}


def _cache_is_fresh(city: str) -> bool:
    """缓存是否仍在 30 分钟有效期内。"""
    with _CACHE_LOCK:
        cached = _cache.get(city)
    return bool(cached and time.time() - cached[0] < _CACHE_TTL)


def _store_weather(city: str, data: dict) -> None:
    """写入内存缓存 + 落盘，并清除该城市的失败熔断。"""
    with _CACHE_LOCK:
        _cache[city] = (time.time(), data)
        _fail_cache.pop(city, None)
    _save_persistent_cache()


def cached_weather(city: str) -> dict | None:
    """只读取内存里的同城天气快照，不触发外网。

    前端传来的 payload 可能只有温度（老前端），气候维度从这里补齐；
    缓存没有就返回 None，由调用方回落到城市纬度，绝不为补参数打外网。
    """
    city = (city or "").strip()
    with _CACHE_LOCK:
        hit = _cache.get(city)
    return hit[1] if hit else None


def prefetch_city(city: str, force: bool = False) -> bool:
    """预热单个城市。缓存新鲜且非 force 时跳过；返回是否拿到新数据。"""
    city = (city or "").strip()
    if not city:
        return False
    if not force and _cache_is_fresh(city):
        return False
    data = _fetch_weather(city)
    if data is None:
        return False
    _store_weather(city, data)
    return True


def prefetch_city_sync(city: str, timeout: float = 1.5) -> dict | None:
    """同步预热单个城市并返回天气数据，供「改城市」资料保存时一并回传前端。

    用短超时（默认 1.5s）避免拖慢资料保存；成功即写缓存，失败返回 None，
    由调用方回退到后台异步重试。前端拿到返回数据可直接渲染，零额外请求。
    """
    city = (city or "").strip()
    if not city:
        return None
    data = _fetch_weather(city, timeout=timeout)
    if data is None:
        return None
    _store_weather(city, data)
    return data


def prefetch_cities(cities: list[str], force: bool = False) -> dict[str, bool]:
    """批量预热常驻城市；批量请求失败自动降级为逐城单查。"""
    targets: list[str] = []
    for city in dict.fromkeys((c or "").strip() for c in cities):
        if not city:
            continue
        if not force and _cache_is_fresh(city):
            continue
        targets.append(city)
    if not targets:
        return {}

    results: dict[str, bool] = {}
    batch = _fetch_weather_batch(targets)
    if batch:
        for city, data in batch.items():
            _store_weather(city, data)
            results[city] = True
    else:
        for city in targets:
            results[city] = prefetch_city(city, force=True)
    _save_persistent_cache()
    return results


def prefetch_all_users(force: bool = False) -> dict[str, bool]:
    """预热所有用户资料里的常用城市（去重），供启动与定时循环调用。"""
    from app.db import SessionLocal, User

    db = SessionLocal()
    try:
        cities = [row[0] for row in db.query(User.city)
                  .filter(User.city.isnot(None), User.city != "").all()]
    except Exception:
        cities = []
    finally:
        db.close()
    return prefetch_cities(cities, force=force)


def prefetch_city_async(city: str, force: bool = True) -> None:
    """用户改城市时后台预热，不阻塞资料保存请求。

    外网抖动时单次抓取可能失败；后台线程连续重试 3 次（0/2/5s），
    保证新城市在用户保存资料后的十几秒内一定有缓存可命中。
    """
    def _run():
        for attempt, delay in enumerate((0, 2, 5)):
            if delay:
                time.sleep(delay)
            if prefetch_city(city, force=True):
                return
    threading.Thread(target=_run, daemon=True).start()


async def prefetch_loop() -> None:
    """服务生命周期内的后台预热循环：启动即跑一轮，之后每 30 分钟一轮。"""
    while True:
        try:
            await asyncio.to_thread(prefetch_all_users)
        except Exception:
            pass
        await asyncio.sleep(_PREFETCH_INTERVAL)


def _fetch_forecast_remote(city: str, days: int, timeout: float) -> dict | None:
    """实际调用 Open-Meteo 取未来 N 天逐日预报；失败返回 None。"""
    fail_key = f"forecast:{city}"
    coords = _geocode_city(city)
    if not coords:
        _mark_fail(fail_key)
        return None
    lat, lon = coords
    try:
        resp = httpx.get(
            _FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "daily": "temperature_2m_max,temperature_2m_min,"
                         "precipitation_probability_max,weather_code,"
                         # 地域气候修正（灰度）：体感温度 + 最大风速；
                         # Open-Meteo daily 不提供平均湿度，湿度维度仅实时天气有。
                         "apparent_temperature_mean,wind_speed_10m_max",
                "forecast_days": days,
                "timezone": "Asia/Shanghai",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        daily = (payload.get("daily") or {})
        dates = daily.get("time") or []
        t_max = daily.get("temperature_2m_max") or []
        t_min = daily.get("temperature_2m_min") or []
        probs = daily.get("precipitation_probability_max") or []
        codes = daily.get("weather_code") or []
        apparent = daily.get("apparent_temperature_mean") or []
        winds = daily.get("wind_speed_10m_max") or []
        if not dates or not t_max or not t_min:
            _mark_fail(fail_key)
            return None
        out_days = []
        for i, d in enumerate(dates):
            hi = t_max[i] if i < len(t_max) and t_max[i] is not None else None
            lo = t_min[i] if i < len(t_min) and t_min[i] is not None else None
            prob = probs[i] if i < len(probs) else None
            out_days.append({
                "date": d,
                "temp_max": round(float(hi), 1) if hi is not None else None,
                "temp_min": round(float(lo), 1) if lo is not None else None,
                "rain_probability": prob,
                "weather_code": int(codes[i]) if i < len(codes) and codes[i] is not None else None,
                "apparent_temp": _num_or_none(apparent[i]) if i < len(apparent) else None,
                "wind_kmh": _num_or_none(winds[i]) if i < len(winds) else None,
            })
        _fail_cache.pop(fail_key, None)  # 成功即清熔断，网络恢复后立即生效
        return {"city": city, "days": out_days,
                "latitude": _num_or_none(payload.get("latitude")),
                "source": "open-meteo-forecast"}
    except Exception:
        _mark_fail(fail_key)
        return None


def _fetch_forecast(city: str, days: int = 7, timeout: float | None = None) -> dict | None:
    """取未来 N 天预报：缓存命中秒回；外部抖动时短超时重试 + 历史快照兜底。

    chat.py 旅游场景直接调用本函数（不经过 /forecast 路由），所以自愈逻辑
    必须放在这里，否则对话仍会回「暂时取不到北京未来天气」。

    timeout 为调用方给出的「剩余总时限」，直接下传给 httpx 的 socket 超时；
    不用线程池假装取消请求——剩余时间不够就缩短等待或放弃重试，避免堆积后台线程。
    """
    days = max(1, min(16, int(days or 7)))  # Open-Meteo 免费额度最多 16 天
    budget = float(timeout) if timeout and float(timeout) > 0 else None
    cache_key = f"forecast:{city}:{days}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _cache.get(cache_key)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1] | {"cached": True}

    # 第一轮：正常超时；熔断期改短超时，且都不超过剩余总时限
    base = min(_TIMEOUT, budget) if budget else _TIMEOUT
    first_timeout = _SHORT_TIMEOUT if _is_failing(f"forecast:{city}") else base
    if budget:
        first_timeout = min(first_timeout, budget)
    data = _fetch_forecast_remote(city, days, first_timeout)
    if data is None:
        # 剩余时间不足以再试一次就直接用历史快照兜底，不再发起第二个请求
        if not budget or budget - first_timeout >= 1.0:
            second = min(_SHORT_TIMEOUT, budget - first_timeout) if budget else _SHORT_TIMEOUT
            data = _fetch_forecast_remote(city, days, second)
    if data is not None:
        with _CACHE_LOCK:
            _cache[cache_key] = (time.time(), data)
        _save_persistent_cache()
        return data

    # 外部持续失败：同一城市同一天数的历史快照兜底（非伪造），标注 stale
    if cached:
        return cached[1] | {"cached": True, "stale": True}
    return None


def forecast_summary(forecast: dict, days: int | None = None) -> dict | None:
    """把逐日预报压缩成推荐可用的「代表温度 + 区间 + 降雨」。

    代表温度取各日 (max+min)/2 的均值，贴合 26℃ 穿衣法用的是体感均温；
    同时给出整段的最低温/最高温供文案标注区间，降雨取期间最大概率。
    """
    if not forecast or not forecast.get("days"):
        return None
    day_list = forecast["days"][:days] if days else forecast["days"]
    day_list = [d for d in day_list if d.get("temp_max") is not None and d.get("temp_min") is not None]
    if not day_list:
        return None
    mids = [(d["temp_max"] + d["temp_min"]) / 2 for d in day_list]
    rep = round(sum(mids) / len(mids), 1)
    t_min = min(d["temp_min"] for d in day_list)
    t_max = max(d["temp_max"] for d in day_list)
    probs = [d.get("rain_probability") for d in day_list if d.get("rain_probability") is not None]
    rain_prob = max(probs) if probs else None
    rain = "有降雨" if (rain_prob is not None and rain_prob >= 50) else "无降雨"
    apparents = [d.get("apparent_temp") for d in day_list if d.get("apparent_temp") is not None]
    winds = [d.get("wind_kmh") for d in day_list if d.get("wind_kmh") is not None]
    return {
        "city": forecast.get("city", ""),
        "temp": rep,
        "temp_min": t_min,
        "temp_max": t_max,
        "rain": rain,
        "rain_probability": rain_prob,
        # 地域气候修正（灰度）：体感取均值、风速取期间最大值，均允许未知。
        "apparent_temp": round(sum(apparents) / len(apparents), 1) if apparents else None,
        "wind_kmh": max(winds) if winds else None,
        "latitude": forecast.get("latitude"),
        "source": forecast.get("source", "open-meteo-forecast"),
        "day_count": len(day_list),
        "start_date": day_list[0].get("date"),
        "end_date": day_list[-1].get("date"),
    }


@router.get("/forecast")
def get_forecast(city: str = Query(default="福州", description="城市名，如 厦门"),
                 days: int = Query(default=7, ge=1, le=16, description="预报天数，1-16")):
    """获取未来 N 天逐日预报（旅游场景）。

    返回 data.days 为逐日 {date,temp_max,temp_min,rain_probability,weather_code}；
    外部失败时 data 为 None（不伪造未来天气），source 标识来源。
    """
    city = (city or "").strip()
    if not city:
        return {"code": 400, "msg": "城市不能为空", "data": None}
    # 缓存命中、短超时重试、历史快照兜底都在 _fetch_forecast 内，
    # chat.py 的旅游对话直接调它，路由层不重复实现，避免两条链路行为不一致。
    data = _fetch_forecast(city, days)
    if data is not None:
        return ok(data=data)
    return ok(data={"city": city, "days": [], "source": "unavailable",
                    "message": "暂时无法获取该城市未来天气，请稍后再试"})


@router.get("")
def get_weather(
    city: str = Query(default="", description="城市名，如 上海；留空则按 user_id 读个人资料"),
    user_id: str = Query(default="", description="用户 id；city 留空时从个人资料取常用城市"),
    db: Session = Depends(get_db),
):
    """获取天气（温度 + 降雨）。

    城市来源优先级：显式 city > 个人资料常用城市 > 默认福州。
    前端启动时会把两者都传上来；即使前端没读到资料里的城市，后端也能
    按 user_id 自己取，保证「个人资料城市 → 首页天气」这条链路不中断。

    返回 source 语义：
    - open-meteo      实时数据
    - unavailable     外部服务失败/超时，如实返回空温度，不返回伪造数据
    - city_not_found  城市无法识别（拼写错误或不存在的城市），不返回伪造温度
    """
    city = (city or "").strip()
    if not city and (user_id or "").strip():
        user = db.query(User).filter(User.user_id == user_id.strip()).first()
        if user is None:
            return {"code": 404, "msg": "用户不存在", "data": None}
        city = (user.city or "").strip()
        if not city:
            return {"code": 400, "msg": "请先在个人资料里填写常用城市", "data": None}
    if not city:
        city = "福州"

    now = time.time()
    with _CACHE_LOCK:
        cached = _cache.get(city)
    if cached and now - cached[0] < _CACHE_TTL:
        return ok(data=cached[1] | {"cached": True})

    data = _fetch_weather(city)
    if data is not None:
        _store_weather(city, data)
        return ok(data=data)

    # 判断失败原因：能拿到坐标说明是外部服务问题，拿不到坐标说明城市名无法识别
    if _geocode_city(city) is None:
        return ok(data={
            "city": city,
            "temp": None,
            "rain": "未知",
            "source": "city_not_found",
            "message": "未识别该城市，请检查城市名称或换一个城市",
        })

    # 取不到实时天气：先用该城市「上一次成功结果」兜底并标注 stale，
    # 避免天气卡整块空白；只有从没成功过才如实返回 unavailable。
    # 注意 stale 仍是真实历史数据（非伪造），前端会显式标注「缓存」。
    with _CACHE_LOCK:
        stale = _cache.get(city)
    if stale:
        return ok(data=stale[1] | {"cached": True, "stale": True})
    return ok(data={
        "city": city,
        "temp": None,
        "rain": "未知",
        "source": "unavailable",
        "message": "暂时无法获取实时天气，请稍后再试",
    })
