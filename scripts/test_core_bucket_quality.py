# -*- coding: utf-8 -*-
"""方向一「核心分桶」质量门禁（2026-12-03）。

Vivian 以产品负责人身份授权：放弃「12/12 逐字节一致」与全局 MMR，允许推荐
结果在合理范围内变化。旧门禁 `test_recommend_equivalence.py` 仍锁住回退路径
（ENGINE_CORE_BUCKET=0），本门禁锁住新路径的质量下界：

  1. 12 场景 Top3 与旧基线重合 ≥ 30/36（83.3%）：当前实测 34/36。
  2. 每个场景 Top3 套数不为 0（基线有结果时）。
  3. 每套 Top3 都必须通过硬过滤（分桶不能放出违规搭配）。
  4. 同一场景 Top3 的核心骨架互不相同（局部 TopK 后仍有差异化）。
  5. 空结果 reason 与基线一致（诊断口径不变）。
  6. 全量枚举的拒绝原因统计与基线逐字节一致（硬规则一条没改）。

用法：
    PYTHONHASHSEED=0 PYTHONPATH=. C:/Python311/python.exe scripts/test_core_bucket_quality.py
"""
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
# 本门禁的合法性基线是 _enumerate()（不传 ctx、不展开叠穿），
# 必须在 import app.agent.engine 之前锁定 ENGINE_LAYERING=0：
# test_recommend_equivalence 虽也写死 0，但它在本脚本后面才 import，
# 那时 engine 模块常量早已由 .env（现为 1）算好，导致低温场景多出
# 「衬衫+针织衫」叠穿套，被基线误判非法（cold_travel.all_valid 红叉）。
# 叠穿语义由 test_layering.py 单独验收，与本门禁互不干扰。
os.environ["ENGINE_LAYERING"] = "0"
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + str(Path(tempfile_dir := os.environ.get("TMP", "/tmp")) / "core_bucket_quality.db"))

import app.agent.engine as _engine  # noqa: E402
from app.agent.engine import RecommendContext, _cat_rank, rule_repo  # noqa: E402

_engine._STYLE_CONFLICTS = [
    frozenset(("formal", "sport")), frozenset(("formal", "soft")),
    frozenset(("sport", "soft")), frozenset(("sport", "retro")),
    frozenset(("sport", "statement")),
]

rule_repo.load()

import test_recommend_equivalence as T  # noqa: E402

ENG = _engine.RecommendEngine(rule_repo)
BASE = json.loads((ROOT / "scripts" / "equivalence_baseline.json").read_text(encoding="utf-8"))
MIN_OVERLAP = 30  # 36 个 Top3 槽位里至少 30 个与旧路径一致

passed = 0
failed = 0


def check(cond, label, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {label} {detail}")
    else:
        failed += 1
        print(f"FAIL {label} {detail}")


overlap_total = 0
for name, cfg in T.SCENARIOS:
    ctx = T._ctx(cfg)
    res = ENG.recommend(ctx, T.ITEMS)
    outfits = res.get("outfits", [])
    base_top3 = BASE[name]["top3"]

    # 1. Top3 套数（基线有结果时必须有 3 套）
    check(len(outfits) == len(base_top3), f"{name}.top3_count",
          f"{len(outfits)} vs {len(base_top3)}")

    # 2. 重合度：与基线同口径——按 _cat_rank 排类别后的 item_id 序列
    base_ids = [tuple(o["item_ids"]) for o in base_top3]
    new_ids = [tuple(it["item_id"] for it in sorted(
        o["items"], key=lambda x: _cat_rank(x.get("category")))) for o in outfits]
    overlap_total += len(set(base_ids) & set(new_ids))

    # 3. 每套都必须来自全量枚举的合法集合。用 fingerprint 比对：
    # _to_response 会裁剪单品字段，直接重跑 _reject_reason 会误判（如 sport F004）。
    full_valid_fps = set()
    for o in ENG._enumerate(T.ITEMS):
        if ENG._reject_reason(o, ctx) is None:
            full_valid_fps.add(o["fingerprint"])
    check(all(o["outfit_id"] in full_valid_fps for o in outfits),
          f"{name}.all_valid")

    # 4. 核心骨架互不相同
    sigs = [_engine.outfit_core_signature(o) for o in outfits]
    check(len(sigs) == len(set(sigs)), f"{name}.distinct_cores", str(sigs))

    # 5. 空结果诊断
    check(res.get("reason", "") == BASE[name]["empty_reason"], f"{name}.empty_reason")

    # 6. 全量枚举拒绝统计不变（直接跑 _enumerate + _reject_reason）
    full = Counter()
    ctx2 = T._ctx(cfg)
    for o in ENG._enumerate(T.ITEMS):
        why = ENG._reject_reason(o, ctx2)
        if why:
            full[why] += 1
    check(dict(sorted(full.items())) == BASE[name]["rejected_full"],
          f"{name}.rejected_full")

check(overlap_total >= MIN_OVERLAP, "top3_overall_overlap",
      f"{overlap_total}/36 >= {MIN_OVERLAP}")

print(f"\n结果：PASS={passed} FAIL={failed}")
print(f"Top3 重合：{overlap_total}/36 ({overlap_total / 36 * 100:.1f}%)")
sys.exit(1 if failed else 0)
