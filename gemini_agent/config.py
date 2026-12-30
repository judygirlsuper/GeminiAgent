"""配置管理、私有状态目录权限控制、反刷量安全护栏与集中式工具白名单策略。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional

from gemini_agent.models import ToolApprovalMode
from gemini_agent.win_compat import IS_WINDOWS, hidden_popen_kwargs, is_reparse_point_path, win_get_path_dev_ino

if IS_WINDOWS:
    from gemini_agent.win_compat import (
        ensure_no_reparse_in_raw_path,
        ensure_win_private_dir,
        restrict_win_file_acl,
        verify_win_private_path,
        win_copy_file_dacl,
        win_create_private_temp_file,
    )


PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if IS_WINDOWS:
    _LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    DEFAULT_STATE_DIR = _LOCAL_APPDATA / "gemini-agent" / "state"
    DEFAULT_GEMINI_APP_PATH = _LOCAL_APPDATA / "Google" / "Gemini" / "Gemini.exe"
    DEFAULT_DIAGNOSTIC_LOG_DIR = _LOCAL_APPDATA / "Google" / "Gemini" / "logs"
    DEFAULT_CHATINFO_CACHE_ROOT = _LOCAL_APPDATA / "Google" / "Gemini" / "Config"
    DEFAULT_APP_SETTINGS_STORE = _LOCAL_APPDATA / "Google" / "Gemini" / "Config" / "app-settings.store"
    DEFAULT_LOCAL_MCP_STORE = _LOCAL_APPDATA / "Google" / "Gemini" / "Config" / "custom-local-mcp-servers.store"
    DEFAULT_ACCOUNT_CONFIG_PATH = _LOCAL_APPDATA / "Google" / "Gemini" / "Config" / "account_config"
    DEFAULT_PLIST_PATH = _LOCAL_APPDATA / "Gemini" / "connected_folders.json"
    DEFAULT_CONNECTED_FOLDERS_JSON_PATH = DEFAULT_PLIST_PATH
else:
    DEFAULT_STATE_DIR = Path.home() / "Library" / "Application Support" / "gemini-agent" / "state"
    DEFAULT_GEMINI_APP_PATH = Path("/Applications/Gemini.app")
    DEFAULT_DIAGNOSTIC_LOG_DIR = Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Logs"
    DEFAULT_CHATINFO_CACHE_ROOT = Path.home() / "Library" / "Caches" / "com.google.GeminiMacOS" / "Gemini"
    DEFAULT_APP_SETTINGS_STORE = Path.home() / "Library" / "Application Support" / "com.google.GeminiMacOS" / "Data" / "app-settings.store"
    DEFAULT_LOCAL_MCP_STORE = Path.home() / "Library" / "Application Support" / "com.google.GeminiMacOS" / "Data" / "custom-local-mcp-servers.store"
    DEFAULT_ACCOUNT_CONFIG_PATH = Path.home() / "Library" / "Application Support" / "com.google.GeminiMacOS" / "account_config"
    DEFAULT_PLIST_PATH = Path.home() / "Library" / "Preferences" / "com.google.GeminiMacOS.plist"
    DEFAULT_CONNECTED_FOLDERS_JSON_PATH = DEFAULT_PLIST_PATH

# 允许放进只读白名单的默认安全上限（防止误把明显破坏性工具误配进白名单，除非显式 --force-allow-unsafe）
DANGEROUS_TOOL_PATTERNS = (
    "delete",
    "remove",
    "rm",
    "kill",
    "terminate",
    "write",
    "edit",
    "move",
    "start_process",
    "run_command",
    "shell",
    "bash",
    "zsh",
    "exec",
    "push",
    "upload",
)


def canonical_path(raw: str | Path) -> str:
    """统一规范化绝对路径，解析 ~ 与符号链接。"""
    p = Path(str(raw).strip()).expanduser()
    return os.path.realpath(str(p))


_PS_SINGLE_QUOTES_RE = re.compile(r"['\u2018\u2019\u201a\u201b]")


def quote_powershell_literal(val: str | Path) -> str:
    """PowerShell 单引号字面量转义：同时双写 ASCII 单引号与 PowerShell 词法器识别的全部弯单引号（U+2018..U+201B），
    彻底阻断 &、;、$、反引号、双引号及弯单引号提前闭合注入。
    """
    return "'" + _PS_SINGLE_QUOTES_RE.sub(lambda m: m.group(0) * 2, str(val)) + "'"


def format_cli_command(*cli_args: str) -> str:
    """生成可在任意工作目录直接复制执行的 CLI 命令（自动带入当前包根目录 PYTHONPATH）。"""
    if IS_WINDOWS:
        pkg_lit = quote_powershell_literal(PACKAGE_ROOT)
        py_lit = quote_powershell_literal(sys.executable or "python")
        tail = " ".join(quote_powershell_literal(str(a)) for a in cli_args)
        return f"$env:PYTHONPATH={pkg_lit}; & {py_lit} -m gemini_agent.cli {tail}".strip()
    pkg_quoted = shlex.quote(str(PACKAGE_ROOT))
    tail = " ".join(shlex.quote(str(a)) for a in cli_args)
    return f"PYTHONPATH={pkg_quoted} python3 -m gemini_agent.cli {tail}".strip()


def ensure_private_dir(path: Path, mode: int = 0o700) -> Path:
    """确保应用自有私有目录存在并强制设置且校验权限（fail-closed，拒绝符号链接/Junction）。"""
    if IS_WINDOWS:
        return ensure_win_private_dir(path)
    if path.is_symlink():
        raise PermissionError(f"拒绝使用符号链接作为私有目录：{path}")
    path.mkdir(parents=True, exist_ok=True)
    st_before = os.lstat(str(path))
    if stat.S_ISLNK(st_before.st_mode) or not stat.S_ISDIR(st_before.st_mode):
        raise PermissionError(f"目标路径不是合法私有目录：{path}")
    os.chmod(path, mode)
    st_after = os.lstat(str(path))
    actual = st_after.st_mode & 0o777
    if (actual & ~mode) != 0:
        raise PermissionError(f"私有目录权限校验失败：{path} 实际={oct(actual)}，期望不超过={oct(mode)}")
    return path


def atomic_write_bytes(
    path: Path,
    data: bytes,
    mode: int = 0o600,
    *,
    private_parent: bool = False,
) -> None:
    """带独立唯一临时文件 + fsync + replace 的并发安全原子写入。

    安全红线：默认绝不 chmod 父目录（防止写入 ~/.claude.json 时误将用户家目录改成 0700）；
    仅在写入应用自有私有状态目录时显式传 private_parent=True。
    """
    if private_parent:
        ensure_private_dir(path.parent, 0o700)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS and (private_parent or (mode & 0o077) == 0):
        fd, tmp_path = win_create_private_temp_file(path.parent, prefix=f".{path.name}.", suffix=".tmp")
    else:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
    try:
        if IS_WINDOWS:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if is_reparse_point_path(path):
                raise PermissionError(f"拒绝覆盖符号链接或 Reparse Point：{path}")
            if private_parent or (mode & 0o077) == 0:
                restrict_win_file_acl(tmp_path)
            elif path.exists():
                win_copy_file_dacl(path, tmp_path)
            os.replace(str(tmp_path), str(path))
        else:
            os.chmod(tmp_path, mode)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(
    path: Path,
    payload: Any,
    mode: int = 0o600,
    *,
    private_parent: bool = False,
) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    atomic_write_bytes(path, raw, mode=mode, private_parent=private_parent)


@dataclass
class GuardrailConfig:
    """面向个人合规使用的反刷量安全护栏默认参数。"""

    max_concurrent_tasks: int = 2
    min_dispatch_interval_sec: float = 8.0
    max_tasks_per_hour: int = 20
    max_tasks_per_day: int = 80
    circuit_breaker_failure_streak: int = 3
    slot_max_turns: int = 25
    default_timeout_sec: float = 900.0
    max_timeout_sec: float = 3600.0
    default_reserve_sec: float = 0.0  # 默认任务结束不长占槽位，需追问时显式传 reserve_sec
    max_reserve_sec: float = 3600.0
    max_result_bytes: int = 10 * 1024 * 1024  # 10 MiB
    max_patch_bytes: int = 64 * 1024 * 1024  # 64 MiB（与冻结/读取双端统一）

    @classmethod
    def from_env(cls) -> "GuardrailConfig":
        def _int(name: str, default: int, lo: int, hi: int = 100000) -> int:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                v = int(raw)
                return max(lo, min(hi, v))
            except ValueError:
                return default

        def _float(name: str, default: float, lo: float, hi: float = 86400.0) -> float:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                v = float(raw)
                if not math.isfinite(v):
                    return default
                return max(lo, min(hi, v))
            except ValueError:
                return default

        default_conc = 1 if IS_WINDOWS else 2
        return cls(
            max_concurrent_tasks=_int("GEMINI_AGENT_MAX_CONCURRENT", default_conc, 1, 16),
            min_dispatch_interval_sec=_float("GEMINI_AGENT_MIN_DISPATCH_INTERVAL_SEC", 8.0, 0.0, 3600.0),
            max_tasks_per_hour=_int("GEMINI_AGENT_MAX_PER_HOUR", 20, 1, 1000),
            max_tasks_per_day=_int("GEMINI_AGENT_MAX_PER_DAY", 80, 1, 5000),
            circuit_breaker_failure_streak=_int("GEMINI_AGENT_CIRCUIT_STREAK", 3, 1, 100),
            slot_max_turns=_int("GEMINI_AGENT_SLOT_MAX_TURNS", 25, 1, 200),
            default_timeout_sec=_float("GEMINI_AGENT_DEFAULT_TIMEOUT_SEC", 900.0, 5.0, 7200.0),
            max_timeout_sec=_float("GEMINI_AGENT_MAX_TIMEOUT_SEC", 3600.0, 10.0, 14400.0),
            default_reserve_sec=_float("GEMINI_AGENT_DEFAULT_RESERVE_SEC", 0.0, 0.0, 3600.0),
            max_reserve_sec=_float("GEMINI_AGENT_MAX_RESERVE_SEC", 3600.0, 0.0, 7200.0),
            max_result_bytes=_int("GEMINI_AGENT_MAX_RESULT_BYTES", 10 * 1024 * 1024, 65536, 128 * 1024 * 1024),
            max_patch_bytes=_int("GEMINI_AGENT_MAX_PATCH_BYTES", 64 * 1024 * 1024, 65536, 256 * 1024 * 1024),
        )


@dataclass
class AgentConfig:
    """运行期路径与核心配置。"""

    state_dir: Path
    guardrails: GuardrailConfig = field(default_factory=GuardrailConfig)
    helper_bin_override: Optional[Path] = None
    diagnostic_log_dir: Path = DEFAULT_DIAGNOSTIC_LOG_DIR
    chatinfo_cache_root: Path = DEFAULT_CHATINFO_CACHE_ROOT
    app_settings_store: Path = DEFAULT_APP_SETTINGS_STORE
    local_mcp_store: Path = DEFAULT_LOCAL_MCP_STORE
    account_config_path: Path = DEFAULT_ACCOUNT_CONFIG_PATH
    plist_path: Path = DEFAULT_PLIST_PATH
    poll_interval_sec: float = 1.5
    ax_fallback_poll_sec: float = 20.0
    helper_timeout_sec: float = 45.0
    stop_timeout_sec: float = 18.0  # 大于 Swift 内部默认等待（15s），给 RemyGoal 远端停止同步留足余量
    post_delivery_idle_wait_sec: float = 60.0  # 收到 DONE 后等待 Gemini.app 自然结束最后一句流式收尾的宽限期
    daemon_idle_timeout_sec: float = 900.0  # 无在途任务且无新连接满 15 分钟后守护进程自动优雅退出（0 表示常驻不自动退出）

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.sqlite3"

    @property
    def socket_path(self) -> Path:
        return self.state_dir / "daemon.sock"

    @property
    def daemon_endpoint_path(self) -> Path:
        return self.state_dir / "daemon.endpoint.json"

    @property
    def daemon_pid_path(self) -> Path:
        return self.state_dir / "daemon.pid"

    @property
    def daemon_lock_path(self) -> Path:
        return self.state_dir / "daemon.lock"

    @property
    def policy_file(self) -> Path:
        return self.state_dir / "tool_policies.json"

    @property
    def snapshots_dir(self) -> Path:
        return self.state_dir / "snapshots"

    @property
    def build_lock_path(self) -> Path:
        return self.state_dir / "helper_build.lock"

    def ensure_dirs(self) -> None:
        ensure_private_dir(self.state_dir, 0o700)
        ensure_private_dir(self.snapshots_dir, 0o700)

    @classmethod
    def load(cls, state_dir: Optional[str | Path] = None) -> "AgentConfig":
        raw_state = state_dir or os.environ.get("GEMINI_AGENT_STATE_DIR", "").strip()
        if IS_WINDOWS and raw_state:
            # Windows 上保留经原始路径无重解析点校验的绝对路径（不在 ensure_dirs 钉住祖先链前提前调 realpath 解析）
            resolved_state = ensure_no_reparse_in_raw_path(raw_state)
        else:
            resolved_state = Path(canonical_path(raw_state)) if raw_state else DEFAULT_STATE_DIR
        helper_override_raw = os.environ.get("GEMINI_AGENT_HELPER_BIN", "").strip()
        helper_override = Path(canonical_path(helper_override_raw)) if helper_override_raw else None
        diag_dir_raw = os.environ.get("GEMINI_AGENT_DIAGNOSTIC_LOG_DIR", "").strip()
        cache_root_raw = os.environ.get("GEMINI_AGENT_CHATINFO_CACHE_ROOT", "").strip()
        settings_raw = os.environ.get("GEMINI_AGENT_APP_SETTINGS_STORE", "").strip()
        local_mcp_raw = os.environ.get("GEMINI_AGENT_LOCAL_MCP_STORE", "").strip()
        poll_raw = os.environ.get("GEMINI_AGENT_POLL_INTERVAL_SEC", "").strip()
        ax_poll_raw = os.environ.get("GEMINI_AGENT_AX_FALLBACK_POLL_SEC", "").strip()
        post_idle_raw = os.environ.get("GEMINI_AGENT_POST_DELIVERY_IDLE_WAIT_SEC", "").strip()
        daemon_idle_raw = os.environ.get("GEMINI_AGENT_DAEMON_IDLE_TIMEOUT_SEC", "").strip()

        def _f(raw: str, default: float, lo: float, hi: float = 3600.0) -> float:
            if not raw:
                return default
            try:
                v = float(raw)
                if not math.isfinite(v):
                    return default
                return max(lo, min(hi, v))
            except ValueError:
                return default

        return cls(
            state_dir=resolved_state,
            guardrails=GuardrailConfig.from_env(),
            helper_bin_override=helper_override,
            diagnostic_log_dir=Path(canonical_path(diag_dir_raw)) if diag_dir_raw else DEFAULT_DIAGNOSTIC_LOG_DIR,
            chatinfo_cache_root=Path(canonical_path(cache_root_raw)) if cache_root_raw else DEFAULT_CHATINFO_CACHE_ROOT,
            app_settings_store=Path(canonical_path(settings_raw)) if settings_raw else DEFAULT_APP_SETTINGS_STORE,
            local_mcp_store=Path(canonical_path(local_mcp_raw)) if local_mcp_raw else DEFAULT_LOCAL_MCP_STORE,
            poll_interval_sec=_f(poll_raw, 1.5, 0.05),
            ax_fallback_poll_sec=_f(ax_poll_raw, 20.0, 0.2),
            post_delivery_idle_wait_sec=_f(post_idle_raw, 60.0, 0.0, 180.0),
            daemon_idle_timeout_sec=_f(daemon_idle_raw, 900.0, 0.0, 86400.0),
        )


def compute_project_dev_ino(project_dir: str) -> str:
    """获取规范化项目目录当前的 dev:ino（拒绝符号链接/Junction），供原生点击前现场核验。"""
    canon = canonical_path(project_dir)
    if IS_WINDOWS:
        return win_get_path_dev_ino(canon)
    try:
        st = os.lstat(canon)
        if not stat.S_ISDIR(st.st_mode):
            return "not_dir"
        return f"{st.st_dev}:{st.st_ino}"
    except OSError:
        return "missing"


def compute_project_fingerprint(project_dir: str) -> str:
    """计算项目目录指纹（优先用 Git 根提交哈希 + 规范路径 + dev:ino，防目录被替换后继承旧白名单）。"""
    canon = canonical_path(project_dir)
    git_root_commit = ""
    try:
        res = subprocess.run(
            ["git", "-C", canon, "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            **hidden_popen_kwargs(),
        )
        if res.returncode == 0:
            roots = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            if roots:
                git_root_commit = roots[0]
    except Exception:
        pass
    dev_ino = compute_project_dev_ino(canon)
    raw = f"{canon}|{git_root_commit}|{dev_ino}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass
class ProjectToolPolicy:
    """存储在用户私有状态目录中的单项目工具确认白名单策略（绝不信任仓库内文件）。"""

    canonical_project: str
    fingerprint: str
    mode: ToolApprovalMode = ToolApprovalMode.MANUAL
    allowed_tools: list[str] = field(default_factory=list)
    allow_once_only: bool = True
    dev_ino: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_project": self.canonical_project,
            "fingerprint": self.fingerprint,
            "mode": self.mode.value,
            "allowed_tools": list(self.allowed_tools),
            "allow_once_only": bool(self.allow_once_only),
        }


class PolicyStore:
    """用户私有状态目录集中式工具白名单存储（0600 权限）。"""

    def __init__(self, policy_file: Path):
        self.policy_file = policy_file

    def _load_raw(self, *, strict: bool = False) -> dict[str, Any]:
        """按私有文件安全边界读取策略文件：POSIX 使用 dirfd + O_NOFOLLOW + 0600；Windows 使用句柄钉住与 Reparse Point 拒绝。"""
        if IS_WINDOWS:
            from gemini_agent.win_compat import win_safe_read_regular_file

            parent = self.policy_file.parent
            if not parent.exists() and not is_reparse_point_path(parent):
                return {"version": 1, "projects": {}}
            try:
                verify_win_private_path(parent, is_dir=True)
            except PermissionError as exc:
                if strict:
                    raise ValueError(str(exc)) from exc
                return {"version": 1, "projects": {}}
            if not self.policy_file.exists() and not is_reparse_point_path(self.policy_file):
                return {"version": 1, "projects": {}}
            try:
                raw_bytes = win_safe_read_regular_file(
                    self.policy_file,
                    root_dir=parent,
                    dir_parts=(),
                    file_name=self.policy_file.name,
                    max_bytes=2 * 1024 * 1024,
                    require_single_link=True,
                    private_from_idx=0,
                    require_private_file=True,
                )
            except Exception as exc:
                if strict:
                    raise ValueError(f"策略文件安全校验失败：{exc}") from exc
                return {"version": 1, "projects": {}}
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                if strict:
                    raise ValueError(f"策略文件已损坏，拒绝覆盖（请先手动备份修复 {self.policy_file}）：{exc}") from exc
                return {"version": 1, "projects": {}}
            if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
                if strict:
                    raise ValueError(f"策略文件结构非法，拒绝覆盖（请先手动备份修复 {self.policy_file}）")
                return {"version": 1, "projects": {}}
            return data

        parent = self.policy_file.parent
        if not parent.exists() and not parent.is_symlink():
            return {"version": 1, "projects": {}}
        if parent.is_symlink():
            if strict:
                raise ValueError(f"策略目录为符号链接，拒绝写入：{parent}")
            return {"version": 1, "projects": {}}
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            parent_fd = os.open(str(parent), dir_flags)
        except OSError as exc:
            if strict:
                raise ValueError(f"无法安全打开私有策略目录 {parent}：{exc}") from exc
            return {"version": 1, "projects": {}}
        try:
            pst = os.fstat(parent_fd)
            if pst.st_uid != os.getuid() or stat.S_IMODE(pst.st_mode) != 0o700:
                if strict:
                    raise ValueError(
                        f"策略目录权限或所有者不合规（uid={pst.st_uid}, mode={oct(stat.S_IMODE(pst.st_mode))}，要求 0o700），拒绝覆写"
                    )
                return {"version": 1, "projects": {}}
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                fd = os.open(self.policy_file.name, file_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                return {"version": 1, "projects": {}}
            except OSError as exc:
                if strict:
                    raise ValueError(f"策略文件不可安全读取（疑似符号链接或权限异常）：{exc}") from exc
                return {"version": 1, "projects": {}}
            try:
                fst = os.fstat(fd)
                if (
                    not stat.S_ISREG(fst.st_mode)
                    or fst.st_uid != os.getuid()
                    or fst.st_nlink != 1
                    or stat.S_IMODE(fst.st_mode) != 0o600
                ):
                    if strict:
                        raise ValueError(
                            f"策略文件安全属性不合规（mode={oct(stat.S_IMODE(fst.st_mode))}, nlink={fst.st_nlink}，要求 0o600），拒绝覆写"
                        )
                    return {"version": 1, "projects": {}}
                if fst.st_size > 2 * 1024 * 1024:
                    if strict:
                        raise ValueError("策略文件体积超限，拒绝覆写")
                    return {"version": 1, "projects": {}}
                chunks: list[bytes] = []
                while True:
                    buf = os.read(fd, 65536)
                    if not buf:
                        break
                    chunks.append(buf)
                raw_bytes = b"".join(chunks)
            finally:
                os.close(fd)
        finally:
            os.close(parent_fd)

        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            if strict:
                raise ValueError(f"策略文件已损坏，拒绝覆盖（请先手动备份修复 {self.policy_file}）：{exc}") from exc
            return {"version": 1, "projects": {}}
        if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
            if strict:
                raise ValueError(f"策略文件结构非法，拒绝覆盖（请先手动备份修复 {self.policy_file}）")
            return {"version": 1, "projects": {}}
        return data

    def get_policy(self, project_dir: str) -> ProjectToolPolicy:
        canon = canonical_path(project_dir)
        cur_dev_ino = compute_project_dev_ino(canon)
        cur_fp = compute_project_fingerprint(canon)
        raw = self._load_raw()
        entry = raw["projects"].get(canon)
        if not isinstance(entry, dict):
            return ProjectToolPolicy(canonical_project=canon, fingerprint=cur_fp, dev_ino=cur_dev_ino)
        # 若目录已被替换（指纹不匹配），强制回落到全人工确认，防止旧授权被冒用
        if entry.get("fingerprint") != cur_fp:
            return ProjectToolPolicy(canonical_project=canon, fingerprint=cur_fp, mode=ToolApprovalMode.MANUAL, dev_ino=cur_dev_ino)
        mode_raw = str(entry.get("mode") or ToolApprovalMode.MANUAL.value)
        try:
            mode = ToolApprovalMode(mode_raw)
        except ValueError:
            mode = ToolApprovalMode.MANUAL
        allowed = [str(x).strip() for x in (entry.get("allowed_tools") or []) if str(x).strip()]
        return ProjectToolPolicy(
            canonical_project=canon,
            fingerprint=cur_fp,
            mode=mode,
            allowed_tools=sorted(set(allowed)),
            allow_once_only=True,  # 强制只允许点击“仅本次允许”
            dev_ino=cur_dev_ino,
        )

    def set_policy(
        self,
        project_dir: str,
        mode: ToolApprovalMode,
        allowed_tools: Optional[list[str]] = None,
        *,
        force_allow_unsafe: bool = False,
    ) -> ProjectToolPolicy:
        canon = canonical_path(project_dir)
        fp = compute_project_fingerprint(canon)
        cleaned: list[str] = []
        for t in (allowed_tools or []):
            name = t.strip()
            if not name:
                continue
            low = name.lower()
            if not force_allow_unsafe and any(p in low for p in DANGEROUS_TOOL_PATTERNS):
                raise ValueError(
                    f"拒绝将高风险工具 {name!r} 加入默认白名单；如确需放行请显式传 --force-allow-unsafe"
                )
            cleaned.append(name)
        policy = ProjectToolPolicy(
            canonical_project=canon,
            fingerprint=fp,
            mode=mode,
            allowed_tools=sorted(set(cleaned)),
            allow_once_only=True,
        )
        raw = self._load_raw(strict=True)
        raw["projects"][canon] = policy.to_dict()
        atomic_write_json(self.policy_file, raw, mode=0o600, private_parent=True)
        return policy

    def list_policies(self) -> list[dict[str, Any]]:
        raw = self._load_raw()
        return [v for v in raw["projects"].values() if isinstance(v, dict)]
