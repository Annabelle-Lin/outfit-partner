# -*- coding: utf-8 -*-
"""给 fashion_inspo 表批量生成中文趋势主题 + 解读（一次性写回缓存）。

前端首页「时尚资讯」板块读 zh_title/zh_summary；本脚本只补这两列，
不改动 RSS 原始标题/链接/图片，随时可重跑（默认跳过已生成的条目）。

用法：
    PYTHONPATH=. C:/Python311/python.exe scripts/fashion_zh.py
    PYTHONPATH=. C:/Python311/python.exe scripts/fashion_zh.py --force   # 覆盖重生成
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import SessionLocal, FashionInspo, init_db
from app.agent import llm

init_db()
force = "--force" in sys.argv
db = SessionLocal()
try:
    rows = db.query(FashionInspo).order_by(FashionInspo.fetched_at.desc()).all()
    todo = [r for r in rows if force or not r.zh_title]
    print(f"共 {len(rows)} 条，待生成 {len(todo)} 条")
    ok_n = fail_n = 0
    for i, r in enumerate(todo, 1):
        result = llm.inspo_zh(r.title or "", r.tags or [], r.source or "")
        if result:
            r.zh_title = result["title"]
            r.zh_summary = result["summary"]
            ok_n += 1
            print(f"  [{i}/{len(todo)}] {r.source}: {r.zh_title} | {r.zh_summary[:28]}")
        else:
            fail_n += 1
            print(f"  [{i}/{len(todo)}] {r.source}: 生成失败，保留原样")
    db.commit()
    print(f"完成：成功 {ok_n} / 失败 {fail_n}")
finally:
    db.close()
