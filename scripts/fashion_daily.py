# -*- coding: utf-8 -*-
"""每日一条 · 时尚审美资讯采集（多源 RSS）。

与旧的 fashion_ingest.py 不同：这里不是「抓一批塞满列表」，而是每天从 9 个
来源里挑出一条真正有搭配细节的资讯，下载大图，让 LLM 写中文图文详解，
写入 fashion_daily_pick。首页只读这一条，目的是审美积累，不看衣橱、不推商品。

运行：
    PYTHONPATH=. C:/Python311/python.exe scripts/fashion_daily.py
    PYTHONPATH=. C:/Python311/python.exe scripts/fashion_daily.py --dry-run
    PYTHONPATH=. C:/Python311/python.exe scripts/fashion_daily.py --force --date 2026-11-30

设计要点：
- 质量打分优先「具体单品/颜色/版型」，重罚促销、财报、明星八卦；
- 同一条只生成一次中文解读，失败则顺位试下一条，当天落空则保留昨日精选；
- 图片按 1100x1400 上限存本地，首页大图直接可用。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    import httpx
except ImportError:
    httpx = None

try:
    from PIL import Image
except ImportError:
    Image = None

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import utils  # noqa: E402,F401
from app.agent import llm  # noqa: E402
from app.db import FashionDailyPick, FashionInspo, SessionLocal, init_db  # noqa: E402
import fashion_ingest as ing  # noqa: E402  复用标签词表与通用解析

BASE_DIR = ROOT
INSPO_DIR = BASE_DIR / "data" / "uploads" / "inspo"

# 已实测可达的 9 个来源（2026-11-30）。全部为 RSS 2.0，只取标题/摘要/封面图/原文链接。
FEEDS = [
    ("vogue", "https://www.vogue.com/feed/rss"),
    ("elle", "https://www.elle.com/rss/fashion.xml"),
    ("bazaar", "https://www.harpersbazaar.com/rss/all.xml/"),
    ("cosmo", "https://www.cosmopolitan.com/rss/all.xml/"),
    ("marieclaire", "https://www.marieclaire.com/feeds.xml"),
    ("fashionista", "https://fashionista.com/feed"),
    ("refinery29", "https://www.refinery29.com/rss.xml"),
    ("guardian", "https://www.theguardian.com/fashion/rss"),
    ("highsnobiety", "https://www.highsnobiety.com/feeds/rss"),
]

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
CONTENT_NS = {"c": "http://purl.org/rss/1.0/modules/content/"}

# 促销 / 商业 / 八卦：这些文章即使带 fashion 字样也没有审美积累价值。
BAD_SIGNAL = re.compile(
    r"sale|deal|discount|% off|cyber monday|black friday|shop now|"
    r"settles|lawsuit|sues|ftc|earnings|outlook|quarter|stock|shares|"
    r"ceo|board chair|names new|steps down|resign|obituary|dies at|"
    r"arrest|divorc|pregnan|baby|engagement|lawsuit|bankrupt",
    re.I,
)
GOSSIP_SIGNAL = re.compile(
    r"red carpet|met gala|who wore|celebrity|star style|dressed up as|"
    r"influencer|royal wedding|bride wears|明星|红毯", re.I)
GOOD_SIGNAL = re.compile(
    r"how to|style|styling|wear|outfit|look|trend|pair|color|colour|"
    r"jacket|coat|knit|sweater|denim|jean|trouser|pant|dress|skirt|"
    r"shirt|blouse|boot|sneaker|loafer|bag|blazer|suit|silhouette|"
    r"fabric|layering|monochrome|palette|穿搭|搭配|配色", re.I)

# 打分用的具体内容词（命中越多，越可能讲得出具体搭配）。
COLOR_WORDS = re.compile(
    r"red|burgundy|pink|orange|yellow|green|olive|sage|blue|navy|denim|"
    r"purple|lilac|brown|caramel|chocolate|grey|gray|white|cream|ivory|"
    r"black|beige|tan|metallic|gold|silver|monochrome|酒红|奶油|焦糖|同色系", re.I)
GARMENT_WORDS = re.compile(
    r"knit|sweater|cardigan|coat|trench|blazer|jacket|shirt|blouse|tee|"
    r"dress|skirt|trouser|pants|jeans|boots|sneaker|loafer|heels|bag|"
    r"scarf|belt|针织|毛衣|外套|西装|衬衫|半裙|连衣裙|裤|鞋|包", re.I)
STYLE_WORDS = re.compile(
    r"minimal|quiet luxury|vintage|retro|romantic|boho|street|sport|"
    r"tailor|office|workwear|resort|dark|moody|实用|极简|复古|通勤|松弛", re.I)


def _large_url(url: str, source: str) -> str:
    """把 RSS 缩略图地址换成大图地址；各站规则不同，失败会自动回退原图。"""
    u = (url or "").split("?")[0]
    if "assets.vogue.com/photos/" in u and "/master/" in u:
        return re.sub(r"/master/[^/]+/", "/w_1200,c_limit/", u)
    if "hips.hearstapps.com/hmg-prod/images/" in u:
        return u + "?resize=1000:*"
    if "refinery29.com/images/" in u:
        return u + "?width=1000&height=1250&fit=bounds"
    if "fashionista.com/.image/" in u:
        return u
    if "static.guim.co.uk" in u or "i.guim.co.uk" in u:
        return u + "?width=1000&quality=85"
    return u


def _download_large(url: str, source: str) -> bytes | None:
    if httpx is None or Image is None:
        return None
    for candidate in dict.fromkeys([_large_url(url, source), url]):
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True, headers={"User-Agent": UA}) as c:
                r = c.get(candidate)
            if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
                continue
            im = Image.open(io.BytesIO(r.content))
            if im.width < 260 or im.height < 260:  # 太小的图撑不起首页大卡
                continue
            im.thumbnail((1100, 1400))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=82, optimize=True)
            return buf.getvalue()
        except Exception:
            continue
    return None


def _image_url(item) -> str:
    """兼容 media:content / media:thumbnail / enclosure / description / content:encoded。"""
    for el in item.findall("m:content", ing.NS) + item.findall("m:thumbnail", ing.NS):
        u = el.get("url", "")
        if u and (not el.get("medium") or el.get("medium") == "image"):
            return u
    enc = item.find("enclosure")
    if enc is not None and enc.get("url", "").lower().endswith(
            (".jpg", ".jpeg", ".png", ".webp")):
        return enc.get("url")
    for path in ("description", "c:encoded"):
        raw = ing._first_text(item, path) if path == "description" else ""
        if path == "c:encoded":
            el = item.find("c:encoded", CONTENT_NS)
            raw = (el.text or "") if el is not None else ""
        m = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)', raw or "", re.I)
        if m:
            return m.group(1).replace("&amp;", "&")
    return ""


def _pub_date(item) -> datetime:
    raw = ing._first_text(item, "pubDate") or ing._first_text(item, "published")
    try:
        d = parsedate_to_datetime(raw)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _score(title: str, desc: str, tags: list[str], published: datetime) -> tuple[float, dict]:
    """给候选打分：具体内容优先，促销/财报/八卦重罚，越新越好。"""
    text = title + " " + desc
    why: dict[str, int] = {}
    c = min(len(COLOR_WORDS.findall(text)), 4)
    g = min(len(GARMENT_WORDS.findall(text)), 4)
    s = min(len(STYLE_WORDS.findall(text)), 2)
    if c:
        why["颜色"] = c
    if g:
        why["单品"] = g
    if s:
        why["风格"] = s
    score = c * 1.5 + g * 2.0 + s * 1.5 + min(len(tags), 6) * 0.5
    if GOOD_SIGNAL.search(title):
        score += 4
        why["搭配导向"] = 1
    if BAD_SIGNAL.search(title):
        score -= 14
        why["促销/商业"] = 1
    if GOSSIP_SIGNAL.search(title):
        score -= 7
        why["八卦"] = 1
    age = (datetime.now(timezone.utc) - published).days
    if age <= 2:
        score += 3
    elif age <= 7:
        score += 1.5
    elif age > 30:
        score -= 3
    return score, why


def _fallback_detail(title: str, desc: str, tags: list[str], source: str) -> dict:
    """LLM 不可用时的降级：基于原文片段与标签写，不输出空白卡。"""
    labels = "、".join(tags[:4]) or "搭配元素"
    lead = re.sub(r"\s+", " ", (desc or "").strip())[:70]
    return {
        "title": (labels + "的搭配看点")[:30],
        "summary": ("来自 " + source + " 的这条资讯围绕" + labels + "展开。"
                    + (("原文提到：" + lead + "。") if lead else ""))[:120],
        "detail": [
            {"label": "看点", "text": ("这条资讯聚焦" + labels
                                     + "，从原文描述的搭配里能读到具体的单品与配色组合。")[:160]},
            {"label": "美学逻辑", "text": ("好看的原因通常在于" + labels
                                       + "之间的色彩呼应、版型松紧对比与材质层次，"
                                         "让整体既统一又有重点。")[:160]},
            {"label": "借鉴方式", "text": ("先挑其中一到两种元素用在基础款上，"
                                        "小面积试色再逐步放大比例，比整套照搬更容易穿好。")[:160]},
        ],
    }


def _fetch_candidates(limit: int) -> list[dict]:
    """并发上没有强需求，逐源抓取即可；单源失败不影响其他源。"""
    out: list[dict] = []
    if httpx is None:
        raise RuntimeError("缺少 httpx，请先安装依赖")
    for source, url in FEEDS:
        try:
            with httpx.Client(timeout=18.0, follow_redirects=True, headers={"User-Agent": UA}) as c:
                resp = c.get(url)
            resp.raise_for_status()
            import xml.etree.ElementTree as ET
            root = ET.fromstring(resp.content)
        except Exception as e:
            print(f"[{source}] 抓取失败：{str(e)[:80]}")
            continue
        items = root.findall(".//item")[:limit]
        got = 0
        for item in items:
            title = ing._strip_html(ing._first_text(item, "title"))
            desc = ing._strip_html(ing._first_text(item, "description"))
            link = ing._first_text(item, "link")
            image_url = _image_url(item)
            if not title or not link or not image_url:
                continue
            if not ing.FASHION_SIGNAL.search(title + " " + desc):
                continue
            if ing.NOT_FASHION.search(title):
                continue
            tags = ing._tags_from_text(title + " " + desc)
            published = _pub_date(item)
            score, why = _score(title, desc, tags, published)
            if score < 4:
                continue  # 没有可讲的具体内容，宁可不选
            out.append({
                "source": source, "title": title, "link": link,
                "description": desc, "image_url": image_url,
                "tags": tags, "published": published, "score": score, "why": why,
            })
            got += 1
        print(f"[{source}] 入选候选 {got}/{len(items)}")
    return out


def run(day: str, dry_run: bool = False, force: bool = False, limit: int = 30) -> dict:
    init_db()
    db = SessionLocal()
    stat: dict = {"day": day, "candidates": 0, "picked": None, "source": "", "status": ""}
    try:
        if not force and db.query(FashionDailyPick).filter(FashionDailyPick.day == day).first():
            stat["status"] = "already-picked"
            return stat

        recent = db.query(FashionDailyPick).order_by(FashionDailyPick.day.desc()).limit(14).all()
        used_ids = {p.inspo_id for p in recent}

        candidates = _fetch_candidates(limit)
        stat["candidates"] = len(candidates)
        candidates.sort(key=lambda x: (x["score"], x["published"]), reverse=True)

        INSPO_DIR.mkdir(parents=True, exist_ok=True)
        for idx, cand in enumerate(candidates[:12], 1):
            fp = hashlib.md5(cand["image_url"].split("?")[0].encode("utf-8")).hexdigest()[:12]
            if fp in used_ids:
                continue
            exists = db.query(FashionInspo).filter(FashionInspo.inspo_id == fp).first()
            if exists and exists.zh_detail:
                # 已有详解，直接复用，不再调 LLM
                detail = {"title": exists.zh_title, "summary": exists.zh_summary,
                          "detail": exists.zh_detail}
                image_bytes = None
                rel = exists.image_path
            else:
                image_bytes = _download_large(cand["image_url"], cand["source"])
                if not image_bytes and not exists:
                    print(f"  [{idx}] 图片下载失败，跳过：{cand['title'][:44]}")
                    continue
                detail = llm.inspo_detail(
                    cand["title"], cand["description"], cand["source"], cand["tags"])
                if not detail:
                    detail = _fallback_detail(cand["title"], cand["description"],
                                              cand["tags"], cand["source"])
                rel = exists.image_path if exists else f"/uploads/inspo/daily-{day}-{fp}.jpg"

            print(f"  [{idx}] 选中 {cand['source']} score={cand['score']:.1f} "
                  f"why={cand['why']} | {detail['title']}")

            if dry_run:
                stat.update({"picked": detail["title"], "source": cand["source"],
                             "status": "dry-run", "detail": detail})
                return stat

            if image_bytes:
                (INSPO_DIR / rel.rsplit("/", 1)[-1]).write_bytes(image_bytes)
            if exists:
                row = exists
                row.zh_title = detail["title"]
                row.zh_summary = detail["summary"]
                row.zh_detail = detail["detail"]
                row.fetched_at = datetime.utcnow()
            else:
                row = FashionInspo(
                    inspo_id=fp, source=cand["source"], title=cand["title"],
                    link=cand["link"], image_path=rel,
                    image_url=cand["image_url"].split("?")[0],
                    summary=cand["description"], tags=cand["tags"],
                    batch=day[:7], zh_title=detail["title"],
                    zh_summary=detail["summary"], zh_detail=detail["detail"],
                )
                db.add(row)
            db.commit()
            db.merge(FashionDailyPick(day=day, inspo_id=fp))
            db.commit()
            stat.update({"picked": detail["title"], "source": cand["source"],
                         "inspo_id": fp, "status": "ok", "detail": detail})
            return stat

        stat["status"] = "no-suitable-candidate"
        print("今天没有合适的候选，保留上一日精选。")
        return stat
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--date", default="", help="覆盖日期 YYYY-MM-DD，用于测试")
    ap.add_argument("--limit", type=int, default=30)
    args = ap.parse_args()
    day = args.date or datetime.now().strftime("%Y-%m-%d")
    stat = run(day, dry_run=args.dry_run, force=args.force, limit=max(5, args.limit))
    print("\n汇总：", {k: v for k, v in stat.items() if k != "detail"})


if __name__ == "__main__":
    main()
