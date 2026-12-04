# -*- coding: utf-8 -*-
"""推荐引擎等价性门禁（2026-12-02，2026-12-03 分层契约）。

固定衣橱 / 天气 / 场景 / 偏好，锁定四类签名：
  1. Top3 的单品集合、顺序、score、score_details、visual_scores、reason
  2. 空结果 reason
  3. recommend 过程中的拒绝原因统计
  4. 完整枚举（_enumerate × _reject_reason）的拒绝原因统计

两层契约（2026-12-03 Vivian 以产品负责人身份授权放弃逐字节一致）：
  - ENGINE_CORE_BUCKET=1（默认分桶路径）：逐字节锁已废弃。校验 Top3 重合
    ≥30/36、空结果诊断一致、完整枚举拒绝统计逐字节一致；过程拒绝统计随
    候选集收缩，不再逐字节比较。质量下界另由 test_core_bucket_quality.py 锁。
  - ENGINE_CORE_BUCKET=0（全量回退路径）：原 12/12 逐字节契约不变。
  - ENGINE_LAYERING 在本脚本内写死 0：叠穿上线前的老契约逐字节锁死，
    叠穿逻辑由 test_layering.py 单独验收（2026-12-03 Vivian 拍板）。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_recommend_equivalence.py --save
    PYTHONPATH=. C:/Python311/python.exe scripts/test_recommend_equivalence.py
    ENGINE_CORE_BUCKET=0 PYTHONPATH=. C:/Python311/python.exe scripts/test_recommend_equivalence.py
"""
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["ENGINE_LAYERING"] = "0"  # 老契约写死关闭；叠穿由 test_layering.py 单独测
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "equiv.db"))

import app.agent.engine as _engine  # noqa: E402
from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, _cat_rank, rule_repo,
)

# V004 文案按 _STYLE_CONFLICTS 遍历顺序取首个命中；原定义是 frozenset 集合，
# 遍历顺序随进程哈希种子抖动，导致同一搭配两次运行的理由文案可能不同。
# 测试内固定为声明顺序，消除基线不确定性（不改动产品代码行为）。
_engine._STYLE_CONFLICTS = [
    frozenset(("formal", "sport")), frozenset(("formal", "soft")),
    frozenset(("sport", "soft")), frozenset(("sport", "retro")),
    frozenset(("sport", "statement")),
]

rule_repo.load()
ENG = RecommendEngine(rule_repo)


def I(iid, name, cat, sub, color, bright="暗色", warmth=2, form=3,
      season="四季", fabric="棉", style="基础款", fit=None, sil=None):
    d = {
        "item_id": iid, "name": name, "category": cat, "sub_category": sub,
        "color": color, "color_brightness": bright, "warmth_level": warmth,
        "formality_level": form, "season": season, "fabric": fabric,
        "style": style, "image_url": "img/" + iid + ".png",
    }
    if fit:
        d["fit_snug"] = fit
    if sil:
        d["fit_silhouette"] = sil
    return d


# 固定衣橱：31 件，覆盖上装/下装/鞋/外套/配饰/连衣裙/套装，
# 以及短袖/吊带/围巾/丝巾/双包/帽子等会触发各条硬规则的组合。
ITEMS = [
    I("t01", "黑色长袖衬衫", "上装", "衬衫", "黑", warmth=2, form=4, style="通勤"),
    I("t02", "白色短袖T恤", "上装", "T恤", "白", bright="亮色", warmth=1, form=1, style="休闲"),
    I("t03", "米色针织衫", "上装", "针织衫", "米", bright="亮色", warmth=4, form=3),
    I("t04", "黑色厚毛衣", "上装", "毛衣", "黑", warmth=4, form=2, style="休闲"),
    I("t05", "蓝色卫衣", "上装", "卫衣", "蓝", warmth=3, form=1, style="运动"),
    I("t06", "白色吊带", "上装", "吊带", "白", bright="亮色", warmth=1, form=1),
    I("t07", "黑色打底衫", "上装", "打底衫", "黑", warmth=2, form=2),
    I("t08", "灰色西装马甲", "上装", "马甲", "灰", warmth=3, form=4, style="通勤"),
    I("b01", "黑色直筒牛仔裤", "下装", "牛仔裤", "黑", warmth=2, form=2, style="休闲"),
    I("b02", "黑色西裤", "下装", "西裤", "黑", warmth=2, form=4, style="通勤"),
    I("b03", "卡其色休闲裤", "下装", "休闲裤", "卡其", warmth=2, form=2),
    I("b04", "蓝色短裤", "下装", "短裤", "蓝", warmth=1, form=1, style="休闲"),
    I("b05", "米色半身裙", "下装", "半身裙", "米", bright="亮色", warmth=2, form=3),
    I("b06", "黑色运动裤", "下装", "运动裤", "黑", warmth=2, form=1, style="运动"),
    I("s01", "白色皮质运动鞋", "鞋", "运动鞋", "白", bright="亮色", warmth=2, form=1, style="运动"),
    I("s02", "黑色乐福鞋", "鞋", "乐福鞋", "黑", warmth=2, form=3),
    I("s03", "黑色皮鞋", "鞋", "皮鞋", "黑", warmth=2, form=4, style="通勤"),
    I("s04", "棕色凉鞋", "鞋", "凉鞋", "棕", warmth=1, form=1),
    I("s05", "黑色短靴", "鞋", "靴子", "黑", warmth=3, form=3),
    I("o01", "黑色长款大衣", "外套", "大衣", "黑", warmth=5, form=4, style="通勤"),
    I("o02", "深蓝羽绒服", "外套", "羽绒服", "蓝", warmth=5, form=1, style="休闲"),
    I("o03", "卡其风衣", "外套", "风衣", "卡其", warmth=3, form=3),
    I("o04", "黑色冲锋衣", "外套", "冲锋衣", "黑", warmth=4, form=1, style="运动"),
    I("a01", "米色围巾", "配饰", "围巾", "米", bright="亮色", warmth=3),
    I("a02", "黑色丝巾", "配饰", "丝巾", "黑", warmth=1, form=3),
    I("a03", "黑色托特包", "配饰", "包包", "黑", warmth=1, form=3),
    I("a04", "黑色链条包", "配饰", "包包", "黑", warmth=1, form=4, style="通勤"),
    I("a05", "黑色棒球帽", "配饰", "帽子", "黑", warmth=1, form=1, style="休闲"),
    I("d01", "黑色针织连衣裙", "连衣裙", "连衣裙", "黑", warmth=4, form=3),
    I("d02", "红色吊带连衣裙", "连衣裙", "连衣裙", "红", bright="亮色", warmth=1, form=2),
    I("u01", "黑色西装套装", "套装", "西装套装", "黑", warmth=3, form=5, style="通勤"),
]

BASE_CFG = dict(
    weather_temp=22.0, weather_temp_min=15.0, weather_temp_max=26.0,
    weather_rain="无降雨", weather_rain_prob=0, occasion="日常",
    temp_pref={}, constraints={}, shown_outfit_ids=[], rejected_cores=[],
    body_shape=None, long_term_prefs={}, user_profile=None,
)

SCENARIOS = [
    ("cold_travel", dict(occasion="旅游", weather_temp=-5.0,
                         weather_temp_min=-12.0, weather_temp_max=2.0)),
    ("cool_daily", dict(weather_temp=15.0, weather_temp_min=10.0,
                        weather_temp_max=19.0)),
    ("warm_daily", dict()),
    ("hot_out", dict(occasion="出游", weather_temp=31.0,
                     weather_temp_min=26.0, weather_temp_max=35.0)),
    ("rainy", dict(weather_temp=18.0, weather_temp_min=14.0,
                   weather_temp_max=21.0, weather_rain="小雨", weather_rain_prob=80)),
    ("interview", dict(occasion="面试", weather_temp=20.0,
                       weather_temp_min=16.0, weather_temp_max=24.0)),
    ("sport", dict(occasion="运动", weather_temp=20.0,
                   weather_temp_min=16.0, weather_temp_max=24.0)),
    ("unknown_weather", dict(weather_temp=None, weather_temp_min=None,
                             weather_temp_max=None)),
    ("exclude_black", dict(constraints={"exclude_colors": ["黑"]})),
    ("shown_and_rejected", dict(
        shown_outfit_ids=["b01_s01_t01"], rejected_cores=["b01_t01"])),
    ("summer_scarf_f019", dict(weather_temp=19.0, weather_temp_min=18.0,
                               weather_temp_max=22.0)),
    ("profile_match", dict(user_profile={"color": {"黑": 2.4}, "style": {"通勤": 2.0}})),
]

BASELINE = Path(__file__).resolve().parent / "equivalence_baseline.json"


def _ctx(cfg):
    kw = dict(BASE_CFG)
    kw.update(cfg)
    return RecommendContext(user_id="equiv_u", **kw)


def build_signature():
    result = {}
    orig_to_response = RecommendEngine._to_response
    orig_reject = RecommendEngine._reject_reason
    orig_reject_facts = RecommendEngine._reject_reason_from_facts

    for name, cfg in SCENARIOS:
        top3_raw = []
        rec_counter = Counter()

        def spy_to_response(self, outfit):
            top3_raw.append(outfit)
            return orig_to_response(self, outfit)

        def _record(why):
            if why:
                rec_counter[why] += 1
            return why

        def spy_reject(self, outfit, ctx):
            return _record(orig_reject(self, outfit, ctx))

        def spy_reject_facts(self, facts, ctx):
            return _record(orig_reject_facts(self, facts, ctx))

        RecommendEngine._to_response = spy_to_response
        RecommendEngine._reject_reason = spy_reject
        RecommendEngine._reject_reason_from_facts = spy_reject_facts
        try:
            res = ENG.recommend(_ctx(cfg), ITEMS)
        finally:
            RecommendEngine._to_response = orig_to_response
            RecommendEngine._reject_reason = orig_reject
            RecommendEngine._reject_reason_from_facts = orig_reject_facts

        top3 = []
        for o in top3_raw:
            ordered = sorted(o["items"], key=lambda x: _cat_rank(x.get("category")))
            top3.append({
                "fingerprint": o.get("outfit_id") or o["fingerprint"],
                "item_ids": [it["item_id"] for it in ordered],
                "score": o["score"],
                "score_details": o.get("score_details", []),
                "visual_scores": o.get("visual_scores", []),
                "reason": o.get("reason"),
                "degraded_note": o.get("degraded_note", ""),
            })

        # 完整枚举基线：验证枚举集合与判定逻辑都未变。
        full_counter = Counter()
        ctx2 = _ctx(cfg)
        for o in ENG._enumerate(ITEMS):
            why = ENG._reject_reason(o, ctx2)
            if why:
                full_counter[why] += 1

        result[name] = {
            "top3": top3,
            "empty_reason": res.get("reason", ""),
            "rejected_recommend": dict(sorted(rec_counter.items())),
            "rejected_full": dict(sorted(full_counter.items())),
        }
    return result


def _diff_paths(a, b, prefix=""):
    """列出两个 JSON 结构的前若干差异路径。"""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            out.extend(_diff_paths(a.get(k), b.get(k), prefix + "." + k))
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(prefix + f" len {len(a)}->{len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(_diff_paths(x, y, prefix + f"[{i}]"))
    elif a != b:
        out.append(prefix + f" {a!r}->{b!r}")
    return out


def main():
    sig = build_signature()
    if "--save" in sys.argv[1:]:
        BASELINE.write_text(
            json.dumps(sig, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
        print("baseline saved:", BASELINE)
        print("scenarios:", len(sig),
              "| top3 sizes:", {k: len(v["top3"]) for k, v in sig.items()})
        return 0

    if not BASELINE.exists():
        print("FAIL 基线不存在，请先用 --save 生成")
        return 2

    base = json.loads(BASELINE.read_text(encoding="utf-8"))

    if _engine.ENGINE_CORE_BUCKET:
        # 授权放宽契约：分桶后候选集收缩，Top3 与过程拒绝统计允许变化；
        # 仍锁住「结果重合度」「空结果诊断」「全量枚举判定逻辑」三条不变量。
        fails = []
        overlap = 0
        for scen, b in base.items():
            n = sig.get(scen, {})
            bs = {o["fingerprint"] for o in b["top3"]}
            ns = {o["fingerprint"] for o in n.get("top3", [])}
            ov = len(bs & ns)
            overlap += ov
            if ov < 2:
                fails.append(f"{scen}.top3_overlap {ov}/3")
            if b.get("empty_reason") != n.get("empty_reason"):
                fails.append(f"{scen}.empty_reason")
            if b.get("rejected_full") != n.get("rejected_full"):
                fails.append(f"{scen}.rejected_full")
            print(("PASS  " if not any(f.startswith(scen + ".") for f in fails)
                   else "FAIL  ") + scen + f"  Top3重合 {ov}/3")
        print(f"\n等价性（授权放宽）：Top3 {overlap}/{3 * len(base)}，"
              f"需要 ≥30；失败项 {len(fails)}")
        for f in fails:
            print("  FAIL " + f)
        return 1 if fails or overlap < 30 else 0

    fails = 0
    for scen in base:
        if json.dumps(base[scen], ensure_ascii=False, sort_keys=True) == \
                json.dumps(sig.get(scen), ensure_ascii=False, sort_keys=True):
            print("PASS  " + scen)
        else:
            fails += 1
            diffs = _diff_paths(base[scen], sig.get(scen), scen)[:8]
            print("FAIL  " + scen + "  " + " | ".join(diffs))

    print(f"\n等价性：{len(base) - fails}/{len(base)} 场景完全一致")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
