# -*- coding: utf-8 -*-
"""单品画像 / 口径归一 / 重复度算法单元测试（L1 纯函数）。"""
import pytest

from app.agent import garment_profile as gp


class TestNormalization:
    def test_category_aliases(self):
        assert gp.normalize_category("上衣") == "上装"
        assert gp.normalize_category("裤子") == "下装"
        assert gp.normalize_category("鞋子") == "鞋"
        assert gp.normalize_category("配件") == "配饰"
        assert gp.normalize_category("外套") == "外套"
        assert gp.normalize_category("") == "上装"

    @pytest.mark.parametrize("raw, expected", [
        ("", "四季"),
        ("冬季", "冬"),
        ("秋冬季", "冬"),
        ("春夏", "夏"),
        ("春天", "春"),
        ("秋天", "秋"),
        ("四季", "四季"),
        ("随便", "四季"),
    ])
    def test_season_converges_to_meta_enum(self, raw, expected):
        assert gp.normalize_season(raw) == expected

    @pytest.mark.parametrize("warmth, expected", [
        (5, "冬"), (4, "冬"), (3, "四季"), (2, "春秋"), (1, "夏"), (0, "夏"),
    ])
    def test_infer_season_by_warmth(self, warmth, expected):
        assert gp.infer_season(warmth) == expected

    def test_fabric_alias_normalization(self):
        assert gp.normalize_fabric("羊毛") == "毛"
        assert gp.normalize_fabric("涤纶") == "化纤"
        assert gp.normalize_fabric("纯棉") == "棉"
        # 未收录值原样保留，不臆造映射
        assert gp.normalize_fabric("神秘面料") == "神秘面料"
        assert gp.normalize_fabric("") == ""

    def test_color_alias_normalization(self):
        assert gp.normalize_color("藏青") == "藏蓝"
        assert gp.normalize_color("米色") == "米"
        assert gp.normalize_color("蓝色") == "蓝"
        assert gp.normalize_color("奶茶") == "米"
        assert gp.normalize_color("镭射银") == "镭射银"


class TestInference:
    def test_sub_category_keyword_longest_first(self):
        assert gp.infer_sub_category("白色短袖T恤", "上装") == "短袖T恤"
        assert gp.infer_sub_category("深蓝牛仔裤", "下装") == "牛仔裤"
        assert gp.infer_sub_category("卡其风衣", "外套") == "风衣"

    def test_given_sub_category_wins(self):
        assert gp.infer_sub_category("白衬衫", "上装", "打底衫") == "打底衫"

    def test_sub_category_falls_back_by_category(self):
        assert gp.infer_sub_category("神秘单品", "下装") == "长裤"
        assert gp.infer_sub_category("神秘单品", "鞋") == "运动鞋"

    @pytest.mark.parametrize("sub, category, expected", [
        ("羽绒服", "外套", 5),
        ("T恤", "上装", 1),
        ("西裤", "下装", 3),
        ("风衣", "外套", 3),
    ])
    def test_infer_warmth(self, sub, category, expected):
        assert gp.infer_warmth(sub, category) == expected

    def test_effective_warmth_replaces_placeholder_three(self):
        item = {"name": "黑色羽绒服", "category": "外套",
                "sub_category": "羽绒服", "warmth_level": 3}
        assert gp.effective_warmth(item) == 5

    def test_effective_warmth_trusts_explicit_value(self):
        item = {"name": "薄风衣", "category": "外套",
                "sub_category": "风衣", "warmth_level": 1}
        assert gp.effective_warmth(item) == 1

    def test_effective_warmth_named_prefers_name(self):
        """子品类被误标成风衣时，名字能纠正羽绒服的暖度。"""
        item = {"name": "黑色羽绒服", "category": "外套",
                "sub_category": "风衣", "warmth_level": 3}
        assert gp.effective_warmth(item) == 3
        assert gp.effective_warmth_named(item) == 5

    def test_effective_season_infers_from_warmth(self):
        item = {"season": "四季", "category": "外套",
                "sub_category": "羽绒服", "warmth_level": 5}
        assert gp.effective_season(item) == "冬"


class TestSimilarity:
    def test_fabric_similarity(self):
        assert gp.fabric_similarity("棉", "棉") == 1.0
        assert gp.fabric_similarity("混纺", "棉") == 0.5
        assert gp.fabric_similarity("毛", "针织") == 0.5  # 同家族
        assert gp.fabric_similarity("棉", "毛") == 0.0
        assert gp.fabric_similarity("", "棉") is None

    def test_season_similarity(self):
        assert gp.season_similarity("冬", "冬") == 1.0
        assert gp.season_similarity("四季", "冬") == 0.5
        assert gp.season_similarity("春秋", "春") == 0.5
        assert gp.season_similarity("夏", "冬") == 0.0
        # 缺失季节按「四季」归一，因此与任何季节都是半匹配
        assert gp.season_similarity(None, "冬") == 0.5

    def test_jaccard(self):
        assert gp.jaccard({"a", "b"}, {"a", "b"}) == 1.0
        assert gp.jaccard({"a"}, {"b"}) == 0.0
        assert gp.jaccard(set(), set()) == 0.0
        assert gp.jaccard({"a", "b"}, {"b", "c"}) == pytest.approx(1 / 3)


class TestCanonicalize:
    def test_all_dirty_fields_are_normalized(self):
        item = {
            "season": "冬季", "fabric": "羊毛", "color": "米色",
            "color_brightness": "深色", "sub_category": "短袖",
        }
        out = gp.canonicalize_item(item, strict=False)
        assert out["season"] == "冬"
        assert out["fabric"] == "毛"
        assert out["color"] == "米"
        assert out["color_brightness"] == "暗色"
        assert out["sub_category"] == "T恤"
        assert "_canonicalized" not in out

    def test_strict_mode_records_corrected_fields(self):
        out = gp.canonicalize_item(
            {"season": "冬季", "fabric": "羊毛", "color": "藏青"}, strict=True)
        assert set(out["_canonicalized"]) == {"season", "fabric", "color"}

    def test_valid_sub_category(self):
        assert gp.valid_sub_category("衬衫", "上装") is True
        assert gp.valid_sub_category("连衣裙", "上装") is False
        assert gp.valid_sub_category(gp.SUB_UNKNOWN, "上装") is True
        assert gp.valid_sub_category("", "上装") is True

    def test_warmth_bucket(self):
        assert gp.warmth_bucket(1) == "薄"
        assert gp.warmth_bucket(2) == "薄"
        assert gp.warmth_bucket(3) == "中"
        assert gp.warmth_bucket(4) == "中"
        assert gp.warmth_bucket(5) == "厚"
        assert gp.warmth_bucket("bad") == "中"

    def test_attribute_set_projection(self):
        item = {"category": "上装", "sub_category": "衬衫", "color": "白",
                "fabric": "棉", "style": "简约", "warmth_level": 2}
        attrs = gp.attribute_set(item)
        assert "category:上装" in attrs
        assert "sub_category:衬衫" in attrs
        assert "warmth:薄" in attrs
        only_color = gp.attribute_set(item, dims={"color"})
        assert only_color == {"color:白"}

    def test_attribute_set_skips_unknown_sentinel(self):
        attrs = gp.attribute_set({"category": "外套", "sub_category": gp.SUB_UNKNOWN})
        assert not any(a.startswith("sub_category:") for a in attrs)


class TestDuplicateAnalysis:
    TARGET = {
        "item_id": "t1", "name": "白衬衫", "category": "上装",
        "sub_category": "衬衫", "color": "白", "fabric": "棉",
        "style": "简约", "season": "四季", "warmth_level": 2,
    }

    def test_identical_item_is_highly_duplicate(self):
        closet = [{**self.TARGET, "item_id": "c1", "name": "衣橱里的白衬衫"}]
        res = gp.duplicate_analysis(self.TARGET, closet)
        assert res["score"] == 1.0
        assert res["level"] == "高度重复"
        assert res["same_category_count"] == 1
        assert res["nearest_item"]["item_id"] == "c1"
        assert res["shared_attributes"]

    def test_different_sub_category_is_capped(self):
        closet = [{**self.TARGET, "item_id": "c2", "sub_category": "T恤",
                   "name": "白T恤"}]
        res = gp.duplicate_analysis(self.TARGET, closet)
        assert res["score"] <= 0.65
        assert res["level"] in ("部分重复", "可新增")

    def test_different_category_is_not_compared(self):
        closet = [{**self.TARGET, "item_id": "c3", "category": "下装",
                   "sub_category": "西裤", "name": "白西裤"}]
        res = gp.duplicate_analysis(self.TARGET, closet)
        assert res["same_category_count"] == 0
        assert res["nearest_item"] is None
        assert res["level"] == "可新增"

    def test_empty_closet(self):
        res = gp.duplicate_analysis(self.TARGET, [])
        assert res["score"] == 0.0
        assert res["level"] == "可新增"
        assert res["shared_attributes"] == []
