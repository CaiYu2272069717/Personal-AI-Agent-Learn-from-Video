"""验证 run_command 超时后进程树被正确终止，不再永久阻塞。"""

import json
import sys
import time

import pytest


@pytest.mark.asyncio
async def test_run_command_timeout_kills_process_tree():
    """超时命令必须终止整个进程树并返回，不能永久挂起。

    用 python -c 模拟一个长驻子进程（cmd.exe 的孙进程），
    旧实现只杀 cmd.exe 不杀 python.exe，管道被握死导致 communicate() 永久阻塞。
    """
    from src.agent.tools import ToolRegistry

    registry = ToolRegistry()
    # 这个 python 进程会睡眠 30 秒，远超 1 秒超时
    command = f'"{sys.executable}" -c "import time; time.sleep(30)"'
    started = time.perf_counter()
    result = json.loads(await registry.execute(
        "run_command", {"command": command, "timeout": 1}
    ))
    elapsed = time.perf_counter() - started

    # 超时信息必须返回
    assert "超时" in result.get("error", ""), result
    # 整个调用（含杀树 + 读取残余输出）应在合理时间内完成
    assert elapsed < 15, f"run_command 超时后阻塞了 {elapsed:.1f}s，进程树未被正确终止"


@pytest.mark.asyncio
async def test_run_command_timeout_returns_structured_result():
    """超时结果必须包含 error/returncode/stdout/stderr 四个字段。"""
    from src.agent.tools import ToolRegistry

    registry = ToolRegistry()
    command = f'"{sys.executable}" -c "import time; time.sleep(30)"'
    result = json.loads(await registry.execute(
        "run_command", {"command": command, "timeout": 1}
    ))

    # 超时结果结构完整，模型能看到明确原因而非模糊失败
    assert "超时" in result.get("error", ""), result
    assert "returncode" in result
    assert "stdout" in result
    assert "stderr" in result


def test_kill_process_tree_is_idempotent():
    """对已退出的进程调用杀树不应报错。"""
    import subprocess
    from src.agent.tools import _kill_process_tree

    process = subprocess.Popen(
        ["cmd", "/c", "exit", "0"],
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    process.wait(timeout=5)
    _kill_process_tree(process)  # 不应抛异常
