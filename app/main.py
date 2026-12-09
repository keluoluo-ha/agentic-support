from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.auth import assert_auth_enabled_for_production, auth_status, build_middleware
from app.controller.manus_controller import router
from app.controller.file_controller import router as file_router
from app.controller.metrics_controller import router as metrics_router
from app.db.session import create_tables

app = FastAPI(title="AI 客服助手")


@app.on_event("startup")
def startup() -> None:
    # 阶段 10.1：生产环境禁止关闭鉴权。
    # 这条检查放在启动时 —— 配置错了要**启动就失败**，
    # 而不是等到第一个请求进来才发现。
    assert_auth_enabled_for_production()
    create_tables()


@app.get("/health")
def health() -> dict:
    """健康检查（不要求鉴权）。"""
    return {"status": "ok", "auth": auth_status()}


app.add_middleware(
  CORSMiddleware,
  allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
  allow_credentials=True,
  allow_methods=["*"],
  allow_headers=["*"],
)

# 阶段 10.1：鉴权中间件。
#
# 顺序很关键 —— 鉴权中间件要**在 CORS 之后**挂载，
# 这样 401 响应也会带上 CORS 头，前端才能读到错误信息。
# FastAPI 的中间件是**后注册先执行**的，所以这里放在 CORS 之后是对的。
build_middleware(app)

app.include_router(router,prefix="/api")
app.include_router(file_router, prefix="/api")
# 阶段 10.4：指标接口（管理端）
app.include_router(metrics_router, prefix="/api")
