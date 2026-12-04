# -*- coding: utf-8 -*-
"""接口集成测试（L2/L3）。

走完整 FastAPI HTTP 栈（中间件 + 路由 + Pydantic + SQLAlchemy），验证：

- 登录鉴权：401 未登录 / 403 越权（query、body、资源归属三条路径）
- 注册登录：凭据校验、重复账号、错误密码
- 衣物 CRUD：创建 / 列表 / 详情 / 更新 / 删除，以及品类枚举校验
- 图片上传：扩展名白名单、落盘后静态资源可访问
- 反馈闭环：标签解析 -> 偏好重算 -> 撤销精确回退
- 购前评估：与衣橱联动，返回 R1–R9 结论契约
- 运维探针：规则库与知识库加载状态
"""
import base64

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class TestHealth:
    def test_health_reports_rules_and_kb(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["rules_loaded"]["filter_rules"] > 0
        assert body["rules_loaded"]["score_rules"] > 0
        assert body["knowledge_base"]["ready"] is True
        assert body["knowledge_base"]["docs"] >= 3


class TestAuth:
    def test_protected_route_requires_token(self, client):
        resp = client.get("/api/v1/clothing", params={"user_id": "u_anyone"})
        assert resp.status_code == 401
        assert resp.json()["code"] == 401
        assert "登录" in resp.json()["msg"]

    def test_query_user_id_mismatch_is_forbidden(self, client, user_factory):
        owner = user_factory("owner")
        other = user_factory("other")
        resp = client.get("/api/v1/clothing",
                          params={"user_id": other["user_id"]},
                          headers=owner["headers"])
        assert resp.status_code == 403
        assert "他人" in resp.json()["msg"]

    def test_body_user_id_mismatch_is_forbidden(self, client, user_factory):
        owner = user_factory("owner")
        other = user_factory("other")
        resp = client.post("/api/v1/feedback", json={
            "user_id": other["user_id"], "rating": 2,
        }, headers=owner["headers"])
        assert resp.status_code == 403
        assert "他人" in resp.json()["msg"]

    def test_chat_session_owner_isolation(self, client, user_factory, make_session):
        owner = user_factory("sowner")
        intruder = user_factory("intruder")
        session_id = make_session(owner)

        resp = client.get(f"/api/v1/chat/{session_id}",
                          headers=intruder["headers"])
        assert resp.status_code == 403


class TestRegisterLogin:
    def test_register_then_login_roundtrip(self, client, user_factory):
        info = user_factory("login")
        resp = client.post("/api/v1/user/login", json={
            "username": info["nickname"], "password": "secret123",
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0
        assert body["data"]["is_new"] is False
        assert body["data"]["user"]["user_id"] == info["user_id"]
        assert body["data"]["stats"]["clothing"] == 0

        # 登录换发的新 token 同样能访问受保护接口
        headers = {"Authorization": f"Bearer {body['data']['token']}"}
        profile = client.get("/api/v1/user/profile",
                             params={"user_id": info["user_id"]},
                             headers=headers)
        assert profile.status_code == 200

    def test_duplicate_username_is_conflict(self, client):
        payload = {"nickname": "dup_user_x", "username": "dup_user_x",
                   "password": "secret123"}
        first = client.post("/api/v1/user/register", json=payload)
        assert first.status_code == 200
        second = client.post("/api/v1/user/register", json=payload)
        assert second.status_code == 409

    def test_wrong_password_is_unauthorized(self, client, user_factory):
        info = user_factory("wrongpass")
        resp = client.post("/api/v1/user/login", json={
            "username": info["nickname"], "password": "not-the-password",
        })
        assert resp.status_code == 401


class TestClothingCrud:
    ITEM = {
        "name": "白色棉衬衫", "category": "上衣", "sub_category": "衬衫",
        "color": "白", "season": "四季", "fabric": "棉", "style": "简约",
        "fit_snug": "合身", "fit_silhouette": "直筒",
        "warmth_level": 2, "formality_level": 4,
    }

    def test_create_list_get_update_delete(self, client, user):
        created = client.post(f"/api/v1/clothing?user_id={user['user_id']}",
                              json=self.ITEM, headers=user["headers"])
        assert created.status_code == 200
        item = created.json()["data"]
        item_id = item["item_id"]
        assert item["category"] == "上衣"

        listed = client.get("/api/v1/clothing",
                            params={"user_id": user["user_id"]},
                            headers=user["headers"])
        assert listed.json()["data"]["total"] == 1
        assert listed.json()["data"]["items"][0]["item_id"] == item_id

        detail = client.get(f"/api/v1/clothing/{item_id}",
                            headers=user["headers"])
        assert detail.status_code == 200
        assert detail.json()["data"]["name"] == "白色棉衬衫"

        updated = client.put(f"/api/v1/clothing/{item_id}",
                             json={"name": "白色棉质衬衫"},
                             headers=user["headers"])
        assert updated.status_code == 200
        assert updated.json()["data"]["name"] == "白色棉质衬衫"

        deleted = client.delete(f"/api/v1/clothing/{item_id}",
                                headers=user["headers"])
        assert deleted.status_code == 200
        assert deleted.json()["data"]["deleted"] is True

        gone = client.get(f"/api/v1/clothing/{item_id}",
                          headers=user["headers"])
        assert gone.status_code == 404

    def test_unknown_category_is_rejected(self, client, user):
        bad = {**self.ITEM, "category": "上装"}
        resp = client.post(f"/api/v1/clothing?user_id={user['user_id']}",
                           json=bad, headers=user["headers"])
        assert resp.status_code == 422
        assert "可选" in resp.json()["detail"]


class TestUpload:
    def test_unsupported_extension_is_rejected(self, client, user):
        resp = client.post(
            "/api/v1/upload/image",
            files={"file": ("notes.txt", b"hello", "text/plain")},
            headers=user["headers"],
        )
        assert resp.status_code == 400
        assert "格式" in resp.json()["detail"]

    def test_png_upload_is_served_from_static_mount(self, client, user):
        resp = client.post(
            "/api/v1/upload/image",
            files={"file": ("look.png", PNG_1PX, "image/png")},
            headers=user["headers"],
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["image_url"].startswith("/uploads/")
        assert data["size"] == len(PNG_1PX)

        # /uploads 前缀是公开静态资源，前端可直接 <img> 引用
        static = client.get(data["image_url"])
        assert static.status_code == 200
        assert static.content == PNG_1PX


class TestFeedbackLoop:
    def test_feedback_updates_preferences_then_undo_restores(self, client, user):
        submitted = client.post("/api/v1/feedback", json={
            "user_id": user["user_id"],
            "rating": 0,
            "tags": ["颜色不喜欢"],
            "comment": "面料有点扎人，还起球",
        }, headers=user["headers"])
        assert submitted.status_code == 200
        data = submitted.json()["data"]
        # 手工标签 + 文本自动解析标签合并
        assert data["evidence"]["manual_tags"] == ["颜色不喜欢"]
        assert data["evidence"]["auto_tags"] == ["面料不舒服"]
        assert data["preferences"]["color"] == 3
        assert data["preferences"]["fabric"] == 3
        record_id = data["record_id"]

        history = client.get("/api/v1/feedback/history",
                             params={"user_id": user["user_id"]},
                             headers=user["headers"])
        assert history.status_code == 200
        assert len(history.json()["data"]["items"]) == 1

        undone = client.post(f"/api/v1/feedback/{record_id}/undo",
                             params={"user_id": user["user_id"]},
                             headers=user["headers"])
        assert undone.status_code == 200
        assert undone.json()["data"]["preferences"]["color"] == 5
        assert undone.json()["data"]["preferences"]["fabric"] == 5


class TestPurchaseEvaluate:
    def test_evaluate_returns_decision_contract(self, client, wardrobe_user):
        payload = {
            "user_id": wardrobe_user["user"]["user_id"],
            "target_item": {
                "name": "白色棉衬衫", "category": "上衣", "sub_category": "衬衫",
                "color": "白", "fabric": "棉", "style": "简约",
                "warmth_level": 2, "formality_level": 4,
            },
            "season": "四季",
            "temperature": 18,
        }
        resp = client.post("/api/v1/purchase/evaluate", json=payload,
                           headers=wardrobe_user["user"]["headers"])
        assert resp.status_code == 200
        data = resp.json()["data"]["result"]

        assert data["wardrobe_goal"] == "balanced"
        assert data["suggestion_level"] in {"建议购买", "谨慎购买", "可购买但非刚需", "不建议购买"}
        assert data["duplicate_level"] in {"高度重复", "部分重复", "可新增"}
        # 白衬衫与衣橱中的白衬衫高度重复 -> R2 不建议购买
        assert data["purchase_value"]["level"] == "不建议购买"
        assert data["purchase_value"]["reasons"]
        assert data["purchase_value"]["reasons"][0]["rule_id"] == "R2"
        assert data["best_matches"]
        assert data["best_matches"][0]["includes_target"] is True
        assert data["rules_basis"]["duplicate"]
