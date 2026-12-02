# -*- coding: utf-8 -*-
"""黄金对话语料库：锁死「用户说法 → 意图/槽位 → 动作 → 卡片数」。

2026-12-01 建立。背景：意图识别长期靠补词表打地鼠——「毛线帽」不在词表里
就被判成 lock/recommend。本脚本把整类失配固化成两层门槛：

  L1 纯函数层：说法变体 × 意图 × 槽位 × 指代校验（快，无网络无 DB）
  L2 端到端层：隔离库 TestClient 走完整 HTTP 栈，验证 action 与卡片数

内部强制关闭 LLM，测的是离线兜底路径——兜底都不能错，在线有槽位加持只会更准。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/golden_dialogue.py
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 强制离线：语料库必须是确定性的，不能依赖模型当天的发挥
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ.pop("ZHIPU_API_KEY", None)
DB_PATH = os.path.join(tempfile.mkdtemp(), "golden_dialogue.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
import app.agent.llm as _llm  # noqa: E402
from app.db import SessionLocal, init_db, User, ClothingItem, FashionInspo  # noqa: E402
from app.agent.engine import rule_repo, RecommendEngine  # noqa: E402
from app.security import issue_token  # noqa: E402
from app.config import DB_PATH as REAL_DB  # noqa: E402
from app.api.chat import (  # noqa: E402
    _classify_intent, _detect_refine, _detect_add, _detect_lock,
    _parse_free_text, _ref_supported, _detect_other_name_call,
    _trend_offline_text, _trend_query_tags,
)
from app.agent.llm import _parse_slots  # noqa: E402

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (f"   {str(detail)[:110]}" if detail else ""))


# ==================== L1 纯函数层 ====================
print("=" * 72)
print("L1  说法变体 × 意图 × 槽位（离线兜底路径）")
print("=" * 72)

# (说法, 期望意图)
INTENT_CASES = [
    # 同一诉求的多种说法：任何一个都不许退化成 recommend/lock
    ("毛线帽怪怪的", "refine"),
    ("把毛线帽换掉", "refine"),
    ("把毛线帽换成其他配饰", "refine"),
    ("第一套不错，但是西装配毛线帽总感觉有点怪怪的", "refine"),
    ("这帽子不太搭", "refine"),
    ("鞋太丑了", "refine"),
    ("第二套把鞋换成靴子", "refine"),
    ("把围巾换成丝巾", "refine"),
    ("换个帽子", "refine"),
    # 追加 / 锁定 / 换一批
    ("加个配饰", "augment"),
    ("加一顶毛线帽", "augment"),
    ("就第一套", "lock"),
    ("第二套不错", "lock"),
    ("这些都不喜欢", "reject"),
    ("换一批", "reject"),
    ("不满意，重新推荐", "reject"),
    # 对比 / 推荐 / 知识 / 资讯 / 天气 / 域外
    ("如果换成黑色会怎样", "compare"),
    ("今天穿什么", "recommend"),
    ("通勤 12度 搭一套", "recommend"),
    ("三色原则是什么", "knowledge"),
    ("今年流行什么颜色", "trend"),
    ("今天厦门天气怎么样", "weather"),
    ("今天吃什么", "off_topic"),
    ("奥特曼喜欢穿什么", "off_topic"),
    ("帮我写首诗", "off_topic"),
]
for text, want in INTENT_CASES:
    got = _classify_intent(text)
    ck(f"[{text}] → {want}", got == want, got)

# 点名单品的槽位：具体词必须带出子类和 name_hint
for text in ("毛线帽怪怪的", "把毛线帽换掉", "把毛线帽换成其他配饰"):
    info = _detect_refine(text) or {}
    ck(f"「{text}」槽位含帽子/毛线帽",
       info.get("sub_category") == "帽子" and info.get("name_hint") == "毛线帽", info)
ck("泛类词「帽子」不带 name_hint",
   (_detect_refine("这帽子不太搭") or {}).get("name_hint") is None)

# 指代字面支撑：模型把不存在的毛线帽硬套成围巾时必须拦
ck("毛线帽 ↔ 黑色毛线帽 有支撑", _ref_supported("毛线帽怪怪的", "黑色毛线帽"))
ck("毛线帽 ↛ 米色针织围巾 无支撑", not _ref_supported("毛线帽怪怪的", "米色针织围巾"))
ck("毛线帽 ↛ 黑色棒球帽 无支撑", not _ref_supported("把毛线帽换掉", "黑色棒球帽"))
ck("无品类指代按颜色解析", _ref_supported("那顶黑的", "黑色毛线帽"))

# 槽位白名单
ck("槽位白名单过滤", _parse_slots({"index": "2", "target_ref": " 黑色毛线帽 ",
                                "bad": "x", "days": 3}).get("index") == 2)

# 短指令不能被名字呼唤检测吞掉
for text in ("就第一套", "加个配饰", "换一批", "想去旅游", "第二套不错"):
    ck(f"短指令「{text}」不误判喊名字", not _detect_other_name_call(text))
for text in ("小米", "小冻", "李教授"):
    ck(f"真呼唤「{text}」仍识别", _detect_other_name_call(text))

# 趋势兜底：模型欠费/超时时必须用本地资讯卡回答，不能再甩「无法获取」
class _FakeInspo:
    def __init__(self, title, summary, tags):
        self.zh_title, self.zh_summary, self.tags = title, summary, tags


_fake_rows = [
    _FakeInspo("酒红上衣点睛搭配", "本季选酒红色上装，搭配基础色下装。", ["酒红", "上装"]),
    _FakeInspo("春季包袋轻盈上阵", "选轻量小包，搭配风衣。", ["包袋", "春季"]),
    _FakeInspo("酒红上衣点睛搭配", "重复条目应被去掉。", ["酒红"]),
]
_tout = _trend_offline_text(_fake_rows, "我想了解一下最近的潮流趋势",
                            _trend_query_tags("我想了解一下最近的潮流趋势"))
ck("趋势兜底不再说无法获取", "无法获取" not in _tout and "模型未启用" not in _tout, _tout[:80])
ck("趋势兜底按流行色/单品分组", "**流行色**" in _tout and "**热门单品**" in _tout)
ck("趋势兜底去重", _tout.count("酒红上衣点睛搭配") == 1)
ck("趋势兜底不编造库外内容", "春季包袋轻盈上阵" in _tout)
ck("趋势空库明确说明", "没有采集到" in _trend_offline_text([], "潮流趋势", []))
_miss = _trend_offline_text(_fake_rows, "最近的运动风穿搭", ["运动风"])
ck("标签落空时不瞎编匹配", "没有严格匹配" in _miss, _miss[:80])


# ==================== L2 端到端层 ====================
print()
print("=" * 72)
print("L2  端到端对话：动作与卡片数（隔离库，不污染真实数据）")
print("=" * 72)

init_db()
rule_repo.load()
app.state.engine = RecommendEngine(rule_repo)
client = TestClient(app)

src = sqlite3.connect(str(REAL_DB))
src.row_factory = sqlite3.Row
real_items = [dict(r) for r in src.execute(
    "SELECT * FROM clothing_items WHERE user_id='u_699853bb'")]
src.close()

db = SessionLocal()
db.add(User(user_id="golden_u", nickname="黄金测试", city="厦门"))
for r in real_items:
    db.add(ClothingItem(
        item_id=r["item_id"], user_id="golden_u", name=r.get("name"),
        category=r.get("category"), sub_category=r.get("sub_category"),
        color=r.get("color"), color_brightness=r.get("color_brightness"),
        season=r.get("season"), fit_snug=r.get("fit_snug"),
        fit_silhouette=r.get("fit_silhouette"), fabric=r.get("fabric"),
        style=r.get("style"), occasion=r.get("occasion"),
        warmth_level=r.get("warmth_level"), formality_level=r.get("formality_level"),
        image_url=r.get("image_url"), tags=r.get("tags"),
    ))
# 趋势资讯卡：让离线兜底在端到端路径上有真实数据可答
for n, (title, summary, tags) in enumerate((
    ("酒红上衣点睛搭配", "本季选酒红色上装，搭配基础色下装平衡视觉。", ["酒红", "上装"]),
    ("春季包袋轻盈上阵", "选轻量小包或软质托特，搭配风衣或针织衫。", ["包袋", "春季"]),
    ("极简廓形叠穿", "用宽松外套叠搭基础内搭，线条干净利落。", ["极简风", "通勤"]),
)):
    db.add(FashionInspo(inspo_id=f"fi_golden_{n}", source="vogue",
                        title=title, zh_title=title, zh_summary=summary,
                        tags=tags, batch="2026-12"))
db.commit()
db.close()

HDR = {"Authorization": "Bearer " + issue_token("golden_u")}
WEATHER = {"temp": 12, "temp_min": 8, "temp_max": 16, "rain": "无降雨",
           "rain_probability": 0, "source": "open-meteo", "city": "厦门"}


def new_session():
    r = client.post("/api/v1/chat/session", json={"user_id": "golden_u"}, headers=HDR)
    return r.json()["data"]["session_id"]


def say(sid, text, weather=None):
    payload = {"text": text}
    if weather:
        payload["weather"] = weather
    r = client.post(f"/api/v1/chat/{sid}/message",
                    json={"action": "auto", "payload": payload}, headers=HDR)
    return r.json().get("data") or {}


def expect(label, data, action, min_outfits, max_outfits):
    n = len(data.get("outfits") or [])
    ok = data.get("action") == action and min_outfits <= n <= max_outfits
    ck(f"{label} → {action}/{min_outfits}~{max_outfits}套", ok,
       f"got {data.get('action')}/{n}套: {str(data.get('content'))[:70]}")


# 主链：推荐 → 锁定 → 追加 → 点名微调 → 换一批
sid = new_session()
expect("G1 首句推荐", say(sid, "通勤 12度 搭一套", WEATHER), "recommend", 3, 3)
expect("G2 锁定首套", say(sid, "就第一套", WEATHER), "lock", 1, 1)
expect("G3 加配饰", say(sid, "加个配饰", WEATHER), "augment", 1, 1)
expect("G4 点名换帽子", say(sid, "把毛线帽换掉", WEATHER), "refine", 0, 1)
# 既有设计：reject 执行完仍以 recommend 动作返回新卡片，另用文案标明换掉旧核心
_g5 = say(sid, "这些都不喜欢", WEATHER)
expect("G5 换一批", _g5, "recommend", 3, 3)
ck("G5 文案标明换掉旧核心", "已换掉" in str(_g5.get("content") or ""))

# 趋势资讯：模型不可用也必须给内容，不能再显示「无法获取」。
# 只在这一次请求里让 LLM 调用失败；全局强制离线会走另一条门禁分支，
# 和线上「欠费/超时」的真实降级路径不同，会让其它用例假失败。
_orig_post_json = _llm._post_json


def _offline_post(*args, **kwargs):
    raise RuntimeError("golden_dialogue: 趋势用例强制离线")


_llm._post_json = _offline_post
try:
    _trend = say(new_session(), "我想了解一下最近的潮流趋势")
finally:
    _llm._post_json = _orig_post_json
_trend_text = str(_trend.get("content") or "")
expect("G12 潮流趋势问答", _trend, "trend", 0, 0)
ck("G12 不再说无法获取", "无法获取" not in _trend_text and "模型未启用" not in _trend_text,
   _trend_text[:80])
ck("G12 给出趋势分组", "**流行色**" in _trend_text, _trend_text[:80])
ck("G12 带出资讯图", bool((_trend.get("images") or {}).get("inspo")))

# 吐槽路径独立会话：不能退化成 3 套卡片
sid2 = new_session()
say(sid2, "通勤 12度 搭一套", WEATHER)
expect("G6 毛线帽怪怪的", say(sid2, "毛线帽怪怪的", WEATHER), "refine", 0, 1)
expect("G7 明确换帽", say(sid2, "把毛线帽换成其他配饰", WEATHER), "refine", 0, 1)

# 澄清路径：没给场合必须反问，且澄清回答能落位
sid3 = new_session()
expect("G8 缺场合反问", say(sid3, "帮我搭一套"), "clarify", 0, 0)
expect("G9 澄清回答出方案", say(sid3, "通勤"), "recommend", 3, 3)

# 域外与排除色
sid4 = new_session()
expect("G10 域外拒答", say(sid4, "今天吃什么"), "off_topic", 0, 0)
expect("G11 排除色重算", say(sid4, "通勤 12度 搭一套 不要黑色", WEATHER), "recommend", 0, 3)

print()
print("=" * 72)
print(f"结果：PASS={len(PASS)}  FAIL={len(FAIL)}")
print("=" * 72)
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
sys.exit(1 if FAIL else 0)
