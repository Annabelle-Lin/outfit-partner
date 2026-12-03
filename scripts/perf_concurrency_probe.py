# -*- coding: utf-8 -*-
"""高并发探针：同步路由跑 2.75s 引擎时，Event Loop 是否仍能响应 /health。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/perf_concurrency_probe.py [--n 20]

实验对象与线上一致：路由是 def（同步），FastAPI 丢线程池；引擎是真实
RecommendEngine.recommend()。并发探测 /health 的 P50/P95/max，若始终
< 100ms 则「阻塞整个 Event Loop 导致假死」的前提不成立，真实瓶颈是
GIL + anyio 线程池容量，而不是 Event Loop。
"""
import asyncio
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///C:/Users/31032/.wardrobe/wardrobe.db")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from app.agent.engine import RecommendContext, RecommendEngine, rule_repo  # noqa: E402
from app.db import ClothingItem, SessionLocal  # noqa: E402

PORT = 8399
N = 20
if "--n" in sys.argv:
    N = int(sys.argv[sys.argv.index("--n") + 1])

rule_repo.load()
ENGINE = RecommendEngine(rule_repo)
db = SessionLocal()
rows = (db.query(ClothingItem)
        .filter(ClothingItem.user_id == "u_699853bb").all())
db.close()
ITEMS = [{
    "item_id": i.item_id, "name": i.name, "category": i.category,
    "sub_category": i.sub_category, "color": i.color,
    "color_brightness": i.color_brightness, "season": i.season,
    "fit_snug": i.fit_snug, "fit_silhouette": i.fit_silhouette,
    "fabric": i.fabric, "style": i.style, "occasion": i.occasion or [],
    "warmth_level": i.warmth_level, "formality_level": i.formality_level,
    "image_url": i.image_url, "tags": i.tags or [],
} for i in rows]

app = FastAPI()


@app.get("/health")
async def health():
    return {"ok": 1}


@app.post("/cpu")
def cpu():
    ctx = RecommendContext(
        user_id="probe", occasion="日常", weather_temp=22.0,
        weather_temp_min=15.0, weather_temp_max=26.0,
        weather_rain="无降雨", weather_rain_prob=0, temp_pref={},
        constraints={}, shown_outfit_ids=[], rejected_cores=[],
        body_shape=None, long_term_prefs={}, user_profile={},
        profile_source="none")
    r = ENGINE.recommend(ctx, ITEMS)
    return {"n": len(r.get("outfits", []))}


def _serve() -> None:
    cfg = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="error")
    uvicorn.Server(cfg).run()


threading.Thread(target=_serve, daemon=True).start()
time.sleep(1.5)


async def probe_health(stop: asyncio.Event):
    delays = []
    async with httpx.AsyncClient(timeout=10) as c:
        while not stop.is_set():
            t0 = time.perf_counter()
            try:
                await c.get(f"http://127.0.0.1:{PORT}/health")
                delays.append((time.perf_counter() - t0) * 1000)
            except Exception:
                delays.append(9999.0)
            await asyncio.sleep(0.2)
    return delays


async def main():
    base = f"http://127.0.0.1:{PORT}"
    stop = asyncio.Event()
    async with httpx.AsyncClient(timeout=180) as c:
        print(f"warmup single call ...", flush=True)
        r = await c.post(base + "/cpu")
        print("  single:", r.status_code, r.json(), flush=True)

        prober = asyncio.create_task(probe_health(stop))
        t0 = time.perf_counter()
        res = await asyncio.gather(
            *[c.post(base + "/cpu") for _ in range(N)], return_exceptions=True)
        wall = (time.perf_counter() - t0) * 1000
        stop.set()
        delays = await prober

    ok = sum(1 for r in res if isinstance(r, httpx.Response) and r.status_code == 200)
    ds = sorted(d for d in delays if d < 9999)
    print(f"\nconcurrent requests: {N}, succeeded: {ok}")
    print(f"wall time: {wall:.0f} ms ({wall / 1000:.1f} s)")
    if ds:
        print(f"/health during load: n={len(ds)} "
              f"P50={ds[len(ds)//2]:.1f}ms "
              f"P95={ds[int(len(ds)*0.95)]:.1f}ms "
              f"max={ds[-1]:.1f}ms")
    print("verdict:", "Event Loop NOT blocked" if ds and ds[-1] < 1000
          else "Event Loop BLOCKED")


if __name__ == "__main__":
    asyncio.run(main())
