# -*- coding: utf-8 -*-
"""首页「每日一条」时尚审美资讯。

只返回 fashion_daily_pick 里今天的精选（当天没采到就回退最近一次），
不接 user_id、不读衣橱、不做性别过滤、不按命中排序——这个板块的目的是
审美积累，看热闹就好，不替用户判断「我能不能穿」。

数据源：fashion_inspo 表（9 个 RSS 源每日采集，见 scripts/fashion_daily.py）。
中文主题 / 看点 / 三段详解由 LLM 生成后写回缓存，本接口只读，不调 LLM。
"""
from fastapi import APIRouter, Query, Request
from sqlalchemy.orm import Session

from app.api import ok
from app.db import FashionDailyPick, FashionInspo, SessionLocal

router = APIRouter()

SOURCE_LABELS = {
    "vogue": "VOGUE", "elle": "ELLE", "bazaar": "BAZAAR",
    "cosmo": "COSMO", "marieclaire": "MARIE CLAIRE",
    "fashionista": "FASHIONISTA", "refinery29": "REFINERY29",
    "guardian": "THE GUARDIAN", "highsnobiety": "HIGHNOBIETY",
}


def _serialize(r: FashionInspo, day: str) -> dict:
    detail = []
    for d in (r.zh_detail or []):
        if isinstance(d, dict) and d.get("label") and d.get("text"):
            detail.append({"label": str(d["label"]), "text": str(d["text"])})
    if not detail:
        # 老数据降级：用标签拼一段说明，保证卡片不空
        labels = "、".join([t for t in (r.tags or []) if t][:3]) or "穿搭灵感"
        detail = [{"label": "看点", "text": "这条资讯围绕" + labels + "展开，点开原文可看完整内容。"}]
    title = (r.zh_title or "").strip() or "今日穿搭灵感"
    summary = (r.zh_summary or "").strip() or "看看资讯图里的搭配思路，积累一点审美灵感。"
    return {
        "inspo_id": r.inspo_id,
        "title": title,
        "summary": summary,
        "detail": detail,
        "source": SOURCE_LABELS.get((r.source or "").lower(), (r.source or "TREND").upper()),
        "day": day,
        "batch": r.batch or "",
        "tags": (r.tags or [])[:4],
        "image": r.image_path or "",
        "link": r.link or "",
        "raw_title": r.title or "",  # 仅供追溯，前端不展示英文八卦标题
    }


@router.get("/inspo")
def inspo(request: Request, limit: int = Query(1, ge=1, le=50)):
    """返回当日一条精选。未登录也能看；入参 user_id / limit 仅为兼容保留。"""
    db: Session = SessionLocal()
    try:
        pick = db.query(FashionDailyPick).order_by(FashionDailyPick.day.desc()).first()
        day = pick.day if pick else ""
        item = None
        if pick:
            row = db.query(FashionInspo).filter(FashionInspo.inspo_id == pick.inspo_id).first()
            if row:
                item = _serialize(row, day)

        # 老库尚无精选记录时，用最新一条有中文缓存的资讯兜底
        if item is None:
            row = (db.query(FashionInspo)
                   .filter(FashionInspo.zh_title != "")
                   .order_by(FashionInspo.fetched_at.desc()).first())
            if row:
                day = row.batch or ""
                item = _serialize(row, day)

        if item is None:
            return ok({"item": None, "items": [], "total": 0, "day": day, "mode": "daily"})

        return ok({
            "item": item,
            "items": [item],  # 兼容旧调用方，永远只有一条
            "total": 1,
            "day": day,
            "mode": "daily",
        })
    finally:
        db.close()
