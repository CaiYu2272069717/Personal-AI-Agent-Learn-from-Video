"""统一配置管理：四组独立 API 配置 + 系统参数

配置优先级：config.local.json > 环境变量 > 默认值
"""

import json
import os
import sys
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional

# 区分 PyInstaller 打包态与源码开发态：
# - BUNDLE_DIR：只读内置资源目录（templates / static / 默认 prompts & skills）
# - BASE_DIR：用户可写根目录（config.local.json / data / library / workspace 等，打包后位于 exe 同级目录）
IS_FROZEN = bool(getattr(sys, "frozen", False))
if IS_FROZEN:
    BASE_DIR = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR)).resolve()
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    BUNDLE_DIR = BASE_DIR

DATA_DIR = BASE_DIR / "data"
WORKDIR = BASE_DIR / "workdir"
LIBRARY_DIR = BASE_DIR / "library"
PROMPTS_DIR = BASE_DIR / "prompts"
WORKSPACE_DIR = BASE_DIR / "workspace"
CONVERSATIONS_DIR = BASE_DIR / "conversations"
CONFIG_FILE = BASE_DIR / "config.local.json"


@dataclass
class ASRConfig:
    """ASR 语音识别配置"""
    base_url: str = "https://api.siliconflow.cn/v1/audio/transcriptions"
    api_key: str = ""
    model: str = "FunAudioLLM/SenseVoiceSmall"
    concurrent: int = 2


@dataclass
class ProviderConfig:
    """可复用的 LLM 供应商配置（参考 ZCode 多供应商切换台）"""
    id: str = ""
    name: str = ""
    api_type: str = "openai-chat"  # openai-chat / openai-responses / anthropic
    base_url: str = ""
    api_key: str = ""
    custom_headers: dict = field(default_factory=dict)
    models: list = field(default_factory=list)
    favorite_models: list = field(default_factory=list)
    vision_models: list = field(default_factory=list)
    enabled: bool = True


@dataclass
class SubagentConfig:
    """用户可自定义的子智能体配置（在扩展能力页面管理）"""
    id: str = ""
    name: str = ""
    description: str = ""
    system_prompt: str = ""
    provider_id: str = ""  # 留空则继承主 Agent 供应商
    model: str = ""        # 留空则继承主 Agent 模型
    allowed_tools: list = field(default_factory=list)  # 留空则允许全部只读安全工具
    max_rounds: int = 8
    enabled: bool = True


@dataclass
class LLMConfig:
    """LLM 总结配置"""
    api_type: str = "openai-chat"  # openai-chat / openai-responses / anthropic
    base_url: str = "https://api.siliconflow.cn/v1"
    api_key: str = ""
    custom_headers: dict = field(default_factory=dict)
    model: str = "deepseek-ai/DeepSeek-V3"
    provider_id: str = ""
    temperature: float = 0.3
    max_tokens: int = 4096


@dataclass
class AgentLLMConfig:
    """Agent LLM 配置（独立于总结 LLM）"""
    api_type: str = "openai-chat"  # openai-chat / openai-responses / anthropic
    base_url: str = "https://api.siliconflow.cn/v1"
    api_key: str = ""
    custom_headers: dict = field(default_factory=dict)
    model: str = "deepseek-ai/DeepSeek-V3"
    provider_id: str = ""
    temperature: float = 0.7
    max_tokens: int = 8192
    max_context_tokens: int = 64000
    supports_vision: bool = False
    supports_function_calling: bool = True
    max_tool_rounds: int = 100


@dataclass
class EmbeddingConfig:
    """嵌入模型配置"""
    base_url: str = "https://api.siliconflow.cn/v1"
    api_key: str = ""
    model: str = "BAAI/bge-m3"
    dimensions: int = 1024
    chunk_size: int = 500  # tokens per chunk
    chunk_overlap: int = 50


@dataclass
class OCRConfig:
    """OCR 配置"""
    backend: str = "vlm"  # "vlm" or "paddleocr"
    vlm_base_url: str = "https://api.siliconflow.cn/v1"
    vlm_api_key: str = ""
    vlm_model: str = "Qwen/Qwen2.5-VL-7B-Instruct"


@dataclass
class WebSearchConfig:
    """联网搜索配置"""
    backend: str = "tavily"  # "tavily" or "querit"
    tavily_api_key: str = ""
    querit_api_key: str = ""


@dataclass
class PipelineConfig:
    """流水线参数"""
    split_size_mb: int = 45  # 触发分割的文件大小阈值 MB
    split_duration_min: int = 55  # 触发分割的时长阈值（分钟）
    segment_duration_sec: int = 540  # 每段 9 分钟
    auto_delete_video: bool = True  # 全自动模式默认删除视频
    remember_delete_choice: bool = False


@dataclass
class AgentPermissionConfig:
    """Agent 权限配置"""
    full_access: bool = False  # 完全访问开关
    working_dir: str = ""  # Agent 工作目录（空=默认 workspace/）；相对路径以其为基准解析
    trusted_dirs: list = field(default_factory=list)
    command_blacklist: list = field(default_factory=lambda: [
        "rm -rf /",
        "format <drive>:",
        "Format-Volume",
        "Clear-Disk",
        "diskpart",
        "del /s /q <drive>:\\",
        "rd /s /q <drive>:\\",
        "Remove-Item -Recurse <drive>:\\",
        "reg delete HKLM",
        "bcdedit",
        "mkfs",
    ])
    command_timeout: int = 60  # 秒，超时转后台


@dataclass
class MCPConfig:
    """MCP 服务器配置"""
    enabled: bool = True
    config_path: str = ""  # 默认使用 BASE_DIR / "mcp_config.json"


@dataclass
class SkillConfig:
    """Skill 扩展配置"""
    enabled: bool = True
    skills_dir: str = ""  # 默认使用 BASE_DIR / "skills"
    extra_dirs: list = field(default_factory=list)  # 额外 Skill 目录（如其他 Agent 的 skills/）
    auto_match: bool = True  # 根据用户输入自动匹配 Skill


@dataclass
class BilibiliConfig:
    """B站解析与字幕提取配置（Cookie 可选，用于获取需要登录态的 AI/CC 字幕）"""
    cookie: str = ""
    prefer_subtitle: bool = True
    preferred_lang: str = "zh-CN"


@dataclass
class AppConfig:
    """应用总配置"""
    asr: ASRConfig = field(default_factory=ASRConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    agent_llm: AgentLLMConfig = field(default_factory=AgentLLMConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    ocr: OCRConfig = field(default_factory=OCRConfig)
    web_search: WebSearchConfig = field(default_factory=WebSearchConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    agent_permission: AgentPermissionConfig = field(default_factory=AgentPermissionConfig)
    mcp: MCPConfig = field(default_factory=MCPConfig)
    skill: SkillConfig = field(default_factory=SkillConfig)
    bilibili: BilibiliConfig = field(default_factory=BilibiliConfig)
    providers: list = field(default_factory=list)
    subagents: list = field(default_factory=list)
    host: str = "127.0.0.1"
    port: int = 18632


def _deep_update(base: dict, override: dict) -> dict:
    """递归合并字典"""
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v
    return base


def _load_from_file(path: Path) -> dict:
    """从 JSON 配置文件加载"""
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _load_from_env() -> dict:
    """从环境变量加载（仅 API Key 类敏感信息）"""
    env_map = {}
    if os.getenv("ASR_API_KEY"):
        env_map.setdefault("asr", {})["api_key"] = os.getenv("ASR_API_KEY")
    if os.getenv("LLM_API_KEY"):
        env_map.setdefault("llm", {})["api_key"] = os.getenv("LLM_API_KEY")
    if os.getenv("AGENT_LLM_API_KEY"):
        env_map.setdefault("agent_llm", {})["api_key"] = os.getenv("AGENT_LLM_API_KEY")
    if os.getenv("EMBEDDING_API_KEY"):
        env_map.setdefault("embedding", {})["api_key"] = os.getenv("EMBEDDING_API_KEY")
    if os.getenv("TAVILY_API_KEY"):
        env_map.setdefault("web_search", {})["tavily_api_key"] = os.getenv("TAVILY_API_KEY")
    if os.getenv("OCR_API_KEY"):
        env_map.setdefault("ocr", {})["vlm_api_key"] = os.getenv("OCR_API_KEY")
    if os.getenv("BILIBILI_COOKIE"):
        env_map.setdefault("bilibili", {})["cookie"] = os.getenv("BILIBILI_COOKIE")
    return env_map


def _normalize_providers(raw_providers: list) -> list:
    """规范化多供应商列表，容错缺失字段。"""
    normalized = []
    for item in raw_providers or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id", "")).strip()
        if not pid:
            continue
        from .llm_client import normalize_api_type, normalize_custom_headers
        cfg = ProviderConfig(
            id=pid,
            name=str(item.get("name") or pid).strip(),
            api_type=normalize_api_type(item.get("api_type")),
            base_url=str(item.get("base_url") or "").strip(),
            api_key=str(item.get("api_key") or "").strip(),
            custom_headers=normalize_custom_headers(item.get("custom_headers")),
            models=list(item.get("models") or []),
            favorite_models=list(item.get("favorite_models") or []),
            vision_models=[str(m).strip() for m in (item.get("vision_models") or []) if str(m).strip()],
            enabled=bool(item.get("enabled", True)),
        )
        normalized.append(asdict(cfg))
    return normalized


def _normalize_subagents(raw_subagents: list) -> list:
    """规范化自定义子智能体列表。"""
    normalized = []
    for item in raw_subagents or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id", "")).strip()
        if not sid:
            continue
        cfg = SubagentConfig(
            id=sid,
            name=str(item.get("name") or sid).strip(),
            description=str(item.get("description") or "").strip(),
            system_prompt=str(item.get("system_prompt") or "").strip(),
            provider_id=str(item.get("provider_id") or "").strip(),
            model=str(item.get("model") or "").strip(),
            allowed_tools=[str(t).strip() for t in (item.get("allowed_tools") or []) if str(t).strip()],
            max_rounds=max(1, min(int(item.get("max_rounds") or 15), 50)),
            enabled=bool(item.get("enabled", True)),
        )
        normalized.append(asdict(cfg))
    return normalized


def load_config() -> AppConfig:
    """加载完整配置（文件 > 环境变量 > 默认值）"""
    base = asdict(AppConfig())
    file_cfg = _load_from_file(CONFIG_FILE)
    env_cfg = _load_from_env()

    _deep_update(base, file_cfg)
    _deep_update(base, env_cfg)

    # 重建 dataclass
    return AppConfig(
        asr=ASRConfig(**base["asr"]),
        llm=LLMConfig(**base["llm"]),
        agent_llm=AgentLLMConfig(**base["agent_llm"]),
        embedding=EmbeddingConfig(**base["embedding"]),
        ocr=OCRConfig(**base["ocr"]),
        web_search=WebSearchConfig(**base["web_search"]),
        pipeline=PipelineConfig(**base["pipeline"]),
        agent_permission=AgentPermissionConfig(**base["agent_permission"]),
        mcp=MCPConfig(**base.get("mcp", {})),
        skill=SkillConfig(**base.get("skill", {})),
        bilibili=BilibiliConfig(**base.get("bilibili", {})),
        providers=_normalize_providers(base.get("providers", [])),
        subagents=_normalize_subagents(base.get("subagents", [])),
        host=base["host"],
        port=base["port"],
    )


def save_config(config: AppConfig) -> None:
    """保存配置到文件（不含默认值中未修改的环境变量）"""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(config)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# 全局单例
_config: Optional[AppConfig] = None


def get_config() -> AppConfig:
    """获取全局配置单例"""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def reload_config() -> AppConfig:
    """重新加载配置"""
    global _config
    _config = load_config()
    return _config


def get_agent_workdir() -> Path:
    """返回 Agent 当前工作目录。

    优先使用配置中的 agent_permission.working_dir；未设置或无效时回退到默认
    workspace/。相对路径以项目根目录解析。目录不存在会尝试创建。
    """
    raw = (get_config().agent_permission.working_dir or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = BASE_DIR / candidate
    else:
        candidate = WORKSPACE_DIR
    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError:
        return WORKSPACE_DIR
    return candidate.resolve(strict=False)


def resolve_agent_path(path: str) -> Path:
    """将 Agent 传入的路径解析为绝对路径。

    绝对路径原样返回；相对路径以 Agent 工作目录为基准，使“工作目录”设置真正生效。
    """
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate
    return (get_agent_workdir() / candidate).resolve(strict=False)


def resolve_existing_agent_path(path: str) -> Path:
    """为只读操作解析路径，工作目录未命中时回退到项目根。

    工作目录默认是 workspace/，而用户提到 `src/agent`、`tests` 这类路径时指的是项目根。
    只读工具在工作目录下找不到目标时再试项目根，能省掉几轮无效探路；写入类
    操作不走这条回退，避免新建文件落在意料之外的目录。
    """
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate
    primary = (get_agent_workdir() / candidate).resolve(strict=False)
    if primary.exists():
        return primary
    fallback = (BASE_DIR / candidate).resolve(strict=False)
    return fallback if fallback.exists() else primary
