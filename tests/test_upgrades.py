"""针对 2026-12-18 升级项的单元测试：
- MCP {file:...} 环境变量解析与协议版本
- Playwright / Windows-MCP 风险分级
- B站字幕选择与时间戳格式化
- 抖音图文 (note) OCR 管线闭环与 B站纯音频直下分支
- 多供应商模型池与快捷切换 Agent 模型
"""

from unittest.mock import AsyncMock, patch

import pytest


def test_mcp_resolve_env_file_reference(tmp_path):
    from src.agent.mcp_client import _resolve_env_value

    secret_file = tmp_path / "token.txt"
    secret_file.write_text("  my-secret-token-123 \n", encoding="utf-8")

    assert _resolve_env_value(f"{{file:{secret_file}}}") == "my-secret-token-123"
    assert _resolve_env_value("plain-value") == "plain-value"
    assert _resolve_env_value(f"{{file:{tmp_path / 'missing.txt'}}}") == ""


def test_mcp_risk_level_inference():
    from src.agent.permissions import PermissionManager

    assert PermissionManager.infer_mcp_risk_level("mcp__windows-mcp__Click-Tool") == "high"
    assert PermissionManager.infer_mcp_risk_level("mcp__windows-mcp__State-Tool") == "low"
    assert PermissionManager.infer_mcp_risk_level("mcp__playwright__browser_click") == "medium"
    assert PermissionManager.infer_mcp_risk_level("mcp__playwright__browser_snapshot") == "low"
    assert PermissionManager.infer_mcp_risk_level("mcp__playwright__browser_evaluate") == "high"
    assert PermissionManager.infer_mcp_risk_level("mcp__fetch__fetch") == "safe"


def test_bilibili_subtitle_helpers():
    from src.parsers.bilibili_parser import BilibiliParser, _format_timestamp

    assert _format_timestamp(65) == "01:05"
    assert _format_timestamp(3661) == "01:01:01"

    subs = [
        {"lan": "en-US", "subtitle_url": "/en.json"},
        {"lan": "ai-zh", "subtitle_url": "/zh.json"},
    ]
    picked = BilibiliParser._pick_subtitle(subs, "zh-CN")
    assert picked["lan"] == "ai-zh"


@pytest.mark.asyncio
async def test_pipeline_douyin_note_ocr_branch(tmp_path):
    from src.parsers.router import ParseResult
    from src.pipeline import Pipeline, Stage, TaskContext

    pipeline = Pipeline()
    ctx = TaskContext(task_id=101, work_dir=tmp_path)
    ctx.parse_result = ParseResult(
        source="douyin",
        source_id="123456",
        title="图文测试标题",
        content_type="note",
        image_urls=["img_1.jpg", "img_2.jpg"],
    )

    fake_img1 = ctx.task_dir / "images" / "image_01.jpg"
    fake_img2 = ctx.task_dir / "images" / "image_02.jpg"
    fake_img1.parent.mkdir(parents=True, exist_ok=True)
    fake_img1.write_bytes(b"img1")
    fake_img2.write_bytes(b"img2")

    with patch("src.media.downloader.download_images", AsyncMock(return_value=[fake_img1, fake_img2])), \
         patch("src.ocr.ocr_image", AsyncMock(side_effect=["第一张图文字", "第二张图文字"])):
        await pipeline._stage_download(ctx)

    assert "图文测试标题" in ctx.transcript
    assert "第一张图文字" in ctx.transcript
    assert "第二张图文字" in ctx.transcript
    assert ctx.entry_stage == Stage.SUMMARIZE
    assert (ctx.task_dir / "transcript.txt").exists()


@pytest.mark.asyncio
async def test_pipeline_bilibili_audio_only_branch(tmp_path):
    from src.parsers.router import ParseResult
    from src.pipeline import Pipeline, Stage, TaskContext

    pipeline = Pipeline()
    ctx = TaskContext(task_id=102, work_dir=tmp_path)
    ctx.parse_result = ParseResult(
        source="bilibili",
        source_id="BV1xx411c7mD",
        title="无字幕B站视频",
        url="http://test/video/BV1xx411c7mD",
        content_type="video",
        text_content="",
    )
    fake_audio = ctx.task_dir / "audio_16k.mp3"
    fake_audio.write_bytes(b"mp3")

    with patch("src.media.downloader.download_audio_only", AsyncMock(return_value=fake_audio)) as mock_dl:
        await pipeline._stage_download(ctx)

    mock_dl.assert_awaited_once()
    assert ctx.audio_path == fake_audio
    assert ctx.entry_stage == Stage.SPLIT_AUDIO


@pytest.mark.asyncio
async def test_settings_switch_agent_model_with_provider(tmp_path, monkeypatch):
    import src.config as cfg_mod
    from src.routes.settings_router import SwitchAgentModelRequest, switch_agent_model

    cfg_file = tmp_path / "config.local.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(cfg_mod, "_config", None)

    cfg = cfg_mod.load_config()
    cfg.providers = [{
        "id": "deepseek",
        "name": "DeepSeek",
        "base_url": "http://test/v1",
        "api_key": "sk-test-deepseek-key",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "favorite_models": ["deepseek-chat"],
        "enabled": True,
    }]
    cfg_mod.save_config(cfg)
    cfg_mod.reload_config()

    res = await switch_agent_model(SwitchAgentModelRequest(provider_id="deepseek", model="deepseek-reasoner"))
    assert res["status"] == "ok"
    assert res["model"] == "deepseek-reasoner"

    updated = cfg_mod.get_config()
    assert updated.agent_llm.provider_id == "deepseek"
    assert updated.agent_llm.base_url == "http://test/v1"
    assert updated.agent_llm.api_key == "sk-test-deepseek-key"
    assert updated.agent_llm.model == "deepseek-reasoner"


def test_cross_ecosystem_skill_loader(tmp_path):
    from src.agent.skill_loader import SkillManager

    # 1. 平铺式单文件 Skill（DeepSeek Harness 风格）
    (tmp_path / "quick-note.md").write_text(
        "---\n"
        "name: quick-note\n"
        "description: \"快速笔记整理\"\n"
        "keywords: [笔记, 整理]\n"
        "---\n"
        "将用户输入整理成结构化笔记。\n",
        encoding="utf-8",
    )

    # 2. 标准目录式 Skill + references/ 目录 + 多行 description
    skill_dir = tmp_path / "dsh-sample"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "references" / "guide.md").write_text("# Guide", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: dsh-sample\n"
        "description: >\n"
        "  跨生态兼容测试技能\n"
        "whenToUse: [兼容测试, 生态]\n"
        "---\n"
        "执行跨生态转换流程。\n",
        encoding="utf-8",
    )

    mgr = SkillManager()
    mgr.load_from_directory(str(tmp_path))

    s1 = mgr.get_skill("quick-note")
    assert s1 is not None
    assert s1.description == "快速笔记整理"
    assert "笔记" in s1.triggers

    s2 = mgr.get_skill("dsh-sample")
    assert s2 is not None
    assert "跨生态兼容测试技能" in s2.description
    assert "生态" in s2.triggers
    assert "references/guide.md" in s2.instructions


def test_classify_cloned_repo(tmp_path):
    from src.routes.extensions_router import _classify_cloned_repo

    # 1. Skill 仓库
    repo_skill = tmp_path / "repo_skill"
    (repo_skill / "skills" / "my-skill").mkdir(parents=True)
    (repo_skill / "skills" / "my-skill" / "SKILL.md").write_text("---\nname: my-skill\n---\nbody", encoding="utf-8")
    info = _classify_cloned_repo(str(repo_skill))
    assert info["kind"] == "skill"
    assert len(info["skill_dirs"]) == 1

    # 2. MCP 仓库
    repo_mcp = tmp_path / "repo_mcp"
    repo_mcp.mkdir()
    (repo_mcp / "package.json").write_text(
        '{"name": "demo-mcp", "dependencies": {"@modelcontextprotocol/sdk": "^1.0.0"}}',
        encoding="utf-8",
    )
    info = _classify_cloned_repo(str(repo_mcp))
    assert info["kind"] == "mcp"

    # 3. DSH / OpenCode 插件仓库
    repo_dsh = tmp_path / "repo_dsh"
    (repo_dsh / ".opencode" / "plugins").mkdir(parents=True)
    (repo_dsh / ".opencode" / "plugins" / "index.ts").write_text("export default { id: 'x', setup() {} }", encoding="utf-8")
    info = _classify_cloned_repo(str(repo_dsh))
    assert info["kind"] == "plugin_convert"


@pytest.mark.asyncio
async def test_phase4_todos_and_subagent_and_vision(tmp_path, monkeypatch):
    import json as _json
    import src.config as cfg_mod
    from src.agent.tools import ToolRegistry
    from src.agent.core import _build_user_message_content, _strip_vision_images, _message_tokens
    from src.routes.settings_router import UpdateWorkingDirRequest, update_working_dir

    # 1. update_todos 工具
    reg = ToolRegistry()
    res_raw = await reg.execute(
        "update_todos",
        {
            "todos": [
                {"id": "1", "content": "检索知识库", "status": "completed"},
                {"id": "2", "content": "整理对比表", "status": "in_progress"},
            ]
        },
        conversation_id=42,
    )
    res = _json.loads(res_raw)
    assert res["status"] == "ok"
    assert len(reg.get_todos(42)) == 2
    assert "1/2" in res["summary"]

    # 2. spawn_subagent 路由到 runner 且只读工具表不含写入类工具
    readonly_names = {t["function"]["name"] for t in reg.list_readonly_tools()}
    assert "search_knowledge" in readonly_names
    assert "write_file" not in readonly_names
    assert "run_command" not in readonly_names

    async def fake_runner(task: str, role: str, max_rounds: int, agent_id: str = ""):
        return _json.dumps({"role": role, "agent_id": agent_id, "summary": f"done:{task}", "tool_calls_used": 1}, ensure_ascii=False)

    reg.set_subagent_runner(fake_runner)
    sub_res = _json.loads(await reg.execute("spawn_subagent", {"task": "调研主题A", "role": "调研员", "agent_id": "researcher"}))
    assert sub_res["summary"] == "done:调研主题A"
    assert sub_res["agent_id"] == "researcher"

    # 3. 视觉多模态图片注入与降级
    img_file = tmp_path / "shot.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    monkeypatch.setattr("src.agent.core.get_agent_workdir", lambda: tmp_path)

    class DummyCfg:
        model = "gpt-4o"
        supports_vision = False

    content = _build_user_message_content("请分析 @shot.png 里的内容", DummyCfg())
    assert isinstance(content, list)
    assert content[1]["type"] == "image_url"
    assert _message_tokens({"role": "user", "content": content}) >= 280
    stripped = _strip_vision_images([{"role": "user", "content": content}])
    assert isinstance(stripped[0]["content"], str)

    # 4. 对话框快捷切换工作目录接口
    cfg_file = tmp_path / "config.local.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(cfg_mod, "_config", None)
    wd_res = await update_working_dir(UpdateWorkingDirRequest(working_dir=str(tmp_path)))
    assert wd_res["status"] == "ok"
    assert cfg_mod.get_config().agent_permission.working_dir == str(tmp_path)


@pytest.mark.asyncio
async def test_non_vision_ocr_fallback_and_custom_subagents(tmp_path, monkeypatch):
    import src.config as cfg_mod
    from src.agent.core import AgentCore, _enrich_images_with_ocr
    from src.routes.extensions_router import SubagentPayload, delete_subagent, toggle_subagent, upsert_subagent

    # 1. 非视觉模型引用图片时，自动调用 OCR 模型提取描述并合并到提示词
    img_file = tmp_path / "slide.jpg"
    img_file.write_bytes(b"fake-jpg")
    monkeypatch.setattr("src.agent.core.get_agent_workdir", lambda: tmp_path)

    with patch("src.ocr.ocr_image", AsyncMock(return_value="图表标题：2026年增长率 42%")):
        merged, count = await _enrich_images_with_ocr("请总结 @slide.jpg 的重点")

    assert count == 1
    assert "请总结 @slide.jpg 的重点" in merged
    assert "2026年增长率 42%" in merged
    assert "OCR 视觉模型" in merged

    # 2. 自定义子智能体 CRUD 与系统提示词注入
    cfg_file = tmp_path / "config.local.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(cfg_mod, "_config", None)
    cfg_mod.load_config()

    res = await upsert_subagent(SubagentPayload(
        id="paper-reader",
        name="论文精读助手",
        description="精读工作区 PDF 与文献笔记",
        system_prompt="重点提炼研究方法、实验指标和局限性。",
        allowed_tools=["search_knowledge", "read_file"],
        max_rounds=10,
        enabled=True,
    ))
    assert res["status"] == "ok"
    assert any(s["id"] == "paper-reader" for s in cfg_mod.get_config().subagents)

    agent = AgentCore()
    note = agent._build_subagents_prompt_note()
    assert "paper-reader" in note
    assert "论文精读助手" in note

    await toggle_subagent("paper-reader", {"enabled": False})
    assert "paper-reader" not in agent._build_subagents_prompt_note()

    del_res = await delete_subagent("paper-reader")
    assert del_res["status"] == "ok"
    assert not any(s["id"] == "paper-reader" for s in cfg_mod.get_config().subagents)


@pytest.mark.asyncio
async def test_share_url_extract_manual_vision_and_subagent_50_rounds(tmp_path, monkeypatch):
    import src.config as cfg_mod
    from src.routes.pipeline_router import _extract_url_from_share_text
    from src.routes.settings_router import SwitchAgentModelRequest, switch_agent_model
    from src.routes.extensions_router import SubagentPayload, upsert_subagent

    # 1. 抖音带文案分享文本正则提取纯净链接
    share_text = "3.30 08/07 分享一个产品思维地图 https://v.douyin.com/mi1CMpG-VXM/ 复制此链接打开搜索！"
    assert _extract_url_from_share_text(share_text) == "https://v.douyin.com/mi1CMpG-VXM"

    # 2. 手动视觉模型标记同步到 agent_llm.supports_vision
    cfg_file = tmp_path / "config.local.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(cfg_mod, "_config", None)
    cfg = cfg_mod.load_config()
    cfg.providers = [{
        "id": "custom",
        "name": "Custom",
        "base_url": "http://test/v1",
        "api_key": "sk-test",
        "models": ["my-custom-vlm", "my-text-only"],
        "vision_models": ["my-custom-vlm"],
        "enabled": True,
    }]
    cfg_mod.save_config(cfg)
    cfg_mod.reload_config()

    r1 = await switch_agent_model(SwitchAgentModelRequest(provider_id="custom", model="my-custom-vlm"))
    assert r1["supports_vision"] is True
    assert cfg_mod.get_config().agent_llm.supports_vision is True

    r2 = await switch_agent_model(SwitchAgentModelRequest(provider_id="custom", model="my-text-only"))
    assert r2["supports_vision"] is False
    assert cfg_mod.get_config().agent_llm.supports_vision is False

    # 3. 子智能体最大轮数支持最高 50 轮
    res = await upsert_subagent(SubagentPayload(id="deep-agent", name="深度调研员", max_rounds=50))
    assert res["status"] == "ok"
    assert res["subagent"]["max_rounds"] == 50

    # 4. 后台任务取消接口
    from src.pipeline import Pipeline
    import src.database as db_mod

    test_db = tmp_path / "cancel_test.db"
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    await db_mod.init_db()

    pipe = Pipeline()
    tid = await pipe.submit(input_text="https://v.douyin.com/mi1CMpG-VXM/")
    cancel_res = await pipe.cancel(tid)
    assert cancel_res["status"] == "cancelled"
    assert tid in pipe._cancelled_ids

    async with db_mod.Database() as db:
        cur = await db.execute("SELECT status FROM tasks WHERE id = ?", (tid,))
        row = await cur.fetchone()
        assert row["status"] == "cancelled"
