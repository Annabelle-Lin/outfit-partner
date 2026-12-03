# -*- coding: utf-8 -*-
"""穿搭 Agent 后端入口。

- 挂载全部 API 路由（统一前缀 /api/v1）
- 启动时加载规则库 JSON（失败直接退出，让问题在启动期暴露）
- /health 健康检查，给部署（S5）做存活探测
- 挂载前端静态页面（frontend/），实现前后端一体化调试
"""
import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.agent.engine import RecommendEngine, rule_repo
from app.agent.kb import KnowledgeIndex
from app.api import chat, clothing, fashion, feedback, purchase, upload, user, weather
from app.db import init_db
from app.security import AuthMiddleware

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动：加载规则库 + 初始化数据库表 + 加载知识库 BM25 索引
    rule_repo.load()
    init_db()
    app.state.engine = RecommendEngine(rule_repo)
    app.state.kb = KnowledgeIndex().load()
    # 常驻城市天气：启动即预热一轮，之后每 30 分钟刷新。
    # 后台任务不阻塞服务就绪；关闭时取消，避免进程退出时还在跑外部请求。
    prefetch_task = asyncio.create_task(weather.prefetch_loop())
    # 首页推荐缓存预热：默认关闭。Core Bucketing 后冷启动仅 2.75s，生产多用户
    # 预热单个演示账号意义不大；演示环境显式设 WARDROBE_WARM_CACHE=1 再开启。
    # 失败静默，不影响主链路。
    warm_task = None
    if os.environ.get("WARDROBE_WARM_CACHE", "0") == "1":
        warm_task = asyncio.create_task(_warm_recommend_cache())
    yield
    prefetch_task.cancel()
    if warm_task is not None:
        warm_task.cancel()


async def _warm_recommend_cache() -> None:
    """后台预热共享推荐缓存；先给天气 2s 预热窗口，再在线程池里跑引擎。"""
    await asyncio.sleep(2)
    try:
        await asyncio.to_thread(chat.warm_home_cache)
    except Exception:
        pass


app = FastAPI(
    title="对话式穿搭推理 Agent",
    version="0.1.0",
    description="盘活已有衣橱的穿搭推理服务（课程项目 · S1 后端）",
    lifespan=lifespan,
)

# 登录校验：保护 /api/v1 下的业务接口（register/login/weather 等白名单除外）。
# 先加入，后加入的 CORS 位于更外层，保证预检请求与错误响应都带跨域头。
app.add_middleware(AuthMiddleware)

# 开发期允许跨域：前端可能用 file:// 直接打开或跑在别的端口
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# HTML 一律不缓存：前端是单文件 index.html，没有构建链和版本化文件名。
# 浏览器若用旧 ETag 命中缓存，会继续跑修好前的 JS（典型症状：天气卡空白），
# 用户硬刷新前看不到任何修复。静态图片等资源仍保留正常缓存。
@app.middleware("http")
async def _no_cache_html(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith((".html", ".htm")):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response

app.include_router(user.router, prefix="/api/v1/user", tags=["用户模块"])
app.include_router(clothing.router, prefix="/api/v1/clothing", tags=["衣物模块"])
app.include_router(weather.router, prefix="/api/v1/weather", tags=["天气模块"])
app.include_router(chat.router, prefix="/api/v1/chat", tags=["对话 Agent（核心）"])
app.include_router(feedback.router, prefix="/api/v1/feedback", tags=["反馈模块"])
app.include_router(purchase.router, prefix="/api/v1/purchase", tags=["购前评估模块"])
app.include_router(upload.router, prefix="/api/v1/upload", tags=["图片上传"])
app.include_router(fashion.router, prefix="/api/v1/fashion", tags=["时尚资讯模块"])


@app.get("/health", tags=["运维"])
def health(request: Request):
    """存活探测：同时返回规则库与知识库加载状态。"""
    kb = getattr(request.app.state, "kb", None)
    kb_stats = kb.stats() if kb else {"docs": 0, "chunks": 0, "ready": False}
    return {
        "status": "ok",
        "rules_loaded": {
            "filter_rules": len(rule_repo.filter_rules),
            "score_rules": len(rule_repo.score_rules),
            "body_shapes": len(rule_repo.body_rules),
        },
        "knowledge_base": kb_stats,
    }


# 上传图片目录：前端 <img src="/uploads/xxx.jpg"> 直接访问
UPLOAD_DIR = BASE_DIR / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

# 前端静态页面：必须放在所有 API 路由之后，避免覆盖 /api 前缀
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
