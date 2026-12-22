"""Agent 三级权限模型

默认批准制 → 完全访问 → 黑名单兜底
"""

import re
from typing import Optional, Tuple
from ..config import get_config


class PermissionManager:
    """权限管理器"""

    def check_tool_permission(
        self,
        tool_name: str,
        risk_level: str,
        arguments: dict,
    ) -> Tuple[bool, Optional[str]]:
        """检查工具执行权限

        Returns:
            (allowed, reason)
            allowed=True: 允许执行
            allowed=False: 需要用户确认，reason 为确认提示
        """
        config = get_config().agent_permission

        # 黑名单永远拦截（不可绕过）
        if tool_name == "run_command":
            cmd = arguments.get("command", "")
            if self._is_blacklisted(cmd, config.command_blacklist):
                return False, f"⛔ 命令被永久拦截（命令黑名单）: {cmd}"

        # 完全访问模式：安全/低危/中危/高危均放行
        if config.full_access:
            return True, None

        # 默认批准制：安全/低危直接执行，中/高危需确认
        if risk_level in ("safe", "low"):
            return True, None

        # 中危/高危需确认
        if risk_level == "medium":
            return False, self._format_confirm_medium(tool_name, arguments)
        elif risk_level == "high":
            return False, self._format_confirm_high(tool_name, arguments)

        return True, None

    def check_file_boundary(
        self,
        file_path: str,
    ) -> Tuple[bool, Optional[str]]:
        """检查文件操作边界

        Returns:
            (within_boundary, reason)
        """
        from pathlib import Path
        from ..config import BASE_DIR

        from ..config import get_agent_workdir

        config = get_config().agent_permission
        target = Path(file_path).resolve()
        base = BASE_DIR.resolve()

        # 项目目录内：直接允许
        try:
            target.relative_to(base)
            return True, None
        except ValueError:
            pass

        # Agent 工作目录内：直接允许（工作目录可位于项目之外）
        try:
            target.relative_to(get_agent_workdir())
            return True, None
        except ValueError:
            pass

        # 检查可信目录
        for trusted in config.trusted_dirs:
            try:
                target.relative_to(Path(trusted).resolve())
                return True, None
            except ValueError:
                continue

        # 越界：需要确认
        return False, f"文件操作越界项目目录: {file_path}\n是否允许访问此路径？"

    def _is_blacklisted(self, command: str, blacklist: list) -> bool:
        """检查命令是否在黑名单中"""
        cmd_lower = command.lower().strip()
        for pattern in blacklist:
            if pattern.lower() in cmd_lower:
                return True
        return False

    @staticmethod
    def infer_mcp_risk_level(tool_name: str) -> str:
        """为浏览器/桌面控制类 MCP 工具推断默认风险级别。"""
        lower = (tool_name or "").lower()
        if not lower.startswith("mcp__"):
            return "safe"

        parts = lower.split("__", 2)
        server = parts[1] if len(parts) > 1 else ""
        action = parts[2] if len(parts) > 2 else ""

        readonly_keywords = (
            "snapshot", "screenshot", "state", "scrape", "list", "get",
            "console", "network", "tabs", "wait", "read", "info",
        )
        if "windows" in server:
            if any(k in action for k in readonly_keywords):
                return "low"
            return "high"

        if "playwright" in server or "browser" in server:
            if any(k in action for k in ("evaluate", "run_code", "exec")):
                return "high"
            if any(k in action for k in readonly_keywords):
                return "low"
            return "medium"

        return "safe"

    def _format_confirm_medium(self, tool_name: str, arguments: dict) -> str:
        """格式化中危确认提示"""
        if tool_name == "write_file":
            path = arguments.get("path", "")
            size = len(arguments.get("content", ""))
            return f"📝 写入文件确认\n路径: {path}\n大小: {size} 字符\n是否允许？"
        elif tool_name == "edit_file":
            path = arguments.get("path", "")
            old = arguments.get("old_text", "")[:100]
            return f"✏️ 编辑文件确认\n路径: {path}\n替换: {old}...\n是否允许？"
        elif tool_name.startswith("mcp__playwright__"):
            action = tool_name.split("__", 2)[-1]
            return f"🌐 浏览器操作确认 ({action})\n参数: {str(arguments)[:160]}\n是否允许执行？"
        return f"⚠️ 需要确认执行: {tool_name}"

    def _format_confirm_high(self, tool_name: str, arguments: dict) -> str:
        """格式化高危确认提示"""
        if tool_name == "run_command":
            cmd = arguments.get("command", "")
            return f"🔴 执行命令确认\n命令: {cmd}\n\n⚠️ 此操作可能产生不可逆影响，是否执行？"
        elif tool_name.startswith("mcp__windows"):
            action = tool_name.split("__", 2)[-1]
            return f"🖥️ 桌面控制确认 ({action})\n参数: {str(arguments)[:160]}\n\n⚠️ 将直接操作你的 Windows 桌面，是否允许？"
        elif tool_name.startswith("mcp__playwright__"):
            action = tool_name.split("__", 2)[-1]
            return f"🔴 浏览器高危操作确认 ({action})\n参数: {str(arguments)[:160]}\n是否允许执行？"
        return f"🔴 高危操作确认: {tool_name}"
