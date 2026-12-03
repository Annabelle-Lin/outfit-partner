# -*- coding: utf-8 -*-
"""购前评估端到端复验（service 层：真实 SQLite + 真实推理引擎 + 真实 purchase.evaluate）。

跳过 HTTP 鉴权中间件（与本次修复无关，且不便在离线脚本里注入登录态），
其余链路与线上完全一致：建表 → 灌受控衣橱 → 构造 RecommendContext →
枚举/硬过滤/打分 → 判重 → 购买建议 → 落库。

运行：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_purchase_e2e.py

覆盖场景（2026-11-22/23 事故 + 最后一处未复验红灯）：
  A 真同款（用户最初诉求）：与衣橱一模一样的大衣必须「高度重复/不建议购买」
  B 同名同色近似款、白 T 恤同款不得判「可新增」
  C 完全不同单品不得被误判为重复
  D 极端值温和归一、无效城市降级提示、历史同签名去重
  E【最后补的修复】28℃ 全冬装衣橱评估短裤：0 套时 wardrobe_gap 必须非空
  F 空衣橱首评文案兜底
"""
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(os.path.expanduser("~"), ".wardrobe", "e2e_final_verify.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
os.environ["DATABASE_URL"] = "sqlite:///" + DB_PATH.replace("\\", "/")
sys.path.insert(0, ROOT)

from app import config, schemas  # noqa: E402
from app import wardrobe_goals  # noqa: E402
assert config.DATABASE_URL.endswith("e2e_final_verify.db"), config.DATABASE_URL

from app.agent.engine import RecommendEngine, rule_repo  # noqa: E402
from app.api import purchase  # noqa: E402
from app.db import ClothingItem, SessionLocal, User, init_db  # noqa: E402

rule_repo.load()
init_db()
ENGINE = RecommendEngine(rule_repo)
FAKE_REQ = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=ENGINE)))
PASS = FAIL = 0


def chk(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}  {detail}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def add_user(uid):
    db = SessionLocal()
    db.add(User(user_id=uid, nickname="复验账号"))
    db.commit()
    db.close()


def add_clothes(uid, rows):
    db = SessionLocal()
    for i, r in enumerate(rows, 1):
        db.add(ClothingItem(
            item_id=f"{uid}_i{i:02d}", user_id=uid,
            name=r["name"], category=r["category"], sub_category=r["sub"],
            color=r.get("color", ""), color_brightness=r.get("br", ""),
            season=r.get("season", "四季"), fabric=r.get("fabric", ""),
            style=r.get("style", ""), occasion=r.get("occasion", ["日常"]),
            warmth_level=r.get("warmth", 3), formality_level=r.get("formality", 3),
        ))
    db.commit()
    db.close()


def evaluate(uid, item, full=False, **kw):
    req = schemas.PurchaseEvaluateRequest(
        user_id=uid, target_item=schemas.TargetItem(**item), **kw
    )
    db = SessionLocal()
    try:
        data = purchase.evaluate(req, FAKE_REQ, db)["data"]
        return data if full else data["result"]
    finally:
        db.close()


# ---------------------------------------------------------------- 衣橱 A
# 含「黑色长款大衣」与「白色基础T恤」，用于真同款 / 白T / 差异款对照
add_user("u_dup")
add_clothes("u_dup", [
    {"name": "黑色长款大衣", "category": "外套", "sub": "大衣", "color": "黑",
     "br": "暗色", "season": "冬", "fabric": "混纺", "warmth": 4},
    {"name": "米白高领毛衣", "category": "上衣", "sub": "毛衣", "color": "米",
     "br": "亮色", "season": "冬", "fabric": "针织", "warmth": 5},
    {"name": "深蓝直筒牛仔裤", "category": "下装", "sub": "牛仔裤", "color": "蓝",
     "br": "暗色", "season": "四季", "fabric": "牛仔", "warmth": 3},
    {"name": "棕色短靴", "category": "鞋", "sub": "靴子", "color": "棕",
     "br": "暗色", "season": "冬", "fabric": "皮革", "warmth": 4},
    {"name": "白色基础T恤", "category": "上衣", "sub": "T恤", "color": "白",
     "br": "亮色", "season": "夏", "fabric": "棉", "warmth": 2},
])

print("== A 真同款事故 case（用户最初诉求）==")
r = evaluate("u_dup", {
    "name": "黑色羊毛大衣", "category": "外套", "sub_category": "大衣",
    "color": "黑", "season": "冬季", "fabric": "羊毛", "warmth_level": 5,
}, season="冬", temperature=5)
chk("A1 真同款→高度重复", r["duplicate_score"] >= 0.7 and r["duplicate_level"] == "高度重复",
    f"score={r['duplicate_score']} level={r['duplicate_level']}")
chk("A1 nearest 命中真同款", (r["nearest_item"] or {}).get("name") == "黑色长款大衣",
    f"nearest={(r['nearest_item'] or {}).get('name')}")
chk("A1 结论=不建议购买", r["suggestion_level"] == "不建议购买",
    f"level={r['suggestion_level']} | {r['suggestion'][:40]}")

r2 = evaluate("u_dup", {
    "name": "黑色长款大衣", "category": "外套", "sub_category": "大衣",
    "color": "黑", "season": "冬", "fabric": "混纺", "warmth_level": 4,
}, season="冬", temperature=5)
chk("A2 完全同名同色→高度重复/不建议",
    r2["duplicate_score"] >= 0.7 and r2["suggestion_level"] == "不建议购买",
    f"score={r2['duplicate_score']} level={r2['suggestion_level']}")

r3 = evaluate("u_dup", {
    "name": "白色基础T恤", "category": "上衣", "sub_category": "T恤",
    "color": "白", "season": "夏", "fabric": "棉", "warmth_level": 2,
}, season="夏", temperature=28)
chk("A3 白T恤同款→高度重复/不建议",
    r3["duplicate_score"] >= 0.7 and r3["suggestion_level"] == "不建议购买",
    f"score={r3['duplicate_score']} level={r3['suggestion_level']}")

r4 = evaluate("u_dup", {
    "name": "卡其色风衣", "category": "外套", "sub_category": "风衣",
    "color": "卡其", "season": "春秋", "fabric": "棉", "warmth_level": 3,
}, season="春秋", temperature=18)
chk("A4 差异款不误判重复", r4["duplicate_score"] < 0.5 and r4["duplicate_level"] == "可新增",
    f"score={r4['duplicate_score']} level={r4['duplicate_level']}")

print("== D 稳健性：极端值 / 无效城市 / 历史去重 ==")
try:
    d5 = evaluate("u_dup", {
        "name": "极端值归一测试衫", "category": "上衣", "sub_category": "针织衫",
        "color": "白", "warmth_level": 99, "formality_level": -5,
    }, season="夏", temperature=50, full=True)
    r5, t5 = d5["result"], d5["target_item"]
    chk("D1 极端值温和归一且不 422：50℃回落 / 暖度·正式度收敛到 1-5",
        r5["temperature"] != 50 and not r5["temperature_source"].startswith("user")
        and 1 <= t5["warmth_level"] <= 5 and 1 <= t5["formality_level"] <= 5,
        f"temp={r5['temperature']} src={r5['temperature_source']} "
        f"warmth={t5['warmth_level']} formality={t5['formality_level']}")
except Exception as e:
    chk("D1 极端值温和归一且不 422", False, repr(e))

r6 = evaluate("u_dup", {
    "name": "无效城市测试衫", "category": "上衣", "sub_category": "衬衫",
    "color": "蓝", "season": "四季", "fabric": "棉", "warmth_level": 3,
}, season="春秋", city="火星城")
chk("D2 无效城市明确标注降级",
    bool(r6["temperature_note"]) and not r6["temperature_source"].startswith("weather:"),
    f"src={r6['temperature_source']} note={r6['temperature_note'][:30]}")

for _ in range(3):
    r7 = evaluate("u_dup", {
        "name": "去重测试专用针织衫", "category": "上衣", "sub_category": "针织衫",
        "color": "灰", "season": "春秋", "fabric": "针织", "warmth_level": 3,
    }, season="春秋", temperature=18)
chk("D3 同签名连评 3 次→eval_count=3", r7.get("eval_count") == 3,
    f"eval_count={r7.get('eval_count')}")

# ---------------------------------------------------------------- 衣橱 B
# 纯冬装、无任何夏季可穿单品：短裤在 28℃ 下应 0 套且给出季节品类缺口
add_user("u_gap")
add_clothes("u_gap", [
    {"name": "米白高领毛衣", "category": "上衣", "sub": "毛衣", "color": "米",
     "season": "冬", "fabric": "针织", "warmth": 5},
    {"name": "黑色加绒牛仔裤", "category": "下装", "sub": "牛仔裤", "color": "黑",
     "season": "冬", "fabric": "牛仔", "warmth": 4},
    {"name": "黑色长款大衣", "category": "外套", "sub": "大衣", "color": "黑",
     "season": "冬", "fabric": "混纺", "warmth": 4},
    {"name": "棕色短靴", "category": "鞋", "sub": "靴子", "color": "棕",
     "season": "冬", "fabric": "皮革", "warmth": 4},
])

print("== E【最后一处未复验红灯】28℃ 全冬装衣橱评估短裤 ==")
rg = evaluate("u_gap", {
    "name": "白色休闲短裤", "category": "下装", "sub_category": "短裤",
    "color": "白", "season": "夏", "fabric": "棉", "warmth_level": 1,
}, season="夏", temperature=28)
chk("E1 全冬装衣橱→0 套", rg["matchable_count"] == 0,
    f"matchable_count={rg['matchable_count']}")
chk("E2 wardrobe_gap 非空且指向应季缺口",
    len(rg["wardrobe_gap"]) > 0 and any("应季" in g or "夏季" in g for g in rg["wardrobe_gap"]),
    f"gap={rg['wardrobe_gap']}")
chk("E3 0 套但有缺口→降级为谨慎购买", rg["suggestion_level"] == "谨慎购买",
    f"level={rg['suggestion_level']} | {rg['suggestion'][:50]}")

# ---------------------------------------------------------------- 衣橱 C
add_user("u_empty")
print("== F 空衣橱首评兜底 ==")
re = evaluate("u_empty", {
    "name": "浅蓝条纹衬衫", "category": "上衣", "sub_category": "衬衫",
    "color": "蓝", "season": "四季", "fabric": "棉", "warmth_level": 3,
}, season="春秋", temperature=18)
chk("F1 空衣橱→专门文案 + 谨慎购买",
    "还没有衣物" in re["suggestion"] and re["suggestion_level"] == "谨慎购买",
    f"level={re['suggestion_level']} | {re['suggestion'][:40]}")

print("== G 购前增量字段 outfit_increment（2026-11-24 新增）==")
inc_r = r.get("outfit_increment") or {}
inc_r4 = r4.get("outfit_increment") or {}
chk("G1 字段存在且结构完整",
    all(k in inc_r for k in ("new_outfit_cores", "partner_categories",
                             "partner_category_count", "replacement_risk", "profile_source")),
    f"keys={sorted(inc_r)}")
chk("G2 新品类数与列表长度一致",
    inc_r4.get("partner_category_count") == len(inc_r4.get("partner_categories", [])),
    f"count={inc_r4.get('partner_category_count')} list={inc_r4.get('partner_categories')}")
chk("G3 真同款→替代风险高",
    inc_r.get("replacement_risk") == "高" and r["duplicate_score"] >= 0.7,
    f"risk={inc_r.get('replacement_risk')} dup={r['duplicate_score']}")
chk("G4 差异款→替代风险低",
    inc_r4.get("replacement_risk") == "低" and r4["duplicate_score"] < 0.5,
    f"risk={inc_r4.get('replacement_risk')} dup={r4['duplicate_score']}")
chk("G5 画像来源字段合法",
    inc_r.get("profile_source") in ("none", "cold_start", "feedback"),
    f"source={inc_r.get('profile_source')}")

# ---------------------------------------------------------------- 衣橱 D
# 2026-12-02 阶段 1：7 件「四季」基础款，20℃ 评估，避免季节/暖度硬过滤干扰
add_user("u_stage1")
add_clothes("u_stage1", [
    {"name": "白色基础T恤", "category": "上衣", "sub": "T恤", "color": "白",
     "br": "亮色", "season": "四季", "fabric": "棉", "occasion": ["日常"], "warmth": 1, "formality": 3},
    {"name": "蓝色条纹衬衫", "category": "上衣", "sub": "衬衫", "color": "蓝",
     "br": "暗色", "season": "四季", "fabric": "棉", "occasion": ["日常", "通勤"], "warmth": 2, "formality": 3},
    {"name": "黑色直筒长裤", "category": "下装", "sub": "长裤", "color": "黑",
     "br": "暗色", "season": "四季", "fabric": "棉", "occasion": ["日常", "通勤"], "warmth": 3, "formality": 3},
    {"name": "米色休闲长裤", "category": "下装", "sub": "长裤", "color": "米",
     "br": "亮色", "season": "四季", "fabric": "棉", "occasion": ["日常"], "warmth": 3, "formality": 3},
    {"name": "白色运动鞋", "category": "鞋", "sub": "运动鞋", "color": "白",
     "br": "亮色", "season": "四季", "fabric": "化纤", "occasion": ["日常"], "warmth": 2, "formality": 2},
    {"name": "黑色乐福鞋", "category": "鞋", "sub": "乐福鞋", "color": "黑",
     "br": "暗色", "season": "四季", "fabric": "皮革", "occasion": ["日常", "通勤"], "warmth": 2, "formality": 4},
    {"name": "卡其风衣", "category": "外套", "sub": "风衣", "color": "卡其",
     "br": "亮色", "season": "四季", "fabric": "棉", "occasion": ["日常", "通勤"], "warmth": 3, "formality": 3},
])

print("== H【用例1】功能组（外套/鞋/配饰）：结构增量 null，且不得因核心数为 0 被判不建议 ==")
func_cases = [
    ("配饰·包包", {"name": "棕色通勤托特包", "category": "配饰", "sub_category": "包包",
                "color": "棕", "season": "四季", "occasion": ["通勤"],
                "warmth_level": 3, "formality_level": 3}),
    ("鞋·靴子", {"name": "黑色切尔西靴", "category": "鞋", "sub_category": "靴子",
              "color": "黑", "season": "四季", "occasion": ["日常"],
              "warmth_level": 3, "formality_level": 4}),
    ("外套·大衣", {"name": "驼色羊毛大衣", "category": "外套", "sub_category": "大衣",
                "color": "驼", "season": "四季", "occasion": ["通勤"],
                "warmth_level": 4, "formality_level": 3}),
]
for label, item in func_cases:
    fr = evaluate("u_stage1", item, season="四季", temperature=20)
    chk("H " + label + " → core=null 且 not_applicable",
        fr.get("new_outfit_core_count") is None
        and fr.get("new_outfit_core_not_applicable") is True,
        f"core={fr.get('new_outfit_core_count')} na={fr.get('new_outfit_core_not_applicable')}")
    chk("H " + label + " → 结论不是「不建议购买」",
        fr.get("suggestion_level") != "不建议购买",
        f"level={fr.get('suggestion_level')} "
        f"rules={[x['rule_id'] for x in (fr.get('purchase_value') or {}).get('reasons', [])]}")

print("== I【用例2】结构组 + 第 21 件衬衫饱和结构：不得因核心数大被判建议购买 ==")
ir = evaluate("u_stage1", {
    "name": "墨绿针织开衫", "category": "上衣", "sub_category": "针织衫",
    "color": "绿", "season": "四季", "occasion": ["日常"],
    "warmth_level": 3, "formality_level": 3,
}, season="四季", temperature=20)
chk("I1 结构组 → core 为整数、not_applicable=False",
    isinstance(ir.get("new_outfit_core_count"), int)
    and ir.get("new_outfit_core_not_applicable") is False,
    f"core={ir.get('new_outfit_core_count')} na={ir.get('new_outfit_core_not_applicable')}")
chk("I2 结构增量带「不代表新增价值」说明",
    "不代表新增价值" in (ir.get("new_outfit_core_note") or ""),
    f"note={ir.get('new_outfit_core_note')}")

add_user("u_sat")
sat_rows = []
for i in range(1, 21):
    sat_rows.append({"name": f"基础衬衫{i}", "category": "上衣", "sub": "衬衫",
                     "color": "蓝", "br": "暗色", "season": "四季", "fabric": "棉",
                     "occasion": ["日常"], "warmth": 2, "formality": 3})
for sub in ["T恤", "针织衫", "卫衣", "毛衣", "背心", "吊带", "马甲", "打底衫", "Polo衫"]:
    sat_rows.append({"name": "杂款" + sub, "category": "上衣", "sub": sub,
                     "color": "灰", "br": "暗色", "season": "四季", "fabric": "棉",
                     "occasion": ["日常"], "warmth": 2, "formality": 3})
for nm, cat, sb, color, br in [
    ("黑色长裤A", "下装", "长裤", "黑", "暗色"),
    ("黑色长裤B", "下装", "长裤", "黑", "暗色"),
    ("白运动鞋A", "鞋", "运动鞋", "白", "亮色"),
    ("白运动鞋B", "鞋", "运动鞋", "白", "亮色"),
]:
    sat_rows.append({"name": nm, "category": cat, "sub": sb, "color": color,
                     "br": br, "season": "四季", "fabric": "棉",
                     "occasion": ["日常"], "warmth": 3, "formality": 3})
add_clothes("u_sat", sat_rows)
sr = evaluate("u_sat", {
    "name": "设计感衬衫21", "category": "上衣", "sub_category": "衬衫",
    "color": "紫", "season": "四季", "fabric": "", "occasion": ["日常"],
    "warmth_level": 2, "formality_level": 3,
}, season="四季", temperature=20)
ssat = sr.get("category_saturation") or {}
chk("I3 第21件衬衫 → 品类饱和 pressure=high、sample_ok=True",
    ssat.get("pressure") == "high" and ssat.get("sample_ok") is True
    and (ssat.get("pressure_ratio") or 0) >= 2.0,
    f"pressure={ssat.get('pressure')} ratio={ssat.get('pressure_ratio')} "
    f"l2_total={ssat.get('level2_total')}")
chk("I4 饱和 + 结构增量大 → 仍不得判「建议购买」",
    isinstance(sr.get("new_outfit_core_count"), int)
    and sr.get("new_outfit_core_count", 0) > 0
    and sr.get("suggestion_level") != "建议购买",
    f"core={sr.get('new_outfit_core_count')} level={sr.get('suggestion_level')}")

print("== J【用例3】「其他 / 不确定」贯通：不阻塞、不进二级分母、level2_* 全 null ==")
jd = evaluate("u_stage1", {
    "name": "深灰未知款上装", "category": "上衣", "sub_category": "不确定",
    "color": "灰", "season": "四季", "occasion": ["日常"],
}, season="四季", temperature=20, full=True)
jr, jt = jd["result"], jd["target_item"]
chk("J1 哨兵原样保留且 _attr_source 标 unknown",
    jt.get("sub_category") == "不确定"
    and (jt.get("_attr_source") or {}).get("sub_category") == "unknown",
    f"sub={jt.get('sub_category')} src={(jt.get('_attr_source') or {}).get('sub_category')}")
chk("J2 二级维度不进判重分母", "sub_category" not in (jr.get("comparable_dims") or []),
    f"dims={jr.get('comparable_dims')}")
js = jr.get("category_saturation") or {}
chk("J3 level2_* 全 null、peer 不计算、sub_unknown=True",
    js.get("level2") is None and js.get("level2_total") is None
    and js.get("level2_share") is None and js.get("functional_peer_count") is None
    and js.get("sub_unknown") is True,
    f"l2={js.get('level2')} peer={js.get('functional_peer_count')} unknown={js.get('sub_unknown')}")
chk("J4 哨兵评估正常产出四类字段（不 422、不降级报错）",
    all(k in jr for k in ("new_outfit_core_count", "functional_coverage_delta",
                          "category_saturation", "purchase_value")),
    f"level={jr.get('suggestion_level')}")

print("== K【用例4】user_reasons 非空 → level 完全一致（锁 R7）==")
k_item = {
    "name": "墨绿针织开衫", "category": "上衣", "sub_category": "针织衫",
    "color": "绿", "season": "四季", "occasion": ["日常"],
    "warmth_level": 3, "formality_level": 3,
}
k0 = evaluate("u_stage1", k_item, season="四季", temperature=20)
k1 = evaluate("u_stage1", k_item, season="四季", temperature=20,
              user_reasons=["特别喜欢", "替换旧款"])
pv0, pv1 = k0.get("purchase_value") or {}, k1.get("purchase_value") or {}
chk("K1 有无理由 → level 完全一致",
    k0.get("suggestion_level") == k1.get("suggestion_level")
    and pv0.get("level") == pv1.get("level"),
    f"empty={k0.get('suggestion_level')} with_reasons={k1.get('suggestion_level')}")
chk("K2 R7 仅追加展示、user_reasons 原样回显",
    "R7" not in [x["rule_id"] for x in pv0.get("reasons", [])]
    and "R7" in [x["rule_id"] for x in pv1.get("reasons", [])]
    and pv1.get("user_reasons") == ["特别喜欢", "替换旧款"],
    f"rules1={[x['rule_id'] for x in pv1.get('reasons', [])]} ur={pv1.get('user_reasons')}")
chk("K3 结论文案含用户理由且声明不影响结论",
    "特别喜欢" in (k1.get("suggestion") or "")
    and "不影响系统结论" in (k1.get("suggestion") or ""),
    f"text={k1.get('suggestion')[:80]}")

print("== L【用例5】四档结论 / 规则有序 / 组合数降级为诊断 ==")
base = dict(
    duplicate={"score": 0.2, "level": "可新增"},
    self_check={"passed": True, "violations": []},
    saturation={"pressure": "unknown", "pressure_ratio": None,
                "level1_total": 6, "level2_total": 1, "level2_share": 0.17,
                "sample_ok": True, "level1": "上装", "level2": "衬衫"},
    delta={"has_clear_function_gap": False, "functional_low": True,
           "baseline_group": "level2", "connectable_core_count": 3,
           "season_added": [], "occasion_added": [], "formality_added": [],
           "color_added": [], "warmth_added": []},
    structure_count=2, structure_na=False,
    matchable_count=10, closet_only_count=8, closet_size=30,
    wardrobe_gap=[], target={"category": "上装"}, user_reasons=[],
)
rule_cases = [
    ("R1", dict(base, self_check={"passed": False, "violations": [{"message": "x"}]}), "不建议购买"),
    ("R2", dict(base, duplicate={"score": 0.8, "level": "高度重复"}), "不建议购买"),
    ("R3", dict(base, duplicate={"score": 0.6, "level": "部分重复"}), "谨慎购买"),
    ("R4", dict(base, saturation=dict(base["saturation"], pressure="high"),
                delta=dict(base["delta"], has_clear_function_gap=True,
                           functional_low=False, season_added=["冬"])), "建议购买"),
    ("R5", dict(base, saturation=dict(base["saturation"], pressure="high"),
                structure_na=True, structure_count=None), "不建议购买"),
    ("R6", dict(base, saturation=dict(base["saturation"], pressure="high")), "可购买但非刚需"),
    ("R9", dict(base), "建议购买"),
]
hit_levels = set()
for name, kw, exp in rule_cases:
    pv = purchase._purchase_value(**kw)
    hit_levels.add(pv["level"])
    chk("L 规则 " + name + " → " + exp, pv["level"] == exp,
        f"level={pv['level']} rules={[x['rule_id'] for x in pv['reasons']]}")
chk("L 四档结论各至少 1 条命中",
    hit_levels == {"建议购买", "可购买但非刚需", "谨慎购买", "不建议购买"},
    f"levels={sorted(hit_levels)}")
chk("L 端到端 R8（0 套有缺口）→ 谨慎购买",
    rg.get("suggestion_level") == "谨慎购买", f"level={rg.get('suggestion_level')}")
chk("L 四类新字段齐全且旧字段仍兼容",
    all(k in k0 for k in ("new_outfit_core_count", "functional_coverage_delta",
                          "category_saturation", "purchase_value",
                          "outfit_increment", "matchable_count")),
    f"keys={sorted(k0)}")
chk("L matchable_count 保留原语义但只进 diagnostics",
    k0.get("matchable_count")
    == (pv0.get("diagnostics") or {}).get("matchable_count")
    and "不参与购买结论" in (k0.get("matchable_count_meaning") or ""),
    f"count={k0.get('matchable_count')} diag={(pv0.get('diagnostics') or {}).get('matchable_count')}")
chk("L 结论不看组合数：A1 高重复仍由 R2 判不建议",
    r.get("suggestion_level") == "不建议购买"
    and (r.get("purchase_value") or {}).get("reasons", [{}])[0].get("rule_id") == "R2",
    f"level={r.get('suggestion_level')} "
    f"rules={[x['rule_id'] for x in (r.get('purchase_value') or {}).get('reasons', [])]}")

print("== M【阶段2】全衣橱功能库存盘点（场景/季节/正式度）==")
# 复用 u_stage1 的受控衣橱；另外建一个「6 件全日常夏装」的空白衣橱账号
add_user("u_stage2")
add_clothes("u_stage2", [
    {"name": f"日常衫{i}", "category": "上衣", "sub": "T恤", "color": "白",
     "season": "夏", "occasion": ["日常"], "warmth": 1, "formality": 2}
    for i in range(6)
])
m_item = {
    "name": "阶段2面试西装", "category": "上衣", "sub_category": "西装外套",
    "color": "深灰", "season": "冬", "occasion": ["面试", "正式"],
    "warmth_level": 4, "formality_level": 5,
}
m0 = evaluate("u_stage2", m_item, season="冬", temperature=10)
inv = m0.get("functional_inventory") or {}
chk("M1 functional_inventory 字段齐全且 scope=whole_wardrobe",
    inv.get("scope") == "whole_wardrobe"
    and all(k in inv for k in ("wardrobe_size", "sample_ok", "occasion",
                               "season", "formality", "has_blank_slot", "has_thin_slot")),
    f"keys={sorted(inv)}")
chk("M2 全衣橱空白档准确识别（面试/正式/冬/高）",
    inv.get("wardrobe_size") == 6 and inv.get("sample_ok") is True
    and inv.get("has_blank_slot") is True
    and set(inv["occasion"]["empty_slots"]) == {"面试", "正式"}
    and inv["season"]["empty_slots"] == ["冬"]
    and inv["formality"]["empty_slots"] == ["高"],
    f"occ={inv['occasion']['empty_slots']} sea={inv['season']['empty_slots']} "
    f"form={inv['formality']['empty_slots']}")
chk("M3 新品落点 inventory.count 为 0 而非 null（空白档可见）",
    all(inv[d]["inventory"][s]["count"] == 0
        for d, s in (("occasion", "面试"), ("season", "冬"), ("formality", "高"))),
    f"occ={inv['occasion']['inventory']}")
# 相对稀缺：让衣橱 6 件里 5 件日常、1 件通勤；通勤 1 < 中位 2.5 但 >0
add_user("u_stage2b")
add_clothes("u_stage2b", [
    {"name": f"日常{i}", "category": "上衣", "sub": "T恤", "color": "白",
     "season": "夏", "occasion": ["日常"], "warmth": 1, "formality": 2}
    for i in range(5)
] + [
    {"name": "通勤衫", "category": "上衣", "sub": "衬衫", "color": "蓝",
     "season": "夏", "occasion": ["通勤"], "warmth": 1, "formality": 3}
])
m_thin_item = dict(m_item, occasion=["通勤"], season="夏", formality_level=3,
                   name="阶段2通勤衬衫")
m1 = evaluate("u_stage2b", m_thin_item, season="夏", temperature=26)
inv1 = m1.get("functional_inventory") or {}
chk("M4 相对稀缺（thin）而非空白：件数>0 且低于自身中位数",
    "通勤" in inv1["occasion"]["thin_slots"]
    and "通勤" not in inv1["occasion"]["empty_slots"]
    and inv1["occasion"]["inventory"]["通勤"]["count"] == 1
    and inv1["has_thin_slot"] is True,
    f"thin={inv1['occasion']['thin_slots']} median={inv1['occasion']['median_count']}")
# 样本不足不报稀缺
add_user("u_stage2c")
add_clothes("u_stage2c", [
    {"name": "唯一日常", "category": "上衣", "sub": "T恤", "color": "白",
     "season": "夏", "occasion": ["日常"], "warmth": 1, "formality": 2}
])
m2 = evaluate("u_stage2c", dict(m_thin_item, name="阶段2小样本"), season="夏", temperature=26)
inv2 = m2.get("functional_inventory") or {}
chk("M5 样本<5 件时 sample_ok=False 且不报 thin",
    inv2.get("sample_ok") is False
    and inv2["occasion"]["thin_slots"] == [],
    f"sample_ok={inv2.get('sample_ok')} thin={inv2['occasion']['thin_slots']}")
# 阶段2 纯诊断：不参与结论；同 target 有无该字段不改变 level
pv_m = m0.get("purchase_value") or {}
chk("M6 阶段2 字段不参与结论（只进 result，不进 signals/diagnostics）",
    "functional_inventory" not in (pv_m.get("signals") or {})
    and "functional_inventory" not in (pv_m.get("diagnostics") or {})
    and m0.get("suggestion_level") in ("建议购买", "可购买但非刚需", "谨慎购买", "不建议购买"),
    f"level={m0.get('suggestion_level')} signals={sorted((pv_m.get('signals') or {}))}")

print("== N【阶段4】衣橱目标只改 pressure 分档，不改判重与 R 规则 ==")
# N1 温和归一：中文别名与英文 code 都收进规范值；空串按「本次不覆盖」
goal_req = schemas.PurchaseEvaluateRequest(
    user_id="u_goal",
    target_item=schemas.TargetItem(name="目标", category="上衣", sub_category="衬衫"),
    wardrobe_goal="胶囊衣橱",
)
chk("N1 请求目标中文别名归一为 capsule", goal_req.wardrobe_goal == "capsule",
    f"goal={goal_req.wardrobe_goal}")
chk("N2 空目标不覆盖资料设置",
    schemas.PurchaseEvaluateRequest(
        user_id="u_goal",
        target_item=schemas.TargetItem(name="目标", category="上衣"),
        wardrobe_goal="",
    ).wardrobe_goal is None
    and schemas.UserProfileUpdate(user_id="u_goal", wardrobe_goal="乱填").wardrobe_goal is None)
chk("N3 分档函数四目标口径正确（同一倍率）",
    [wardrobe_goals.pressure_from_ratio(1.67, g)
     for g in ("balanced", "capsule", "commute", "collect")]
    == ["medium", "high", "medium", "low"],
    f"thresholds={wardrobe_goals.WARDROBE_GOALS}")

# 受控衣橱：13 件上衣里衬衫 5 件 → 二级占比 5/13；
# 该用户二级占比中位数 3/13 → 倍率 1.67，正好落在 capsule(high) 与 collect(low) 之间。
add_user("u_goal")
goal_rows = []
for sub, n in (("衬衫", 5), ("针织衫", 3), ("T恤", 3), ("卫衣", 1), ("背心", 1)):
    for i in range(n):
        goal_rows.append({"name": f"{sub}{i+1}", "category": "上衣", "sub": sub,
                          "color": "蓝" if sub == "衬衫" else "灰", "br": "暗色",
                          "season": "四季", "fabric": "棉", "occasion": ["日常"],
                          "warmth": 2, "formality": 3})
for nm, cat, sub in (("黑长裤A", "下装", "长裤"), ("黑长裤B", "下装", "长裤"),
                     ("白鞋A", "鞋", "运动鞋"), ("白鞋B", "鞋", "运动鞋")):
    goal_rows.append({"name": nm, "category": cat, "sub": sub, "color": "黑",
                      "br": "暗色", "season": "四季", "fabric": "棉",
                      "occasion": ["日常"], "warmth": 3, "formality": 3})
add_clothes("u_goal", goal_rows)
goal_item = {
    "name": "紫色设计衬衫13", "category": "上衣", "sub_category": "衬衫",
    "color": "紫", "season": "春秋", "fabric": "真丝", "occasion": ["日常"],
    # 暖度 4（中档）让判重分数落到 0.5 以下，避免 R3 抢在饱和规则之前；
    # 季节写成 baseline(暖度2) 推断出的「春秋」，避免误报 season_added
    # 让 R4 抢在 R6 之前。
    "warmth_level": 4, "formality_level": 3,
}
by_goal = {}
for g in ("balanced", "capsule", "commute", "collect"):
    by_goal[g] = evaluate("u_goal", goal_item, season="春秋", temperature=18,
                          wardrobe_goal=g)
    sg = by_goal[g].get("category_saturation") or {}
    chk(f"N4 {g} 目标落到 result / saturation 并带回阈值",
        by_goal[g].get("wardrobe_goal") == g
        and sg.get("goal") == g
        and sg.get("goal_label") == wardrobe_goals.goal_label(g)
        and isinstance(sg.get("high_threshold"), (int, float)),
        f"pressure={sg.get('pressure')} ratio={sg.get('pressure_ratio')} "
        f"basis={sg.get('pressure_basis')}")
chk("N5 同一倍率 1.67 → capsule=high / collect=low / 其余 medium",
    [((by_goal[g].get("category_saturation") or {}).get("pressure"),
      (by_goal[g].get("category_saturation") or {}).get("pressure_ratio"))
     for g in ("balanced", "capsule", "commute", "collect")]
    == [("medium", 1.67), ("high", 1.67), ("medium", 1.67), ("low", 1.67)],
    f"ratios={[(by_goal[g].get('category_saturation') or {}).get('pressure_ratio') for g in by_goal]}")
chk("N6 倍率与样本口径不随目标变化",
    len({(by_goal[g].get("category_saturation") or {}).get("median_level2_share")
         for g in by_goal}) == 1
    and all((by_goal[g].get("category_saturation") or {}).get("sample_ok") is True
            for g in by_goal))
chk("N7 判重分数不随目标变化（目标不碰判重阈值）",
    len({by_goal[g].get("duplicate_score") for g in by_goal}) == 1
    and by_goal["capsule"].get("duplicate_score") < 0.5,
    f"scores={[by_goal[g].get('duplicate_score') for g in by_goal]}")
chk("N8 高饱和目标命中 R6，低饱和目标保持 R9（结论随口径改变但规则不变）",
    [x["rule_id"] for x in (by_goal["capsule"].get("purchase_value") or {}).get("reasons", [])] == ["R6"]
    and [x["rule_id"] for x in (by_goal["collect"].get("purchase_value") or {}).get("reasons", [])] == ["R9"],
    f"capsule={by_goal['capsule'].get('suggestion_level')} "
    f"collect={by_goal['collect'].get('suggestion_level')}")
chk("N9 饱和触发的结论文案点名目标口径；未触发时结果仍带目标标签",
    "胶囊衣橱" in (by_goal["capsule"].get("suggestion") or "")
    and (by_goal["collect"].get("category_saturation") or {}).get("goal_label") == "收藏多样",
    f"text={by_goal['capsule'].get('suggestion')[:90]}")

# 资料里的长期目标：不发 wardrobe_goal 时自动跟随；发了则只覆盖本次
db = SessionLocal()
u_goal = db.query(User).filter(User.user_id == "u_goal").first()
u_goal.wardrobe_goal = "commute"
db.commit()
db.close()
default_r = evaluate("u_goal", goal_item, season="春秋", temperature=18)
override_r = evaluate("u_goal", goal_item, season="春秋", temperature=18,
                      wardrobe_goal="capsule")
chk("N10 未覆盖时跟随资料目标（commute / 资料设置）",
    default_r.get("wardrobe_goal") == "commute"
    and default_r.get("wardrobe_goal_source") == "资料设置",
    f"goal={default_r.get('wardrobe_goal')} src={default_r.get('wardrobe_goal_source')}")
chk("N11 单次覆盖不改资料目标（capsule / 本次指定）",
    override_r.get("wardrobe_goal") == "capsule"
    and override_r.get("wardrobe_goal_source") == "本次指定",
    f"goal={override_r.get('wardrobe_goal')} src={override_r.get('wardrobe_goal_source')}")
chk("N12 目标不同 → 历史签名不同，不互相覆盖",
    default_r.get("_signature") != override_r.get("_signature"),
    f"default={default_r.get('_signature')} override={override_r.get('_signature')}")

print(f"\n==== 汇总: PASS={PASS} FAIL={FAIL} ====")
sys.exit(0 if FAIL == 0 else 1)
