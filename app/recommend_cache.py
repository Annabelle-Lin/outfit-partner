# -*- coding: utf-8 -*-
"""首页今日穿搭：跨进程共享结果缓存（P0.5）。

背景
- P0 的首页缓存是进程内 dict，多 worker / 多进程各算各的（实测子进程看不到父进程缓存）。
- 本模块把缓存落到 SQLite 文件，多进程共享同一份；不引入 Redis 等额外组件，保持
  「clone 即跑」。SQLite 是 Python 标准库，项目本来就依赖它做业务库。

设计要点
1. 缓存库路径从 DATABASE_URL 派生（<业务库>.recommend_cache.db）：隔离测试库自动
   拥有独立缓存，绝不串到生产缓存；同机多 worker 指向同一业务库则共享同一缓存文件。
2. key 由 chat._home_cache_key 构造（tuple），本模块负责 JSON 序列化成 Stable str。
3. singleflight：文件级占位行 + lease。第一个 miss 的进程 INSERT 占位成功后才计算，
   其余并发请求短暂轮询等待（默认 ≤ 8s），命中即返回；超时则降级为各自计算，
   宁可重复一次也不长时间阻塞。
4. TTL 与容量复用 chat.py 的 P0 常量语义；过期/淘汰在 put 时惰性清理。
5. 所有 DB 异常一律静默降级：缓存失效不该让推荐主链路报错。
"""
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from sqlalchemy.engine import make_url

from app import config

_LOG = logging.getLogger("wardrobe.recommend_cache")

# 可由环境变量覆盖：0 关闭缓存（故障开关，立即回退到每次全量计算）
ENABLED = os.environ.get("WARDROBE_RECOMMEND_CACHE", "1") != "0"
TTL = int(os.environ.get("WARDROBE_RECOMMEND_CACHE_TTL", str(8 * 60)))
MAX_ENTRIES = int(os.environ.get("WARDROBE_RECOMMEND_CACHE_MAX", "128"))
# singleflight：占位 lease 与等待上限（秒）。
# 2026-12-03 Core Bucketing 后冷启动 P50 2.75s / P95 2.83s，原先为 28s 时代
# 设的 lease 90s / wait 8s 过长：进程崩溃后占位要 90s 才自然过期。收紧到
# 15s（>P95 约 5× 余量）/ 5s（>P95 约 1.8×，超时则各自计算）。
LEASE = float(os.environ.get("WARDROBE_CACHE_LEASE", "15"))
WAIT = float(os.environ.get("WARDROBE_CACHE_WAIT", "5"))
POLL_INTERVAL = 0.12


def _cache_db_path() -> Path:
    """缓存库与业务库同目录同名派生，天然隔离不同 DATABASE_URL。"""
    try:
        raw = make_url(config.DATABASE_URL).database
    except Exception:
        raw = None
    if raw and raw != ":memory:":
        p = Path(raw)
        return p.with_name(p.stem + ".recommend_cache.db")
    return Path.home() / ".wardrobe" / "recommend_cache.db"


_CACHE_DB = _cache_db_path()
_INIT_LOCK = threading.Lock()
_INITED = False
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS home_recommend (
           cache_key TEXT PRIMARY KEY,
           created_at REAL NOT NULL,
           outfits TEXT NOT NULL,
           content TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS cache_inflight (
           cache_key TEXT PRIMARY KEY,
           owner TEXT NOT NULL,
           lease_until REAL NOT NULL
       )""",
)


def _conn() -> sqlite3.Connection | None:
    global _INITED
    if not ENABLED:
        return None
    try:
        c = sqlite3.connect(str(_CACHE_DB), timeout=5)
        with _INIT_LOCK:
            if not _INITED:
                for stmt in _SCHEMA:
                    c.execute(stmt)
                c.commit()
                _INITED = True
        return c
    except Exception as e:
        _LOG.warning("cache db open failed: %s", e)
        return None


def _key_str(key: tuple) -> str:
    """tuple key → 稳定字符串。含 dict/None/float，用 default=str 保底。"""
    return hashlib.md5(
        json.dumps(list(key), sort_keys=True, ensure_ascii=False, default=str)
        .encode("utf-8")
    ).hexdigest()


def get(key: tuple) -> tuple[list, str] | None:
    """命中返回 (outfits, content)，未命中/异常返回 None。"""
    c = _conn()
    if c is None:
        return None
    try:
        row = c.execute(
            "SELECT created_at,outfits,content FROM home_recommend WHERE cache_key=?",
            (_key_str(key),),
        ).fetchone()
        if not row:
            return None
        if time.time() - row[0] > TTL:
            c.execute("DELETE FROM home_recommend WHERE cache_key=?", (_key_str(key),))
            c.commit()
            return None
        return json.loads(row[1]), row[2]
    except Exception as e:
        _LOG.warning("cache get failed: %s", e)
        return None
    finally:
        c.close()


def put(key: tuple, outfits: list, content: str) -> None:
    """写入缓存并释放对应占位；异常静默。"""
    c = _conn()
    if c is None:
        return
    ks = _key_str(key)
    try:
        now = time.time()
        c.execute("INSERT OR REPLACE INTO home_recommend VALUES(?,?,?,?)",
                  (ks, now, json.dumps(outfits, ensure_ascii=False, default=str), content))
        # 顺手清理过期项与过期占位，避免文件无限增长
        c.execute("DELETE FROM home_recommend WHERE created_at < ?", (now - TTL,))
        c.execute("DELETE FROM cache_inflight WHERE lease_until < ?", (now,))
        c.execute("DELETE FROM home_recommend WHERE cache_key IN "
                  "(SELECT cache_key FROM home_recommend ORDER BY created_at ASC "
                  "LIMIT MAX(0, (SELECT COUNT(*) FROM home_recommend) - ?))", (MAX_ENTRIES,))
        c.execute("DELETE FROM cache_inflight WHERE cache_key=?", (ks,))
        c.commit()
    except Exception as e:
        _LOG.warning("cache put failed: %s", e)
    finally:
        c.close()


def try_own(key: tuple, owner: str) -> bool:
    """singleflight 抢占：成功返回 True（本进程负责计算），失败表示已有别的计算中。"""
    c = _conn()
    if c is None:
        return True
    ks = _key_str(key)
    try:
        now = time.time()
        c.execute("DELETE FROM cache_inflight WHERE lease_until < ?", (now,))
        cur = c.execute(
            "INSERT OR IGNORE INTO cache_inflight(cache_key,owner,lease_until) VALUES(?,?,?)",
            (ks, owner, now + LEASE),
        )
        c.commit()
        return cur.rowcount == 1
    except Exception as e:
        _LOG.warning("cache try_own failed: %s", e)
        return True
    finally:
        c.close()


def release(key: tuple, owner: str) -> None:
    """计算结束（含失败）释放占位，避免别人白等整个 lease。"""
    c = _conn()
    if c is None:
        return
    try:
        c.execute("DELETE FROM cache_inflight WHERE cache_key=? AND owner=?",
                  (_key_str(key), owner))
        c.commit()
    except Exception as e:
        _LOG.warning("cache release failed: %s", e)
    finally:
        c.close()


def wait_for(key: tuple, timeout: float | None = None) -> tuple[list, str] | None:
    """并发等待别的进程写完缓存；超时返回 None（调用方降级自己算）。"""
    deadline = time.monotonic() + (WAIT if timeout is None else timeout)
    while time.monotonic() < deadline:
        hit = get(key)
        if hit is not None:
            return hit
        time.sleep(POLL_INTERVAL)
    return None


def stats() -> dict:
    """运维可观测：当前条目数、占位数、缓存文件。"""
    c = _conn()
    if c is None:
        return {"enabled": False}
    try:
        n = c.execute("SELECT COUNT(*) FROM home_recommend").fetchone()[0]
        inflight = c.execute("SELECT COUNT(*) FROM cache_inflight WHERE lease_until >= ?",
                             (time.time(),)).fetchone()[0]
        return {"enabled": True, "entries": n, "inflight": inflight,
                "db": str(_CACHE_DB), "ttl": TTL}
    except Exception:
        return {"enabled": False}
    finally:
        c.close()
