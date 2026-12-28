"""设置 API 路由"""

import time
import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from dataclasses import asdict
from urllib.parse import urlsplit, urlunsplit

from ..config import get_config, save_config, reload_config, AppConfig, _normalize_providers
from ..llm_client import normalize_api_type, normalize_base_url, normalize_custom_headers

router = APIRouter(prefix="/settings", tags=["settings"])


class FetchModelsRequest(BaseModel):
    base_url: str
    api_key: str
    api_type: str | None = None
    custom_headers: dict | str | None = None
    section: str | None = None
    provider_id: str | None = None


class SwitchAgentModelRequest(BaseModel):
    provider_id: str | None = None
    model: str


class UpdateContextWindowRequest(BaseModel):
    max_context_tokens: int


def _mask_secret(val: str) -> str:
    if not val:
        return ""
    return val[:4] + "****" + val[-4:] if len(val) > 8 else "****"


def _models_url(base_url: str, api_type: str = "openai-chat") -> str:
    """把接口地址归一化并自动补全 /v1 后生成模型列表地址。"""
    norm = normalize_base_url(base_url, api_type)
    if not norm:
        return ""
    return norm.rstrip('/') + '/models'


def _configured_connection(section: str | None, provider_id: str | None = None) -> tuple[str, str]:
    """读取指定配置区或供应商的原始地址与 Key，用于替换设置页中的脱敏值。"""
    config = get_config()
    if provider_id:
        for p in config.providers or []:
            if isinstance(p, dict) and p.get("id") == provider_id:
                return str(p.get("base_url") or ""), str(p.get("api_key") or "")
    connections = {
        'asr': (config.asr.base_url, config.asr.api_key),
        'llm': (config.llm.base_url, config.llm.api_key),
        'agent_llm': (config.agent_llm.base_url, config.agent_llm.api_key),
        'embedding': (config.embedding.base_url, config.embedding.api_key),
        'ocr': (config.ocr.vlm_base_url, config.ocr.vlm_api_key),
    }
    return connections.get(section or '', ('', ''))


@router.post("/models")
async def fetch_models(req: FetchModelsRequest):
    """从 OpenAI / Responses / Anthropic 兼容 API 获取可用模型列表（自动补全 /v1，支持自定义请求头）"""
    api_key = req.api_key
    protocol = normalize_api_type(req.api_type)
    if '****' in api_key:
        configured_url, api_key = _configured_connection(req.section, req.provider_id)
        if normalize_base_url(req.base_url, protocol) != normalize_base_url(configured_url, protocol):
            return {
                "models": [],
                "error": "Base URL 已修改，请重新填写对应的 API Key",
            }
    if not api_key:
        return {"models": [], "error": "请先配置 API Key"}

    url = _models_url(req.base_url, protocol)
    extra_headers = normalize_custom_headers(req.custom_headers)
    if protocol == "anthropic":
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            **extra_headers,
        }
    else:
        headers = {
            "Authorization": f"Bearer {api_key}",
            **extra_headers,
        }

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=headers)
            # 部分 Anthropic 中转站使用 Bearer 鉴权获取模型列表，自动回退尝试一次
            if resp.status_code in (401, 403) and protocol == "anthropic":
                resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}", **extra_headers})
            resp.raise_for_status()
            data = resp.json()
            raw_list = data.get('data', []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            models = [m['id'] for m in raw_list if isinstance(m, dict) and m.get('id')]
            models.sort()
            result = {"models": models, "resolved_url": normalize_base_url(req.base_url, protocol)}
            if req.provider_id:
                result["latency_ms"] = int((time.perf_counter() - t0) * 1000)
            return result
    except httpx.TimeoutException:
        return {"models": [], "error": "请求超时"}
    except httpx.HTTPStatusError as e:
        return {"models": [], "error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"models": [], "error": str(e)}


@router.post("/agent-model")
async def switch_agent_model(req: SwitchAgentModelRequest):
    """快捷切换主 Agent 的供应商与模型（供对话框底部内联切换器调用）。"""
    model_name = (req.model or "").strip()
    if not model_name:
        raise HTTPException(status_code=400, detail="模型名称不能为空")

    config = get_config()
    provider_name = ""

    if req.provider_id:
        matched = next(
            (p for p in (config.providers or []) if isinstance(p, dict) and p.get("id") == req.provider_id),
            None,
        )
        if matched is None:
            raise HTTPException(status_code=404, detail=f"未找到供应商: {req.provider_id}")
        config.agent_llm.provider_id = matched["id"]
        config.agent_llm.api_type = normalize_api_type(matched.get("api_type"))
        if matched.get("base_url"):
            config.agent_llm.base_url = matched["base_url"]
        if matched.get("api_key"):
            config.agent_llm.api_key = matched["api_key"]
        config.agent_llm.custom_headers = normalize_custom_headers(matched.get("custom_headers"))
        provider_name = matched.get("name") or matched["id"]
        vision_list = matched.get("vision_models") or []
        config.agent_llm.supports_vision = model_name in vision_list
    else:
        config.agent_llm.supports_vision = False

    config.agent_llm.model = model_name
    save_config(config)
    reload_config()
    return {
        "status": "ok",
        "provider_id": config.agent_llm.provider_id,
        "provider_name": provider_name,
        "api_type": config.agent_llm.api_type,
        "model": config.agent_llm.model,
        "supports_vision": config.agent_llm.supports_vision,
    }


@router.post("/context-window")
async def update_context_window(req: UpdateContextWindowRequest):
    """快捷调整 Agent 会话最大上下文长度（tokens）。"""
    val = max(16000, min(int(req.max_context_tokens or 64000), 1000000))
    config = get_config()
    config.agent_llm.max_context_tokens = val
    save_config(config)
    reload_config()
    return {"status": "ok", "max_context_tokens": val}


class UpdateWorkingDirRequest(BaseModel):
    working_dir: str = ""


@router.post("/working-dir")
async def update_working_dir(req: UpdateWorkingDirRequest):
    """快捷更新 Agent 工作目录（供对话框底部目录胶囊调用）。"""
    from pathlib import Path
    from ..config import get_agent_workdir

    raw = (req.working_dir or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            from ..config import BASE_DIR
            p = (BASE_DIR / p).resolve()
        if not p.exists() or not p.is_dir():
            raise HTTPException(status_code=400, detail=f"目录不存在: {raw}")

    config = get_config()
    config.agent_permission.working_dir = raw
    save_config(config)
    reload_config()
    resolved = get_agent_workdir()
    return {
        "status": "ok",
        "working_dir": config.agent_permission.working_dir,
        "resolved_dir": str(resolved),
        "label": resolved.name or str(resolved),
    }


@router.post("/browse-folder")
async def browse_folder():
    """弹出系统原生文件夹选择框，返回用户选中的本地绝对路径。"""
    import asyncio
    import os
    import subprocess
    from ..config import get_agent_workdir

    initial_dir = str(get_agent_workdir())

    def _pick_folder() -> str:
        # Windows 先开启 Per-Monitor HiDPI 感知，避免高分屏下系统弹窗发虚模糊
        if os.name == "nt":
            try:
                import ctypes
                try:
                    ctypes.windll.shcore.SetProcessDpiAwareness(2)
                except Exception:
                    ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

        # 优先使用 tkinter 原生目录选择框（Win10/11 下直接调用高清现代「选择文件夹」对话框，无多余文件名栏与旧图标）
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            selected = filedialog.askdirectory(
                title="选择 Agent 工作目录",
                initialdir=initial_dir if os.path.isdir(initial_dir) else None,
            )
            root.destroy()
            return (selected or "").strip()
        except Exception:
            pass

        # 兜底：PowerShell 高清原生对话框（启用 DPI 感知并隐藏默认 WinForms 图标）
        if os.name == "nt":
            safe_dir = initial_dir.replace("'", "''")
            ps_script = (
                "Add-Type -TypeDefinition 'using System.Runtime.InteropServices; "
                "public class DpiFix { [DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware(); }'; "
                "[DpiFix]::SetProcessDPIAware() | Out-Null; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "[System.Windows.Forms.Application]::EnableVisualStyles(); "
                "$owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true; $owner.ShowIcon = $false; "
                "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$f.Description = '选择 Agent 工作目录'; "
                f"if (Test-Path '{safe_dir}') {{ $f.SelectedPath = '{safe_dir}' }}; "
                "if ($f.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.SelectedPath }; "
                "$owner.Dispose()"
            )
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                return (proc.stdout or "").strip()
            except Exception:
                return ""
        return ""

    selected_path = await asyncio.to_thread(_pick_folder)
    if not selected_path:
        return {"status": "cancelled", "path": ""}
    return {"status": "ok", "path": selected_path}


@router.get("")
async def get_settings():
    """获取当前配置（隐藏 API Key 与 Cookie 中间部分）"""
    config = get_config()
    data = asdict(config)
    # 掩码 API Key
    for section in ["asr", "llm", "agent_llm", "embedding", "ocr", "web_search"]:
        if section in data:
            for key in list(data[section].keys()):
                if "key" in key.lower() and data[section][key]:
                    data[section][key] = _mask_secret(data[section][key])
    if isinstance(data.get("bilibili"), dict) and data["bilibili"].get("cookie"):
        data["bilibili"]["cookie"] = _mask_secret(data["bilibili"]["cookie"])
    # 掩码多供应商列表的 API Key
    masked_providers = []
    for p in data.get("providers") or []:
        if not isinstance(p, dict):
            continue
        item = dict(p)
        if item.get("api_key"):
            item["api_key"] = _mask_secret(item["api_key"])
        masked_providers.append(item)
    data["providers"] = masked_providers
    return data


@router.put("")
async def update_settings(payload: dict):
    """更新配置"""
    config = get_config()
    current = asdict(config)

    # 检测完全访问开关是否由关变开
    old_full_access = current.get("agent_permission", {}).get("full_access", False)
    new_full_access = old_full_access
    if isinstance(payload.get("agent_permission"), dict):
        new_full_access = payload["agent_permission"].get("full_access", old_full_access)

    # 深度合并
    for section, values in payload.items():
        if section == "providers" and isinstance(values, list):
            existing_map = {
                p.get("id"): p
                for p in (current.get("providers") or [])
                if isinstance(p, dict) and p.get("id")
            }
            merged_providers = []
            for item in values:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("id", "")).strip()
                if not pid:
                    continue
                new_item = dict(item)
                # 保留脱敏未改动的 api_key
                if "****" in str(new_item.get("api_key", "")) and pid in existing_map:
                    new_item["api_key"] = existing_map[pid].get("api_key", "")
                merged_providers.append(new_item)
            current["providers"] = _normalize_providers(merged_providers)
            continue

        if isinstance(values, dict) and section in current:
            for k, v in values.items():
                if k in current[section]:
                    # 跳过掩码值
                    if ("key" in k.lower() or k == "cookie") and "****" in str(v):
                        continue
                    if k == "custom_headers":
                        v = normalize_custom_headers(v)
                    elif k == "api_type":
                        v = normalize_api_type(v)
                    elif k == "max_context_tokens":
                        v = max(16000, min(int(v or 64000), 1000000))
                    current[section][k] = v
        elif section in current:
            current[section] = values

    # 重建并保存
    from ..config import (
        ASRConfig, LLMConfig, AgentLLMConfig, EmbeddingConfig, OCRConfig,
        WebSearchConfig, PipelineConfig, AgentPermissionConfig, MCPConfig, SkillConfig,
        BilibiliConfig, _normalize_subagents,
    )
    new_config = AppConfig(
        asr=ASRConfig(**current["asr"]),
        llm=LLMConfig(**current["llm"]),
        agent_llm=AgentLLMConfig(**current["agent_llm"]),
        embedding=EmbeddingConfig(**current["embedding"]),
        ocr=OCRConfig(**current["ocr"]),
        web_search=WebSearchConfig(**current["web_search"]),
        pipeline=PipelineConfig(**current["pipeline"]),
        agent_permission=AgentPermissionConfig(**current["agent_permission"]),
        # 保留 mcp/skill/subagents 等段，避免保存设置时被重置。
        mcp=MCPConfig(**current.get("mcp", {})),
        skill=SkillConfig(**current.get("skill", {})),
        bilibili=BilibiliConfig(**current.get("bilibili", {})),
        providers=_normalize_providers(current.get("providers", [])),
        subagents=_normalize_subagents(current.get("subagents", [])),
        host=current["host"],
        port=current["port"],
    )
    save_config(new_config)
    reload_config()

    # 若用户刚刚开启完全访问，自动批准当前所有待确认的工具请求
    if not old_full_access and new_full_access:
        from .agent_router import get_agent
        get_agent().auto_approve_all_pending()

    return {"status": "ok"}
