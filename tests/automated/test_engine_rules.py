# -*- coding: utf-8 -*-
"""规则引擎单元测试（L1）。

覆盖 Agent 推荐核心：26℃ 穿衣法、气候修正、硬过滤、Top3 多样性、
可解释理由、负反馈排除，以及锁定方案上的加/换/改色三个修改动作。
"""
import re

import pytest

from app.agent.engine import (
    RecommendContext,
    RecommendEngine,
    minimal_category_key,
    minimal_category_keys,
    outfit_core_signature,
    rule_repo,
)

RULE_ID = re.compile(r"^[A-Z]\d{3}$")


def item(item_id, name, category, sub_category, color, warmth, formality,
         season="四季", fabric="混纺", style="简约", **extra):
    return {
        "item_id": item_id, "name": name, "category": category,
        "sub_category": sub_category, "color": color, "season": season,
        "fabric": fabric, "style": style, "fit_snug": "合身",
        "fit_silhouette": "直筒", "warmth_level": warmth,
        "formality_level": formality, "image_url": "", **extra,
    }


def wardrobe(*extra):
    base = [
        item("i01", "白衬衫", "上装", "衬衫", "白", 2, 4, fabric="棉"),
        item("i02", "黑T恤", "上装", "T恤", "黑", 1, 2, season="夏", style="休闲"),
        item("i03", "蓝色牛仔裤", "下装", "牛仔裤", "蓝", 2, 3, fabric="牛仔", style="休闲"),
        item("i04", "灰色西裤", "下装", "西裤", "灰", 2, 5, style="通勤"),
        item("i05", "米色半身裙", "下装", "半身裙", "米", 2, 3,
             season="春秋", style="甜美", fit_silhouette="A字"),
        item("i06", "黑色羽绒服", "外套", "羽绒服", "黑", 5, 3,
             season="冬", fabric="化纤", style="休闲"),
        item("i07", "卡其风衣", "外套", "风衣", "卡其", 3, 4,
             season="春秋", style="通勤"),
        item("i08", "白色帆布鞋", "鞋", "帆布鞋", "白", 1, 2, fabric="棉", style="休闲"),
        item("i09", "黑色皮鞋", "鞋", "皮鞋", "黑", 2, 5, fabric="皮革", style="通勤"),
        item("i10", "灰色围巾", "配饰", "围巾", "灰", 3, 3, season="冬", fabric="毛"),
        item("i11", "黑色托特包", "配饰", "包包", "黑", 1, 4, fabric="皮革", style="通勤"),
    ]
    return base + list(extra)


def ctx(temp=18, occasion="通勤", tmin=14, tmax=20, **extra):
    return RecommendContext(
        user_id="u_test", occasion=occasion,
        weather_temp=temp, weather_temp_min=tmin, weather_temp_max=tmax,
        **extra,
    )


@pytest.fixture(scope="module")
def engine():
    return RecommendEngine(rule_repo)


class TestWarmthNeed:
    def test_linear_formula(self, engine):
        assert engine._warmth_need(18) == 8.0
        assert engine._warmth_need(11) == 15.0
        assert engine._warmth_need(30) == 1.0  # 高于 26℃ 保底 1

    def test_low_temperature_convergence(self, engine):
        assert engine._warmth_need(5) == 16.2
        assert engine._warmth_need(-5) == 18.2

    def test_missing_temperature_defaults(self, engine):
        assert engine._warmth_need(None) == 4.0

    def test_climate_delta_splits_fit_and_truth(self, engine):
        snap = {"temp": 18, "delta": {"total": 4.0}}
        need_fit, need_truth, delta = engine._effective_need(18, snap)
        assert delta == 4.0
        assert need_fit == engine._warmth_need(14) == 12.0
        assert need_truth == 12.0

    def test_climate_fit_need_is_capped(self, engine):
        snap = {"temp": -20, "delta": {"total": 8.0}}
        need_fit, need_truth, _ = engine._effective_need(-20, snap)
        assert need_fit <= 20.0
        assert need_truth > need_fit


class TestRecommendContract:
    def test_empty_wardrobe_returns_actionable_reason(self, engine):
        result = engine.recommend(ctx(), [])
        assert result["outfits"] == []
        assert result["reason"]

    def test_returns_three_diverse_outfits(self, engine):
        result = engine.recommend(ctx(), wardrobe())
        outfits = result["outfits"]
        assert len(outfits) == 3
        ids = [o["outfit_id"] for o in outfits]
        assert len(set(ids)) == 3
        for outfit in outfits:
            assert {"outfit_id", "items", "score", "reason", "is_diff"}.issubset(outfit)
            assert outfit["score"] > 0
            assert outfit["reason"]["summary"]
            assert outfit["reason"]["points"]
            assert outfit["reason"]["sections"]

    def test_scores_are_sorted_descending(self, engine):
        outfits = engine.recommend(ctx(), wardrobe())["outfits"]
        scores = [o["score"] for o in outfits]
        assert scores == sorted(scores, reverse=True)

    def test_each_outfit_has_unique_core(self, engine):
        outfits = engine.recommend(ctx(), wardrobe())["outfits"]
        cores = [outfit_core_signature(o) for o in outfits]
        assert all(cores)
        assert len(set(cores)) == len(cores)

    def test_outfits_have_required_categories(self, engine):
        for outfit in engine.recommend(ctx(), wardrobe())["outfits"]:
            cats = {i["category"] for i in outfit["items"]}
            assert {"上装", "下装", "鞋"}.issubset(cats)

    def test_min_category_is_unique_within_outfit(self, engine):
        names = {it["name"]: it for it in wardrobe()}
        for outfit in engine.recommend(ctx(), wardrobe())["outfits"]:
            full = [names[i["name"]] for i in outfit["items"]]
            keys = minimal_category_keys(full)
            assert len(keys) == len(set(keys))

    def test_reason_points_are_traceable(self, engine):
        outfit = engine.recommend(ctx(), wardrobe())["outfits"][0]
        assert any(p["type"] == "weather" for p in outfit["reason"]["points"])
        for point in outfit["reason"]["points"]:
            assert RULE_ID.match(point["rule_id"]), point
            assert point["text"]

    def test_body_shape_adds_body_reason(self, engine):
        items = wardrobe(item("i12", "A字裙", "下装", "A字裙", "米", 2, 3,
                              season="春秋", style="甜美", fit_silhouette="A字"))
        outfits = engine.recommend(ctx(body_shape="梨形"), items)["outfits"]
        body_points = [p for o in outfits for p in o["reason"]["points"]
                       if p["type"] == "body"]
        assert body_points
        assert all(p["rule_id"].startswith("S01") for p in body_points)


class TestHardFilters:
    def test_exclude_color_filters_every_item(self, engine):
        result = engine.recommend(
            ctx(constraints={"exclude_colors": ["黑"]}), wardrobe())
        assert result["outfits"]
        for outfit in result["outfits"]:
            assert all(i["name"] != "黑色羽绒服" for i in outfit["items"])
            assert all(i["name"] != "黑色皮鞋" for i in outfit["items"])
            assert all(i["name"] != "黑色托特包" for i in outfit["items"])

    def test_cold_weather_requires_outer_layer(self, engine):
        result = engine.recommend(ctx(temp=5, tmin=4, tmax=8), wardrobe())
        assert result["outfits"]
        for outfit in result["outfits"]:
            cats = {i["category"] for i in outfit["items"]}
            assert "外套" in cats

    def test_hot_weather_blocks_heavy_outer(self, engine):
        result = engine.recommend(ctx(temp=28, tmin=26, tmax=30), wardrobe())
        assert result["outfits"]
        for outfit in result["outfits"]:
            cats = {i["category"] for i in outfit["items"]}
            assert "外套" not in cats

    def test_interview_blocks_casual_pieces(self, engine):
        items = wardrobe(
            item("i13", "连帽卫衣", "上装", "卫衣", "灰", 3, 2, style="休闲"),
            item("i14", "运动裤", "下装", "运动裤", "黑", 2, 1, style="运动"),
            item("i15", "拖鞋", "鞋", "拖鞋", "黑", 1, 1, style="休闲"),
        )
        result = engine.recommend(ctx(occasion="面试"), items)
        assert result["outfits"]
        forbidden = {"卫衣", "运动裤", "拖鞋"}
        for outfit in result["outfits"]:
            assert not {i["name"] for i in outfit["items"]} & forbidden

    def test_shown_outfits_are_excluded(self, engine):
        first = engine.recommend(ctx(), wardrobe())["outfits"][0]["outfit_id"]
        result = engine.recommend(
            ctx(shown_outfit_ids=[first]), wardrobe())
        assert result["outfits"]
        assert first not in [o["outfit_id"] for o in result["outfits"]]

    def test_rejected_core_is_excluded(self, engine):
        first = engine.recommend(ctx(), wardrobe())["outfits"][0]
        core = outfit_core_signature(first)
        result = engine.recommend(ctx(rejected_cores=[core]), wardrobe())
        assert result["outfits"]
        assert core not in [outfit_core_signature(o) for o in result["outfits"]]


class TestScoringAndClimate:
    def test_temp_pref_style_adds_s002(self, engine):
        names = {it["name"]: it for it in wardrobe()}
        outfit = engine.recommend(ctx(), wardrobe())["outfits"][0]
        full = {"items": [names[i["name"]] for i in outfit["items"]],
                "colors": [names[i["name"]]["color"] for i in outfit["items"]]}
        score, details = engine._score(full, ctx(temp_pref={"style": "简约"}))
        assert score >= 60
        assert any(d["rule_id"] == "S002" and d["delta"] == 2.0 for d in details)

    def test_climate_alert_on_extreme_cold(self, engine):
        cold = ctx(temp=-10, tmin=-15, tmax=-8, climate={
            "city": "哈尔滨", "temp": -10,
            "apparent_temp": -16, "delta": {"total": 6.0},
        })
        result = engine.recommend(cold, wardrobe())
        alert = result.get("climate_alert")
        assert alert is not None
        assert alert["city"] == "哈尔滨"
        assert alert["gap"] >= 8.0
        assert alert["need_truth"] > alert["max_capacity"]
        assert "保暖" in alert["message"]

    def test_visual_scores_follow_shadow_contract(self, engine):
        outfit = engine.recommend(ctx(), wardrobe())["outfits"][0]
        visuals = engine._visual_scores({
            "items": [{"name": "白衬衫", "category": "上装",
                       "sub_category": "衬衫", "color": "白",
                       "fit_snug": "合身", "fit_silhouette": "直筒",
                       "warmth_level": 2}],
            "colors": ["白"],
        })
        assert visuals
        for v in visuals:
            assert v["rule_id"].startswith("V")
            assert "shadow" in v


class TestStructureHelpers:
    def test_core_signature_only_counts_core_categories(self):
        outfit = {"items": [
            {"item_id": "b", "category": "下装"},
            {"item_id": "a", "category": "上装"},
            {"item_id": "s", "category": "鞋"},
            {"item_id": "x", "category": "配饰"},
        ]}
        assert outfit_core_signature(outfit) == "a_b"

    def test_core_signature_without_core(self):
        assert outfit_core_signature({"items": [{"item_id": "s", "category": "鞋"}]}) == ""

    def test_minimal_category_uses_alias_table(self):
        assert minimal_category_key({"sub_category": "短袖"}) == "T恤"
        assert minimal_category_key({"sub_category": "阔腿裤"}) == "长裤"
        assert minimal_category_keys([{"sub_category": ""}, {"sub_category": "包包"}]) == ["包包"]


class TestModificationActions:
    @staticmethod
    def full_base(engine, items=None):
        items = items or wardrobe()
        names = {it["name"]: it for it in items}
        outfit = engine.recommend(ctx(), items)["outfits"][0]
        return [names[i["name"]] for i in outfit["items"]], items

    def test_augment_adds_new_min_category(self, engine):
        base, items = self.full_base(engine)
        result = engine.augment(base, "配饰", items, ctx())
        assert result["outfit"] is not None, result.get("reason")
        assert result["added_name"] == "黑色托特包"
        assert len(result["outfit"]["items"]) == len(base) + 1

    def test_augment_refuses_duplicate_min_category(self, engine):
        base, items = self.full_base(engine)
        # 先加一只卡其托特包（与主色同色，不触发三色原则），
        # 此时围巾与包包都已被占用，再想加一条围巾应被同最小品类规则拒绝
        bag = item("i21", "卡其托特包", "配饰", "包包", "卡其", 1, 4, style="通勤")
        with_bag = engine.augment(base, "配饰", items + [bag], ctx())
        assert with_bag["outfit"] is not None, with_bag.get("reason")
        scarf = item("i20", "米色围巾", "配饰", "围巾", "米", 3, 3)
        result = engine.augment(with_bag["outfit"]["items"], "配饰",
                                items + [bag, scarf], ctx())
        assert result["outfit"] is None
        assert "已经有一件" in result["reason"]

    def test_refine_swaps_scarf_for_bag(self, engine):
        base, items = self.full_base(engine)
        result = engine.refine(base, "配饰", items, ctx(), sub_category="包包")
        assert result["outfit"] is not None, result.get("reason")
        assert result["from_name"] == "灰色围巾"
        assert result["to_name"] == "黑色托特包"
        assert result["kept_count"] == len(base) - 1

    def test_recolor_swaps_same_silhouette_colors(self, engine):
        items = wardrobe(
            item("i12", "蓝色衬衫", "上装", "衬衫", "蓝", 2, 4, style="通勤"),
            item("i13", "黑色牛仔裤", "下装", "牛仔裤", "黑", 2, 3,
                 fabric="牛仔", style="休闲"),
            item("i14", "黑色帆布鞋", "鞋", "帆布鞋", "黑", 1, 2, style="休闲"),
        )
        base, _ = self.full_base(engine, items)
        result = engine.recolor(base, items, ctx(), tone="暗色")
        assert result["outfit"] is not None, result.get("reason")
        assert result["changes"]
        assert all(c["from"] != c["to"] for c in result["changes"])
        assert result["outfit"]["fingerprint"].startswith("recolor_")
