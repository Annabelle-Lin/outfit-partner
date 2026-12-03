# -*- coding: utf-8 -*-
"""P0 / P0.5 首页缓存行为探针（不跑 28s 引擎，秒级返回）。

用法：
    PYTHONPATH=. C:/Python311/python.exe scripts/perf_cache_probe.py

实验内容（P0.5 起缓存为 SQLite 跨进程共享，带 singleflight）：
  1. 缓存键字段逐项变更 → 是否换 key（失效矩阵）
  2. 多进程一致性：父进程写入，子进程是否可见
  3. 并发击穿：N 线程同时 miss 时实际计算次数（singleflight 应 ≈1）
  4. 缓存库是否随 DATABASE_URL 隔离（不串生产库）
"""
import json
import os
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DATABASE_URL", "sqlite:///C:/Users/31032/wardrobe_cache_test.db")

from app.api.chat import (  # noqa: E402
    _home_cache_get, _home_cache_key, _home_cache_put,
)
from app import recommend_cache as RC  # noqa: E402


def base_fixtures():
    items = [SimpleNamespace(item_id=f"t{i:02d}",
                             updated_at=datetime(2026, 12, 1, 10, 0, 0))
             for i in range(1, 6)]
    user = SimpleNamespace(
        user_id="u1", pref_color=5, pref_style=5, pref_comfort=5,
        pref_occasion=5, pref_fabric=5, body_shape="匀称", wardrobe_goal="balanced")
    session = SimpleNamespace(
        user_id="u1", constraints={"scene": "home"}, shown_outfit_ids=[],
        weather_temp=22.0, weather_temp_min=15.0, weather_temp_max=26.0,
        weather_rain="无降雨", weather_rain_prob=0, weather_city="福州")
    return items, user, session


def key_of(items=None, user=None, session=None, profile=None, temp_pref=None):
    items, user, session = items or base_fixtures()[0], user or base_fixtures()[1], session or base_fixtures()[2]
    return _home_cache_key(user.user_id, items, session, user,
                           profile or {}, temp_pref or {})


def invalidation_matrix():
    items, user, session = base_fixtures()
    base = key_of(items, user, session)
    cases = []

    def probe(label, changed):
        cases.append({"change": label, "key_changed": changed != base})

    i2 = [SimpleNamespace(item_id=x.item_id, updated_at=x.updated_at) for x in items]
    i2[0].updated_at = datetime(2026, 12, 3, 1, 0, 0)
    probe("衣橱 updated_at 变化", key_of(i2, user, session))

    i3 = [SimpleNamespace(item_id=x.item_id, updated_at=x.updated_at) for x in items]
    i3.append(SimpleNamespace(item_id="t99", updated_at=datetime(2026, 12, 1)))
    probe("新增单品", key_of(i3, user, session))

    for field, val in (("weather_temp", 23.0), ("weather_temp_min", 14.0),
                       ("weather_temp_max", 27.0), ("weather_rain", "小雨"),
                       ("weather_rain_prob", 60), ("weather_city", "北京")):
        s = SimpleNamespace(**vars(session))
        setattr(s, field, val)
        probe(f"天气 {field} 变化", key_of(items, user, s))

    u = SimpleNamespace(**vars(user))
    u.pref_color = 3
    probe("用户长期偏好变化", key_of(items, u, session))

    u = SimpleNamespace(**vars(user))
    u.wardrobe_goal = "capsule"
    probe("wardrobe_goal 变化", key_of(items, u, session))

    s = SimpleNamespace(**vars(session))
    s.constraints = {"scene": "home", "exclude_colors": ["黑"]}
    probe("constraints 多出业务键（不缓存）", key_of(items, user, s))

    s = SimpleNamespace(**vars(session))
    s.shown_outfit_ids = ["a_b_c"]
    probe("shown_outfit_ids 非空（不缓存）", key_of(items, user, s))

    probe("临时偏好非空（不缓存）", key_of(items, user, session, temp_pref={"color": "亮色"}))
    probe("画像输出变化", key_of(items, user, session, profile={"color": {"黑": 2.4}}))
    return cases


def cross_process():
    key = key_of()
    RC.put(key, [{"outfit_id": "probe"}], "probe")
    code = (
        "import json,sys;sys.path.insert(0,r'" + str(ROOT) + "');"
        "from app.api.chat import _home_cache_get;"
        "tup=lambda x: tuple(tup(i) for i in x) if isinstance(x,list) else x;"
        "print(json.dumps(_home_cache_get(tup(json.loads(sys.argv[1])))))"
    )
    r = subprocess.run([sys.executable, "-c", code, json.dumps(key, default=str)],
                       capture_output=True, text=True)
    child = r.stdout.strip()
    return {"parent_hit": _home_cache_get(key) is not None,
            "child_hit": child not in ("null", "", "None"),
            "child_raw": child[:120], "stderr": r.stderr[-200:]}


def stampede(n=8, delay=0.6):
    """singleflight：N 线程同时 miss，只有一个抢到占位去『计算』。"""
    key = ("stampede", "probe", os.getpid())
    RC.release(key, "any")  # 清残留占位
    # 确保缓存里没有
    RC.get(key)
    calls = []
    lock = threading.Lock()

    def worker():
        c = RC.get(key)
        if c is not None:
            return
        owner = f"{os.getpid()}:{threading.get_ident()}"
        if RC.try_own(key, owner):
            with lock:
                calls.append(1)
            import time
            time.sleep(delay)
            RC.put(key, [{"outfit_id": "x"}], "x")
        else:
            hit = RC.wait_for(key, timeout=3)
            if hit is None:
                # 等不到就降级自己算（与线上一致）
                with lock:
                    calls.append(1)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {"threads": n, "actual_engine_calls": len(calls),
            "note": "singleflight 下应远小于线程数；无占位时等于线程数。"}


result = {
    "cache_db": str(RC._CACHE_DB),
    "stats": RC.stats(),
    "invalidation_matrix": invalidation_matrix(),
    "cross_process": cross_process(),
    "stampede": stampede(),
}
print(json.dumps(result, ensure_ascii=False, indent=2))
