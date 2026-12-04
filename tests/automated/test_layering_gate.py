# -*- coding: utf-8 -*-
"""引擎分层（ENGINE_LAYERING）灰度门控测试。

这一层是推荐质量升级的开关：开启后低温场景允许在内搭/中层上再叠一层，
并用 F023「同层唯一」防呆；关闭时必须与旧版结果逐字节一致。用例通过
monkeypatch 直接切换模块级常量，在同一进程内对比两种口径。
"""
import pytest

from app.agent import engine as engine_mod
from app.agent.engine import RecommendEngine, RecommendContext, rule_repo
from app.agent.garment_profile import normalize_category


def item(item_id, name, category, sub_category, color, warmth, formality,
         season="四季", fabric="混纺", style="简约", silhouette="直筒"):
    return {
        "item_id": item_id, "name": name, "category": category,
        "sub_category": sub_category, "color": color, "season": season,
        "fabric": fabric, "style": style, "fit_snug": "合身",
        "fit_silhouette": silhouette, "warmth_level": warmth,
        "formality_level": formality, "image_url": "",
    }


def wardrobe():
    return [
        item("i01", "白衬衫", "上衣", "衬衫", "白", 2, 4, fabric="棉"),
        item("i02", "黑T恤", "上衣", "T恤", "黑", 1, 2, season="夏", style="休闲"),
        item("i03", "蓝色牛仔裤", "下装", "牛仔裤", "蓝", 2, 3,
             fabric="牛仔", style="休闲"),
        item("i04", "灰色西裤", "下装", "西裤", "灰", 2, 5, style="通勤"),
        item("i05", "米色半身裙", "下装", "半身裙", "米", 2, 3,
             season="春秋", style="甜美", silhouette="A字"),
        item("i06", "黑色羽绒服", "外套", "羽绒服", "黑", 5, 3,
             season="冬", fabric="化纤", style="休闲"),
        item("i07", "卡其风衣", "外套", "风衣", "卡其", 3, 4,
             season="春秋", style="通勤"),
        item("i08", "白色帆布鞋", "鞋", "帆布鞋", "白", 1, 2,
             fabric="棉", style="休闲"),
        item("i09", "黑色皮鞋", "鞋", "皮鞋", "黑", 2, 5,
             fabric="皮革", style="通勤"),
        item("i10", "灰色围巾", "配饰", "围巾", "灰", 3, 3,
             season="冬", fabric="毛"),
        item("i11", "黑色托特包", "配饰", "包包", "黑", 1, 4,
             fabric="皮革", style="通勤"),
    ]


def ctx(temp):
    return RecommendContext(
        user_id="u_layer", occasion="通勤",
        weather_temp=temp, weather_temp_min=temp - 4, weather_temp_max=temp + 2,
    )


def top_count(outfit):
    return sum(1 for it in outfit["items"] if it["category"] in ("上衣", "上装"))


@pytest.fixture(scope="module")
def engine():
    return RecommendEngine(rule_repo)


class TestFlag:
    def test_flag_is_on_for_this_suite(self):
        # conftest 在 import app 之前把 ENGINE_LAYERING 默认设为 1
        assert engine_mod.ENGINE_LAYERING is True

    def test_ceiling_is_below_eleven_degrees(self):
        assert engine_mod._LAYER_TEMP_CEIL == 11


class TestLowTemperatureLayering:
    def test_layering_on_adds_an_inner_layer(self, engine):
        assert engine_mod.ENGINE_LAYERING is True
        outfits = engine.recommend(ctx(5), wardrobe())["outfits"]
        assert outfits
        assert max(top_count(o) for o in outfits) >= 2

    def test_layering_off_keeps_single_top(self, engine, monkeypatch):
        monkeypatch.setattr(engine_mod, "ENGINE_LAYERING", False)
        outfits = engine.recommend(ctx(5), wardrobe())["outfits"]
        assert outfits
        assert all(top_count(o) == 1 for o in outfits)

    def test_layering_changes_cold_scene_result(self, engine, monkeypatch):
        on = engine.recommend(ctx(5), wardrobe())["outfits"]
        monkeypatch.setattr(engine_mod, "ENGINE_LAYERING", False)
        off = engine.recommend(ctx(5), wardrobe())["outfits"]
        assert [o["outfit_id"] for o in on] != [o["outfit_id"] for o in off]


class TestEquivalence:
    def test_warm_weather_is_identical_both_flags(self, engine, monkeypatch):
        """分层只影响 <11℃，18℃ 下开关两侧必须完全一致。"""
        assert engine_mod.ENGINE_LAYERING is True
        on = engine.recommend(ctx(18), wardrobe())["outfits"]
        monkeypatch.setattr(engine_mod, "ENGINE_LAYERING", False)
        off = engine.recommend(ctx(18), wardrobe())["outfits"]

        assert [(o["outfit_id"], o["score"]) for o in on] == \
               [(o["outfit_id"], o["score"]) for o in off]


class TestF023SameLayerGuard:
    @staticmethod
    def outfit():
        return {
            "items": [
                item("i01", "白衬衫", "上衣", "衬衫", "白", 2, 4, fabric="棉"),
                item("i03", "蓝色牛仔裤", "下装", "牛仔裤", "蓝", 2, 3,
                     fabric="牛仔", style="休闲"),
                item("i06", "黑色羽绒服", "外套", "羽绒服", "黑", 5, 3,
                     season="冬", fabric="化纤", style="休闲"),
                item("i07", "黑色风衣", "外套", "风衣", "黑", 3, 4,
                     season="春秋", style="通勤"),
                item("i08", "白色帆布鞋", "鞋", "帆布鞋", "白", 1, 2,
                     fabric="棉", style="休闲"),
            ],
            "colors": ["白", "蓝", "黑", "黑", "白"],
            "categories": {"上装", "下装", "外套", "鞋"},
            "sub_categories": {"衬衫", "牛仔裤", "羽绒服", "风衣", "帆布鞋"},
        }

    def test_two_outer_layers_are_rejected_when_on(self, engine):
        assert engine_mod.ENGINE_LAYERING is True
        assert engine._reject_reason(self.outfit(), ctx(18)) == "F023"

    def test_guard_is_inactive_when_off(self, engine, monkeypatch):
        monkeypatch.setattr(engine_mod, "ENGINE_LAYERING", False)
        # 关闭分层后没有 F023，这件“羽绒服 + 风衣”会落到更早的保暖总量规则 F009
        assert engine._reject_reason(self.outfit(), ctx(18)) == "F009"
