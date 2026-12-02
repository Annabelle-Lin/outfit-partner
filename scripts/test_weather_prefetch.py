# -*- coding: utf-8 -*-
"""天气定时预热专项验证：常驻城市批量预取 + 缓存兜底 + 改城市即时刷新。

全程 mock 外部 HTTP，不依赖 Open-Meteo 可用性；独立临时库与临时缓存文件。
运行：PYTHONPATH=. C:/Python311/python.exe scripts/test_weather_prefetch.py
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="wx_prefetch_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 'weather.db')}"
os.environ.pop("ZHIPU_API_KEY", None)
os.environ.pop("DEEPSEEK_API_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app                   # noqa: E402
from app.db import init_db, SessionLocal, User  # noqa: E402
from app.agent.engine import rule_repo     # noqa: E402
from app.api import weather                # noqa: E402

init_db()
rule_repo.load()
client = TestClient(app)

# 隔离缓存文件，避免污染真实 data/weather_cache.json
weather._CACHE_FILE = Path(_TMP) / "weather_cache.json"
weather._cache.clear()
weather._fail_cache.clear()

PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("   " + str(detail)[:140] if detail else ""))


def fake_data(city, temp=21.5):
    return {
        "city": city, "temp": temp, "temp_max": 25.0, "temp_min": 16.0,
        "weather_code": 3, "rain": "无降雨", "rain_probability": 0,
        "source": "open-meteo", "fetched_at": "12-01 17:00",
    }


RAW = {
    "current": {"temperature_2m": 21.5, "precipitation": 0.0, "weather_code": 3},
    "daily": {"temperature_2m_max": [25.0], "temperature_2m_min": [16.0], "weather_code": [3]},
    "hourly": {"precipitation_probability": [0]},
}


def fake_batch(cities, timeout=None):
    return {c: fake_data(c, 20.0 + i) for i, c in enumerate(cities)}


print("=" * 68)
print("1. 响应解析：daily 与抓取时间")
print("=" * 68)
p = weather._parse_forecast("厦门", RAW)
ck("解析出当前温度", p and p["temp"] == 21.5, p)
ck("解析出今日最高/最低", p and p["temp_max"] == 25.0 and p["temp_min"] == 16.0)
ck("带抓取时间 fetched_at", bool(p and p.get("fetched_at")), p and p.get("fetched_at"))
ck("无温度时返回 None", weather._parse_forecast("厦门", {}) is None)

print("=" * 68)
print("2. 单城市预热：跳过 / 强制 / 失败兜底")
print("=" * 68)
weather._cache.clear()
with patch.object(weather, "_fetch_weather", side_effect=lambda c, timeout=None: fake_data(c)) as f:
    ck("预热新城市成功", weather.prefetch_city("厦门") is True)
    ck("只请求一次", f.call_count == 1, f.call_count)
    ck("缓存已写入", "厦门" in weather._cache)
    ck("已落盘", weather._CACHE_FILE.exists())
    weather.prefetch_city("厦门")
    ck("缓存新鲜时跳过，不重复请求", f.call_count == 1, f.call_count)
    weather.prefetch_city("厦门", force=True)
    ck("force=True 强制刷新", f.call_count == 2, f.call_count)

with patch.object(weather, "_fetch_weather", return_value=None):
    ck("外部失败返回 False", weather.prefetch_city("厦门", force=True) is False)
    ck("旧缓存未被覆盖", weather._cache["厦门"][1]["temp"] == 21.5)

print("=" * 68)
print("3. 批量预热：合并请求 / 降级 / 部分失败")
print("=" * 68)
weather._cache.clear()
with patch.object(weather, "_fetch_weather_batch", side_effect=fake_batch) as fb:
    r = weather.prefetch_cities(["厦门", "上海", "厦门", "北京"])
    ck("城市去重后只请求 3 个", len(fb.call_args[0][0]) == 3, fb.call_args)
    ck("三城全部入缓存", set(r) == {"厦门", "上海", "北京"}, r)
    ck("缓存条数为 3", len(weather._cache) == 3, len(weather._cache))

with patch.object(weather, "_fetch_weather_batch", side_effect=fake_batch) as fb:
    weather.prefetch_cities(["厦门", "上海"])
    ck("全部新鲜时不发批量请求", fb.call_count == 0, fb.call_count)

weather._cache.clear()
with patch.object(weather, "_fetch_weather_batch", return_value={}), \
     patch.object(weather, "_fetch_weather", side_effect=lambda c, timeout=None: fake_data(c)) as fs:
    r = weather.prefetch_cities(["厦门", "上海"])
    ck("批量失败降级为逐城单查", fs.call_count == 2, fs.call_count)
    ck("降级后两城都成功", set(r) == {"厦门", "上海"}, r)

weather._cache.clear()
with patch.object(weather, "_fetch_weather_batch",
                  side_effect=lambda cities, timeout=None: {cities[0]: fake_data(cities[0])}):
    r = weather.prefetch_cities(["厦门", "上海"])
    ck("部分失败只跳过失败城市", r == {"厦门": True}, r)

print("=" * 68)
print("4. 用户资料城市：全量预热 / 改城市即时触发")
print("=" * 68)
db = SessionLocal()
try:
    db.add(User(user_id="u_wx_a", nickname="甲", username="wx_a", password_hash="x", city="厦门"))
    db.add(User(user_id="u_wx_b", nickname="乙", username="wx_b", password_hash="x", city="上海"))
    db.add(User(user_id="u_wx_c", nickname="丙", username="wx_c", password_hash="x", city=""))
    db.commit()
finally:
    db.close()

weather._cache.clear()
with patch.object(weather, "_fetch_weather_batch", side_effect=fake_batch):
    r = weather.prefetch_all_users()
    ck("只预热有城市的用户", set(r) == {"厦门", "上海"}, r)

reg = client.post("/api/v1/user/register",
                  json={"nickname": "天气测试", "password": "pw123456"})
uid = reg.json()["data"]["user"]["user_id"]
hdr = {"Authorization": "Bearer " + reg.json()["data"]["token"]}
with patch.object(weather, "prefetch_city_sync", return_value=None), \
     patch.object(weather, "prefetch_city_async") as pa:
    client.put("/api/v1/user/profile", headers=hdr, json={"user_id": uid, "city": "厦门"})
    ck("同步失败回退后台预热", pa.call_count == 1 and pa.call_args[0][0] == "厦门", pa.call_args)
    client.put("/api/v1/user/profile", headers=hdr, json={"user_id": uid, "city": "厦门"})
    ck("城市没变不重复预热", pa.call_count == 1, pa.call_count)

# 同步预热成功：天气随资料响应回传，前端零额外请求；且不触发后台预热
sync_wx = {"city": "南京", "temp": 23.3, "source": "open-meteo", "rain": "无降雨"}
with patch.object(weather, "prefetch_city_sync", return_value=sync_wx), \
     patch.object(weather, "prefetch_city_async") as pa2:
    r = client.put("/api/v1/user/profile", headers=hdr, json={"user_id": uid, "city": "南京"})
    ck("同步成功天气随响应回传", r.json()["data"].get("weather", {}).get("temp") == 23.3)
    ck("同步成功不触发后台预热", pa2.call_count == 0, pa2.call_count)

print("=" * 68)
print("5. 接口行为：预热命中 / 缓存兜底 / 未成功如实返回")
print("=" * 68)
weather._cache.clear()
weather._fail_cache.clear()
with patch.object(weather, "_fetch_weather", side_effect=lambda c, timeout=None: fake_data(c)):
    client.get("/api/v1/weather", params={"city": "厦门"})

with patch.object(weather, "_fetch_weather", side_effect=AssertionError("不应打外部")) as nf:
    r = client.get("/api/v1/weather", params={"city": "厦门"})
    d = r.json()["data"]
    ck("预热缓存命中直接返回", d.get("temp") == 21.5 and d.get("cached") is True, d)
    ck("命中时不打外部请求", nf.call_count == 0)

ts, data = weather._cache["厦门"]
weather._cache["厦门"] = (time.time() - 7200, data)
with patch.object(weather, "_fetch_weather", return_value=None):
    r = client.get("/api/v1/weather", params={"city": "厦门"})
    d = r.json()["data"]
    ck("外部失败用旧缓存兜底", d.get("temp") == 21.5 and d.get("stale") is True, d)
    ck("兜底带抓取时间", bool(d.get("fetched_at")), d.get("fetched_at"))

weather._cache.pop("青岛", None)
with patch.object(weather, "_fetch_weather", return_value=None), \
     patch.object(weather, "_geocode_city", return_value=(36.06, 120.38)):
    r = client.get("/api/v1/weather", params={"city": "青岛"})
    d = r.json()["data"]
    ck("从未成功如实返回 unavailable", d.get("source") == "unavailable" and d.get("temp") is None, d)

print("=" * 68)
print("6. 磁盘缓存跨重启加载")
print("=" * 68)
weather._cache.clear()
weather._load_persistent_cache()
ck("重启后从磁盘恢复缓存", "厦门" in weather._cache, list(weather._cache))
ck("恢复的数据带抓取时间", bool(weather._cache.get("厦门", (0, {}))[1].get("fetched_at")))

legacy = json.loads(weather._CACHE_FILE.read_text(encoding="utf-8"))
legacy["旧城"] = {
    "ts": time.time(),
    "data": {k: v for k, v in fake_data("旧城").items() if k != "fetched_at"},
}
weather._CACHE_FILE.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
weather._cache.clear()
weather._load_persistent_cache()
ck("旧格式缓存自动补抓取时间",
   bool(weather._cache.get("旧城", (0, {}))[1].get("fetched_at")),
   weather._cache.get("旧城", (0, {}))[1].get("fetched_at"))
ck("预热周期 30 分钟", weather._PREFETCH_INTERVAL == 1800, weather._PREFETCH_INTERVAL)

print("=" * 68)
print("7. 旅游预报：缓存命中 / 短超时重试 / 快照兜底")
print("=" * 68)
weather._cache.clear()
FAKE_FC = {
    "city": "北京",
    "days": [{"date": "2026-12-02", "temp_max": 8.0, "temp_min": -1.0,
              "rain_probability": 0, "weather_code": 3}],
    "source": "open-meteo-forecast",
}
with patch.object(weather, "_fetch_forecast_remote", return_value=FAKE_FC) as fr:
    r = weather._fetch_forecast("北京", 3)
    ck("预报首次抓取成功", bool(r and r["days"]), r)
    ck("首次只调用一次远程", fr.call_count == 1, fr.call_count)
    weather._fetch_forecast("北京", 3)
    ck("预报缓存命中秒回", fr.call_count == 1, fr.call_count)

ts0, d0 = weather._cache["forecast:北京:3"]
weather._cache["forecast:北京:3"] = (time.time() - 7200, d0)
with patch.object(weather, "_fetch_forecast_remote", return_value=None) as fr:
    r = weather._fetch_forecast("北京", 3)
    ck("外部失败用预报快照兜底",
       bool(r and r.get("stale") is True and r.get("days")), r)
    ck("失败时短超时重试一次", fr.call_count == 2, fr.call_count)

weather._cache.pop("forecast:上海:3", None)
with patch.object(weather, "_fetch_forecast_remote", return_value=None):
    ck("从未成功返回 None", weather._fetch_forecast("上海", 3) is None)

ck("预报写入磁盘缓存",
   "forecast:北京:3" in json.loads(weather._CACHE_FILE.read_text(encoding="utf-8")))

# 常见城市走内置坐标：零网络延迟，且不能被 geocoding 解析到错误城市
import time as _t  # noqa: E402
for _city in ("珠海", "东莞", "深圳", "苏州", "厦门"):
    _t0 = _t.time()
    _coords = weather._geocode_city(_city)
    ck(f"{_city} 内置坐标零延迟", bool(_coords) and (_t.time() - _t0) < 0.05, _coords)
_zh = weather._geocode_city("珠海")
_dg = weather._geocode_city("东莞")
ck("珠海坐标准确（非山东）", bool(_zh and 21 < _zh[0] < 24 and 112 < _zh[1] < 115), _zh)
ck("东莞坐标准确（非湛江）", bool(_dg and 22 < _dg[0] < 24 and 113 < _dg[1] < 115), _dg)

# 改城市同步预热：成功时返回天气数据并写缓存，供资料保存响应直接回传前端
with patch.object(weather, "_fetch_weather",
                  return_value={"city": "苏州", "temp": 24.5,
                                "source": "open-meteo", "rain": "无降雨"}) as sf:
    got = weather.prefetch_city_sync("苏州", timeout=1.5)
    ck("改城市同步预热返回天气", bool(got and got.get("temp") == 24.5), got)
    ck("同步预热用短超时", sf.call_args[1].get("timeout") == 1.5, sf.call_args)
    ck("同步预热写入缓存", "苏州" in weather._cache)

with patch.object(weather, "_fetch_weather", return_value=None):
    ck("同步预热失败返回 None", weather.prefetch_city_sync("无锡") is None)

# 改城市后台预热：外部连续抖动两次、第三次成功，后台线程必须重试到成功
import threading as _threading  # noqa: E402
_real_fetch = weather._fetch_weather
_calls = {"n": 0}
def _flaky(city, timeout=None):
    _calls["n"] += 1
    return None if _calls["n"] < 3 else {"city": city, "temp": 26.6,
                                        "source": "open-meteo", "rain": "无降雨"}
weather._fetch_weather = _flaky
weather._cache.pop("珠海", None)
weather.prefetch_city_async("珠海", force=True)
_deadline = time.time() + 20
while time.time() < _deadline and "珠海" not in weather._cache:
    time.sleep(0.1)
ck("改城市后台预热重试到成功", "珠海" in weather._cache and _calls["n"] == 3,
   (_calls["n"], "珠海" in weather._cache))
weather._fetch_weather = _real_fetch

print("=" * 68)
print(f"结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
print("=" * 68)
if FAIL:
    print("失败项：")
    for item in FAIL:
        print("  - " + item)
    sys.exit(1)
