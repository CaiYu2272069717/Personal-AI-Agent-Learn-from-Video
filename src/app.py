"""FastAPI 应用工厂"""

import asyncio
from contextlib import asynccontextmanager

import logging

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from .config import BASE_DIR, BUNDLE_DIR

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动管线 worker + MCP 连接 + Skill 加载"""
    from .pipeline import get_pipeline
    from .config import get_config, BASE_DIR
    from .agent.mcp_client import MCPManager
    from .agent.skill_loader import SkillManager

    config = get_config()
    pipeline = get_pipeline()
    worker_task = asyncio.create_task(pipeline.start_worker())

    # 初始化 MCP
    mcp_manager = MCPManager()
    if config.mcp.enabled:
        mcp_config_path = config.mcp.config_path or str(BASE_DIR / "mcp_config.json")
        await mcp_manager.load_from_config(mcp_config_path)

    # 初始化 Skill（支持多目录）
    skill_manager = SkillManager()
    if config.skill.enabled:
        skills_dir = config.skill.skills_dir or str(BASE_DIR / "skills")
        skill_manager.load_from_directory(skills_dir)
        # 加载额外目录
        for extra_dir in config.skill.extra_dirs:
            if extra_dir:
                skill_manager.load_from_directory(extra_dir)

    # 注入到 Agent
    from .routes.agent_router import get_agent
    agent = get_agent()
    # 无论当前是否有已连接的服务器，都注入管理器；
    # 否则 add_mcp_server 热添加时找不到管理器。
    agent.tool_registry.set_mcp_manager(mcp_manager)
    if skill_manager.list_skills():
        agent.tool_registry.set_skill_manager(skill_manager)
        agent.set_skill_manager(skill_manager)

    # 存到 app.state 供其他地方访问
    app.state.mcp_manager = mcp_manager
    app.state.skill_manager = skill_manager

    yield

    # 清理
    from .agent.run_manager import get_run_manager
    await get_run_manager(agent).shutdown()
    await mcp_manager.shutdown()
    await pipeline.stop()
    worker_task.cancel()


def create_app() -> FastAPI:
    """创建并配置 FastAPI 应用"""
    app = FastAPI(
        title="拾零 · Shiling",
        description="拾零 — 本地优先的个人 AI 助手与视频知识库",
        version="0.4.0",
        lifespan=lifespan,
    )

    # 静态文件（打包态优先读取内置资源目录）
    static_dir = BUNDLE_DIR / "static"
    if not static_dir.exists():
        static_dir = BASE_DIR / "static"
        static_dir.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # 注册路由
    from .routes import (
        agent_router,
        evaluation_router,
        extensions_router,
        knowledge_router,
        pages_router,
        pipeline_router,
        settings_router,
        tools_router,
    )
    app.include_router(pages_router.router)
    app.include_router(pipeline_router.router, prefix="/api")
    app.include_router(knowledge_router.router, prefix="/api")
    app.include_router(agent_router.router, prefix="/api")
    app.include_router(agent_router.stream_router, prefix="/api")  # /api/chat/stream 直连流式
    app.include_router(settings_router.router, prefix="/api")
    app.include_router(tools_router.router, prefix="/api")
    app.include_router(evaluation_router.router, prefix="/api")
    app.include_router(extensions_router.router, prefix="/api")

    # 未捕获异常默认由 Starlette 返回纯文本 "Internal Server Error"，前端 res.json()
    # 会抛 "Unexpected token 'I'"，把真实原因彻底吞掉。统一改为 JSON 响应。
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request, exc: Exception):
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": f"服务器内部错误: {type(exc).__name__}: {exc}"},
        )

    return app
