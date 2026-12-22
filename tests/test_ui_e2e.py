"""Playwright 端到端 UI 视觉与交互冒烟测试（可选运行）。

运行方式（先启动本地服务 `python main.py`）：
    .\\.venv\\Scripts\\python.exe -m pytest tests/test_ui_e2e.py -q

自动检测常见 UI 回归：
1. 页面无控制台 JS 报错 / 未捕获异常
2. 主页欢迎区元素水平居中偏差 <= 12px
3. 对话区底部无异常大空白（padding-bottom <= 64px）
4. 扩展页子智能体卡片可点击弹出编辑框且轮数上限为 50
5. 知识库详情弹窗关闭按钮在长标题下不被挤压变形（宽高比接近 1:1 且 >= 24px）
"""

import os
import urllib.request
import pytest

HOST = os.environ.get("LFV_HOST", "127.0.0.1")
PORT = os.environ.get("LFV_PORT", "18632")
BASE_ORIGIN = f"http://{HOST}:{PORT}"


def _server_is_up() -> bool:
    try:
        with urllib.request.urlopen(f"{BASE_ORIGIN}/api/settings", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


playwright_sync = pytest.importorskip("playwright.sync_api", reason="未安装 playwright Python 包，跳过 UI E2E 测试")
pytestmark = pytest.mark.skipif(not _server_is_up(), reason=f"本地服务 {BASE_ORIGIN} 未启动，跳过 UI E2E 测试")


def test_ui_layout_and_interactions():
    console_errors = []
    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda err: console_errors.append(str(err)))

        # 1. 主页欢迎区居中 + 对话区无过大底部留白
        page.goto(f"{BASE_ORIGIN}/", wait_until="domcontentloaded", timeout=10000)
        welcome = page.locator(".chat-welcome")
        if welcome.count():
            w_box = welcome.bounding_box()
            h2_box = page.locator(".chat-welcome h2").bounding_box()
            assert w_box and h2_box
            w_center = w_box["x"] + w_box["width"] / 2
            h2_center = h2_box["x"] + h2_box["width"] / 2
            assert abs(w_center - h2_center) <= 12, f"欢迎标题未居中: {w_center} vs {h2_center}"

        pb = page.eval_on_selector(".chat-messages", "el => parseFloat(getComputedStyle(el).paddingBottom)")
        assert pb <= 64, f"对话区底部留白过大: {pb}px"

        # 2. 提交内容页：后台任务队列区可见
        page.goto(f"{BASE_ORIGIN}/submit", wait_until="domcontentloaded", timeout=10000)
        assert page.locator("#recent-tasks-section").is_visible()

        # 3. 扩展能力页：子智能体卡片点击可展开编辑弹窗且最大轮数为 50
        page.goto(f"{BASE_ORIGIN}/extensions", wait_until="domcontentloaded", timeout=10000)
        page.locator('[data-tab="subagent"]').click()
        page.locator("#subagent-grid .ext-card").first.click()
        assert page.locator("#subagent-modal.open").is_visible()
        assert page.locator("#sa-rounds").get_attribute("max") == "50"
        page.locator("#subagent-modal .ext-dialog-close").click()

        # 4. 知识库详情弹窗关闭按钮在长标题下不变形
        page.goto(f"{BASE_ORIGIN}/library", wait_until="domcontentloaded", timeout=10000)
        if page.locator(".library-card").count() > 0:
            page.locator(".library-card").first.click()
            page.wait_for_selector("#detail-modal.active", timeout=5000)
            btn_box = page.locator("#detail-modal .tool-panel-close").bounding_box()
            assert btn_box and btn_box["width"] >= 24 and btn_box["height"] >= 24
            ratio = btn_box["width"] / max(btn_box["height"], 1)
            assert 0.8 <= ratio <= 1.25, f"关闭按钮被挤压变形: {btn_box}"

        browser.close()

    assert not console_errors, f"页面存在未捕获 JS 错误: {console_errors}"
