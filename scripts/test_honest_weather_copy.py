# -*- coding: utf-8 -*-
"""诚实温度文案门禁（2026-12-03）。

锁定「不管衣服够不够厚，系统必须说实话」这条产品口径：
  1. 低温区（<11℃）天气文案必须按真实体感播报，禁止出现「贴近 26℃ 舒适线」；
  2. 摘要按体感分级（偏冷/偏凉/舒适/偏热），禁止无条件「穿着舒适」；
  3. 分级阈值：13→偏冷、19→偏凉、25→舒适、31→偏热；
  4. refine 文案低温区同样按体感播报；
  5. 本门禁只管文案，不管推荐结果——结果不变由等价性门禁另行锁定；
  6. ENGINE_LAYERING 写死 0，叠穿开启后的文案由 test_layering.py 覆盖。

用法（项目根目录）：
    PYTHONPATH=. C:/Python311/python.exe scripts/test_honest_weather_copy.py
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["ZHIPU_API_KEY"] = ""
os.environ["ENGINE_LAYERING"] = "0"  # 文案老契约锁死叠穿关闭
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "honest.db"))

import app.agent.engine as _engine  # noqa: E402
from app.agent.engine import (  # noqa: E402
    RecommendContext, RecommendEngine, rule_repo,
)

# 复用等价性门禁的固定 31 件衣橱：它在 -5℃ / 31℃ 都能产出合法搭配，
# 避免本门禁自造样本在低温凑不出组合而误判文案。
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
from test_recommend_equivalence import ITEMS  # noqa: E402

_pass = 0
_fail = 0


def check(name, cond, detail=""):
    global _pass, _fail
    if cond:
        _pass += 1
    else:
        _fail += 1
        print(f"FAIL {name}" + (f"  {detail}" if detail else ""))


def main():
    rule_repo.load()
    eng = RecommendEngine(rule_repo)

    # 1. 分级阈值（用真实实例方法，防止有人改成静态常量后行为漂移）
    for total, want in ((13.0, "偏冷"), (17.9, "偏冷"), (18.0, "偏凉"),
                        (19.0, "偏凉"), (23.9, "偏凉"), (24.0, "舒适"),
                        (29.0, "舒适"), (30.0, "偏热"), (31.0, "偏热")):
        check(f"feel_label({total})=={want}", eng._feel_label(total) == want,
              eng._feel_label(total))

    # 2. 各温度真实推荐文案
    items = ITEMS
    def ctx_at(t):
        return RecommendContext(
            user_id="honest_u", occasion="", weather_temp=t,
            weather_temp_min=t - 5, weather_temp_max=t + 4,
            weather_rain="无降雨", weather_rain_prob=0, temp_pref={},
            constraints={}, shown_outfit_ids=[], rejected_cores=[],
            body_shape=None, long_term_prefs={}, user_profile={},
            profile_source="none")

    for t in (-5.0, 3.0, 5.0, 10.0):
        res = eng.recommend(ctx_at(t), items)
        check(f"{t}℃ 有结果", bool(res.get("outfits")), str(res.get("reason", "")))
        if not res.get("outfits"):
            continue
        o = res["outfits"][0]
        weather = next((p["text"] for p in o["reason"]["points"]
                        if p["type"] == "weather"), "")
        summary = o["reason"]["summary"]
        check(f"{t}℃ 禁用舒适线措辞", "贴近 26℃ 舒适线" not in weather, weather)
        check(f"{t}℃ 天气说体感", "体感约" in weather, weather)
        check(f"{t}℃ 天气有分级", ("偏冷" in weather or "偏凉" in weather
                                   or "接近舒适" in weather), weather)
        check(f"{t}℃ 摘要禁用穿着舒适", "穿着舒适" not in summary, summary)
        check(f"{t}℃ 摘要带体感分级", "体感约" in summary and
              any(k in summary for k in ("偏冷", "偏凉", "舒适", "偏热")), summary)

    # 3. 温和区仍保持原口径（不误伤）
    for t in (15.0, 19.0, 22.0):
        res = eng.recommend(ctx_at(t), items)
        if not res.get("outfits"):
            continue
        o = res["outfits"][0]
        summary = o["reason"]["summary"]
        check(f"{t}℃ 摘要禁用穿着舒适", "穿着舒适" not in summary, summary)
        check(f"{t}℃ 摘要标舒适", "舒适" in summary, summary)

    # 4. 高温区诚实标偏热
    res = eng.recommend(ctx_at(31.0), items)
    if res.get("outfits"):
        summary = res["outfits"][0]["reason"]["summary"]
        check("31℃ 摘要禁用穿着舒适", "穿着舒适" not in summary, summary)
        check("31℃ 摘要标偏热", "偏热" in summary, summary)

    print(f"\n诚实温度文案：{_pass} PASS / {_fail} FAIL")
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(main())
