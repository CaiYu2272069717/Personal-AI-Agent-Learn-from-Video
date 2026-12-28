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

    # 精准高危命令正则（避免子串匹配误杀 git log --format / ruff format / rm -rf /tmp/foo 等）
    _SMART_BLACKLIST_RULES = (
        # Linux / Git Bash 递归强删根目录（/ 或 /*），放行 /tmp/foo 等子路径
        re.compile(
            r"(?:^|[;&|]\s*)(?:sudo\s+)?rm\s+(?:(?:-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*|(?:--recursive|--force|-r|-f)\s+)+)\s*/(?:\*)?(?:\s|$|[;&|])",
            re.IGNORECASE,
        ),
        # Windows 磁盘格式化（format C: / format.com D: / PowerShell Format-Volume / Clear-Disk）
        re.compile(r"(?:^|[;&|]\s*)format(?:\.com)?\s+[a-z]:", re.IGNORECASE),
        re.compile(r"\b(?:format-volume|clear-disk)\b", re.IGNORECASE),
        # Windows 分区工具与启动项破坏
        re.compile(r"(?:^|[;&|]\s*)diskpart(?:\.exe)?(?:\s|$|[;&|])", re.IGNORECASE),
        re.compile(r"(?:^|[;&|]\s*)bcdedit(?:\.exe)?\s+/(?:delete|deletevalue|set)\b", re.IGNORECASE),
        # Windows cmd 递归删除任意盘符根目录（参数顺序不限，放行子目录如 D:\proj\dist）
        re.compile(
            r"(?:^|[;&|]\s*)(?:del|erase)\s+(?:/[a-z]\s+)*[a-z]:\\(?:\*\.\*|\*)?(?:\s|$|[;&|\"'])",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:^|[;&|]\s*)(?:rd|rmdir)\s+(?:/[a-z]\s+)*[a-z]:\\(?:\s|$|[;&|\"'])",
            re.IGNORECASE,
        ),
        # PowerShell Remove-Item / ri / rm 带 -Recurse 删除盘符根目录
        re.compile(
            r"(?:^|[;&|]\s*)(?:remove-item|ri|rm)\b[^\n;|&]*-(?:recurse|r)\b[^\n;|&]*\b[a-z]:\\(?:\*)?(?:\s|$|[;&|\"'])",
            re.IGNORECASE,
        ),
        # 删除 Windows 系统级注册表分支（支持 HKLM 与 HKEY_LOCAL_MACHINE）
        re.compile(
            r"(?:^|[;&|]\s*)reg(?:\.exe)?\s+delete\s+[\"\']?(?:hklm|hkey_local_machine)(?:\\|\s|$)",
            re.IGNORECASE,
        ),
        # Linux / WSL 格式化文件系统
        re.compile(r"(?:^|[;&|]\s*)(?:sudo\s+)?mkfs(?:\.[a-z0-9]+)?\s+", re.IGNORECASE),
    )

    # 旧版粗糙配置条目：由上方精准正则接管，避免再按纯子串误杀
    _LEGACY_SMART_HANDLED = {
        "rm -rf /",
        "rm -rf /*",
        "format",
        "format <drive>:",
        "format-volume",
        "clear-disk",
        "diskpart",
        "del /s /q c:\\",
        "rd /s /q c:\\",
        "del /s /q <drive>:\\",
        "rd /s /q <drive>:\\",
        "remove-item -recurse <drive>:\\",
        "reg delete hklm",
        "bcdedit",
        "mkfs",
    }

    def _is_blacklisted(self, command: str, blacklist: list) -> bool:
        """检查命令是否命中永久黑名单（精准正则 + 兼容用户自定义规则）。"""
        cmd = (command or "").strip()
        if not cmd:
            return False

        # 1. 内置精准高危正则
        for rule in self._SMART_BLACKLIST_RULES:
            if rule.search(cmd):
                return True

        # 2. 用户自定义黑名单条目（支持 re:<pattern> 或普通短语词边界匹配）
        cmd_lower = cmd.lower()
        for raw_pattern in blacklist or []:
            pattern = str(raw_pattern or "").strip()
            if not pattern:
                continue
            p_lower = pattern.lower()
            if p_lower in self._LEGACY_SMART_HANDLED:
                continue
            if p_lower.startswith("re:"):
                try:
                    if re.search(pattern[3:], cmd, re.IGNORECASE):
                        return True
                except re.error:
                    continue
            else:
                if p_lower in cmd_lower:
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
