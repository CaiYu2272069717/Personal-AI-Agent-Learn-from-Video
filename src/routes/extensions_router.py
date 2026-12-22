"""扩展能力 API 路由：MCP + Skill 状态查询与管理"""

import os
from fastapi import APIRouter, Request
from pydantic import BaseModel
from typing import Optional

from ..config import get_config, save_config, reload_config, BASE_DIR

router = APIRouter(prefix="/extensions", tags=["extensions"])


@router.get("")
async def get_extensions_status(request: Request):
    """
    获取 MCP 服务器和 Skill 的完整状态信息
    """
    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    skill_manager = getattr(request.app.state, "skill_manager", None)
    config = get_config()

    # MCP 服务器状态
    mcp_servers = []
    if mcp_manager:
        for name in mcp_manager.connected_servers:
            conn = mcp_manager._connections.get(name)
            tools_count = len(conn.tools) if conn else 0
            mcp_servers.append({
                "name": name,
                "status": "connected",
                "tools_count": tools_count,
                "tools": [t.name for t in conn.tools] if conn else [],
            })

    # Skill 状态
    skills_list = []
    if skill_manager:
        for skill in skill_manager.list_skills():
            skills_list.append({
                "name": skill.name,
                "display_name": skill.display_name,
                "description": skill.description,
                "triggers": skill.triggers,
                "tools_count": len(skill.tools),
                "tools": [t.get("function", {}).get("name", "") for t in skill.tools],
                "path": skill.path,
            })

    # Skill 目录配置
    primary_dir = config.skill.skills_dir or str(BASE_DIR / "skills")
    extra_dirs = config.skill.extra_dirs or []

    providers_brief = [
        {"id": p.get("id", ""), "name": p.get("name") or p.get("id", ""), "models": p.get("models") or []}
        for p in (config.providers or [])
        if isinstance(p, dict) and p.get("id")
    ]
    readonly_tools = [
        "search_knowledge", "get_item", "web_search", "web_fetch",
        "read_file", "list_dir", "glob_files", "run_python_sandbox", "ocr_image",
    ]
    return {
        "mcp": {
            "enabled": config.mcp.enabled,
            "servers": mcp_servers,
        },
        "skill": {
            "enabled": config.skill.enabled,
            "auto_match": config.skill.auto_match,
            "primary_dir": primary_dir,
            "extra_dirs": extra_dirs,
            "skills": skills_list,
        },
        "subagents": {
            "items": list(config.subagents or []),
            "providers": providers_brief,
            "available_tools": readonly_tools,
        },
    }


@router.post("/mcp/reload")
async def reload_mcp(request: Request):
    """按 mcp_config.json 重连全部 MCP 服务器，用于热加载。"""
    mcp_manager = getattr(request.app.state, "mcp_manager", None)
    if not mcp_manager:
        return {"error": "MCP 管理器未初始化"}
    config = get_config()
    config_path = config.mcp.config_path or str(BASE_DIR / "mcp_config.json")
    connected = await mcp_manager.reload_from_config(config_path)
    if connected > 0:
        from .agent_router import get_agent
        agent = get_agent()
        agent.tool_registry.set_mcp_manager(mcp_manager)
    return {"status": "ok", "connected": connected, "servers": mcp_manager.connected_servers}

@router.get("/skills")
async def list_skills_brief(request: Request):
    """
    获取 Skill 列表（轻量版，用于聊天框斜杠命令菜单）
    """
    skill_manager = getattr(request.app.state, "skill_manager", None)
    if not skill_manager:
        return []

    result = []
    for skill in skill_manager.list_skills():
        result.append({
            "name": skill.name,
            "display_name": skill.display_name,
            "description": skill.description,
            "triggers": skill.triggers,
        })
    return result


class AddSkillDirRequest(BaseModel):
    path: str


@router.post("/skill-dirs")
async def add_skill_dir(req: AddSkillDirRequest, request: Request):
    """
    添加一个额外的 Skill 目录
    """
    dir_path = req.path.strip()
    if not dir_path:
        return {"error": "目录路径不能为空"}

    # 验证目录存在
    if not os.path.isdir(dir_path):
        return {"error": f"目录不存在: {dir_path}"}

    config = get_config()

    # 去重
    if dir_path in config.skill.extra_dirs:
        return {"error": "该目录已添加"}

    config.skill.extra_dirs.append(dir_path)
    save_config(config)

    # 热加载：立即从新目录加载 Skill
    skill_manager = getattr(request.app.state, "skill_manager", None)
    loaded = 0
    if skill_manager:
        loaded = skill_manager.load_from_directory(dir_path)
        # 刷新 ToolRegistry
        from .agent_router import get_agent
        agent = get_agent()
        agent.tool_registry.set_skill_manager(skill_manager)

    return {
        "status": "ok",
        "path": dir_path,
        "loaded_skills": loaded,
    }


class RemoveSkillDirRequest(BaseModel):
    path: str


@router.delete("/skill-dirs")
async def remove_skill_dir(req: RemoveSkillDirRequest):
    """
    移除一个额外的 Skill 目录（不删除实际文件，重启后不再加载）
    """
    dir_path = req.path.strip()
    config = get_config()

    if dir_path not in config.skill.extra_dirs:
        return {"error": "该目录不在列表中"}

    config.skill.extra_dirs.remove(dir_path)
    save_config(config)

    return {
        "status": "ok",
        "message": f"已移除目录 {dir_path}，重启后对应 Skill 将不再加载",
    }


class ImportRepoRequest(BaseModel):
    repo_url: str
    custom_name: Optional[str] = None


def _classify_cloned_repo(repo_dir: str) -> dict:
    """识别克隆仓库的扩展类型：skill / mcp / plugin_convert / unknown。"""
    import json as _json
    from pathlib import Path

    root = Path(repo_dir)
    # 1. 检测 Skill 包（根目录 SKILL.md、skills/*/SKILL.md 或 .agents/skills/*/SKILL.md）
    skill_dirs = []
    if (root / "SKILL.md").is_file():
        skill_dirs.append(root)
    for sub in ("skills", ".agents/skills"):
        base = root / sub
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    skill_dirs.append(child)
    if skill_dirs:
        return {"kind": "skill", "skill_dirs": [str(p) for p in skill_dirs]}

    # 2. 检测 MCP Server（package.json 含 @modelcontextprotocol/sdk 或 pyproject.toml 含 mcp/fastmcp）
    pkg_json = root / "package.json"
    pkg_text = pkg_json.read_text(encoding="utf-8", errors="replace") if pkg_json.is_file() else ""
    pyproj = root / "pyproject.toml"
    py_text = pyproj.read_text(encoding="utf-8", errors="replace") if pyproj.is_file() else ""

    if "@modelcontextprotocol/sdk" in pkg_text or "fastmcp" in py_text.lower() or '"mcp"' in py_text.lower() or "'mcp'" in py_text.lower():
        pkg_name = ""
        if pkg_text:
            try:
                pkg_name = _json.loads(pkg_text).get("name", "")
            except Exception:
                pass
        return {"kind": "mcp", "package_name": pkg_name}

    # 3. 检测 DSH / OpenCode 第三方插件
    if (
        "@deepseek-ai/cordis" in pkg_text
        or "dsh.bundle" in pkg_text
        or (root / ".opencode" / "plugins").is_dir()
        or (root / "cordis.yml").is_file()
    ):
        return {"kind": "plugin_convert"}

    return {"kind": "unknown"}


@router.post("/import-repo")
async def import_from_github_repo(req: ImportRepoRequest, request: Request):
    """从 GitHub 仓库链接一键导入 Skill，或拉取 MCP/DSH/OpenCode 插件交由转化助手处理。"""
    import asyncio
    import re
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path
    from ..config import WORKSPACE_DIR

    repo_url = (req.repo_url or "").strip()
    if not re.match(r"^(https?://|git@)\S+$", repo_url):
        return {"error": "请输入有效的 Git 仓库链接（如 https://github.com/owner/repo）"}

    repo_slug = re.sub(r"\.git$", "", repo_url.rstrip("/").rsplit("/", 1)[-1])
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", (req.custom_name or repo_slug or "imported")).strip("-") or "imported"

    tmp_dir = Path(tempfile.mkdtemp(prefix="lfv_import_"))
    clone_dir = tmp_dir / safe_name

    def _clone():
        return subprocess.run(
            ["git", "clone", "--depth", "1", repo_url, str(clone_dir)],
            capture_output=True,
            timeout=90,
        )

    try:
        proc = await asyncio.to_thread(_clone)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
            return {"error": f"克隆仓库失败: {err or '请检查网络与仓库地址'}"}

        info = _classify_cloned_repo(str(clone_dir))
        kind = info["kind"]

        if kind == "skill":
            config = get_config()
            skills_root = Path(config.skill.skills_dir or (BASE_DIR / "skills"))
            skills_root.mkdir(parents=True, exist_ok=True)
            installed = []
            for src_str in info["skill_dirs"]:
                src = Path(src_str)
                dest_name = safe_name if src == clone_dir else src.name
                dest = skills_root / dest_name
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git"))
                installed.append(dest_name)

            skill_manager = getattr(request.app.state, "skill_manager", None)
            if skill_manager:
                skill_manager.load_from_directory(str(skills_root))
                from .agent_router import get_agent
                get_agent().tool_registry.set_skill_manager(skill_manager)

            return {
                "status": "ok",
                "kind": "skill",
                "installed": installed,
                "message": f"已直接安装并热加载 {len(installed)} 个 Skill：{', '.join(installed)}",
            }

        # MCP 或 DSH/OpenCode 插件：保存到 workspace/imported_plugins/<safe_name> 交由 Agent 转化/接入
        dest_dir = WORKSPACE_DIR / "imported_plugins" / safe_name
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        shutil.copytree(clone_dir, dest_dir, ignore=shutil.ignore_patterns(".git"))

        rel_path = f"imported_plugins/{safe_name}"
        if kind == "mcp":
            prefill = f"请检查工作目录下的 MCP 仓库 {rel_path}，帮我分析启动方式并用 add_mcp_server 接入。"
            msg = f"识别为 MCP Server 仓库，已克隆到 workspace/{rel_path}，可交由 Agent 自动配置接入。"
        else:
            prefill = f"/plugin-converter 请分析工作目录下的第三方插件仓库 {rel_path}，评估兼容性并将可复用的工具逻辑转化为本项目的 Skill 或本地 MCP。"
            msg = f"识别为第三方插件仓库，已克隆到 workspace/{rel_path}，可一键交由「第三方插件转化助手」分析转化。"

        return {
            "status": "ok",
            "kind": kind,
            "workspace_path": rel_path,
            "prefill": prefill,
            "message": msg,
        }
    except subprocess.TimeoutExpired:
        return {"error": "克隆仓库超时（90s），请检查网络连接"}
    except Exception as exc:
        return {"error": f"导入失败: {exc}"}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class SubagentPayload(BaseModel):
    id: str = ""
    name: str
    description: str = ""
    system_prompt: str = ""
    provider_id: str = ""
    model: str = ""
    allowed_tools: list[str] = []
    max_rounds: int = 8
    enabled: bool = True


@router.post("/subagents")
async def upsert_subagent(req: SubagentPayload):
    """新建或更新一个自定义子智能体配置。"""
    import re
    from ..config import _normalize_subagents

    name = (req.name or "").strip()
    if not name:
        return {"error": "子智能体名称不能为空"}
    raw_id = (req.id or "").strip()
    if not raw_id:
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.lower()).strip("-")
        raw_id = slug or f"subagent-{os.urandom(3).hex()}"

    config = get_config()
    items = [dict(s) for s in (config.subagents or []) if isinstance(s, dict)]
    entry = {
        "id": raw_id,
        "name": name,
        "description": (req.description or "").strip(),
        "system_prompt": (req.system_prompt or "").strip(),
        "provider_id": (req.provider_id or "").strip(),
        "model": (req.model or "").strip(),
        "allowed_tools": list(req.allowed_tools or []),
        "max_rounds": max(1, min(int(req.max_rounds or 15), 50)),
        "enabled": bool(req.enabled),
    }
    replaced = False
    for idx, old in enumerate(items):
        if old.get("id") == raw_id:
            items[idx] = entry
            replaced = True
            break
    if not replaced:
        items.append(entry)

    config.subagents = _normalize_subagents(items)
    save_config(config)
    reload_config()
    return {"status": "ok", "subagent": entry}


@router.patch("/subagents/{subagent_id}")
async def toggle_subagent(subagent_id: str, payload: dict):
    """启用或禁用指定自定义子智能体。"""
    config = get_config()
    items = [dict(s) for s in (config.subagents or []) if isinstance(s, dict)]
    found = False
    for s in items:
        if s.get("id") == subagent_id:
            s["enabled"] = bool(payload.get("enabled", True))
            found = True
            break
    if not found:
        return {"error": f"未找到子智能体: {subagent_id}"}
    config.subagents = items
    save_config(config)
    reload_config()
    return {"status": "ok"}


@router.delete("/subagents/{subagent_id}")
async def delete_subagent(subagent_id: str):
    """删除指定自定义子智能体。"""
    config = get_config()
    before = len(config.subagents or [])
    config.subagents = [s for s in (config.subagents or []) if not (isinstance(s, dict) and s.get("id") == subagent_id)]
    if len(config.subagents) == before:
        return {"error": f"未找到子智能体: {subagent_id}"}
    save_config(config)
    reload_config()
    return {"status": "ok"}
