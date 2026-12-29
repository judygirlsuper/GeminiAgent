"""Windows 跨平台安全兼容层（零第三方依赖，纯 Python 标准库 + ctypes Win32 API）。

提供与 macOS/POSIX 路径等价的安全原语：
1. NTFS 当前用户独占 Protected DACL（拒绝 Everyone/Users 继承，等价 0700/0600）；
2. 逐级 CreateFileW(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS) 句柄钉住（省略 FILE_SHARE_DELETE），
   同时拦截 NTFS Symlink 与 Directory Junction（Reparse Point），并校验 (VolumeSerialNumber, FileIndex) 与硬链接数；
3. LockFileEx 排他文件锁（替代 fcntl.flock）；
4. OpenProcess + GetExitCodeProcess 进程存活探测与 CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW 后台进程参数。

非 Windows 平台仅提供轻量空壳或委托 POSIX 实现，绝不改变 macOS 既有行为。
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, TextIO

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    # Win32 constants
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_READ_ATTRIBUTES = 0x0080
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    CREATE_NEW = 1
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_READONLY = 0x00000001
    FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    FILE_ATTRIBUTE_NORMAL = 0x00000080
    FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_TYPE_DISK = 0x0001
    MOVEFILE_REPLACE_EXISTING = 0x00000001
    MOVEFILE_WRITE_THROUGH = 0x00000008
    ERROR_FILE_NOT_FOUND = 2
    ERROR_PATH_NOT_FOUND = 3
    ERROR_ACCESS_DENIED = 5
    ERROR_FILE_EXISTS = 80
    ERROR_LOCK_VIOLATION = 33
    ERROR_ALREADY_EXISTS = 183

    LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

    TOKEN_QUERY = 0x0008
    TokenUser = 1
    SE_FILE_OBJECT = 1
    DACL_SECURITY_INFORMATION = 0x00000004
    PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    SDDL_REVISION_1 = 1
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Sid", wintypes.LPVOID),
            ("Attributes", wintypes.DWORD),
        ]

    class TOKEN_USER(ctypes.Structure):
        _fields_ = [
            ("User", SID_AND_ATTRIBUTES),
        ]

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    kernel32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.MoveFileExW.restype = wintypes.BOOL
    kernel32.DeleteFileW.argtypes = [wintypes.LPCWSTR]
    kernel32.DeleteFileW.restype = wintypes.BOOL
    kernel32.RemoveDirectoryW.argtypes = [wintypes.LPCWSTR]
    kernel32.RemoveDirectoryW.restype = wintypes.BOOL
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.SetFileAttributesW.restype = wintypes.BOOL
    kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(OVERLAPPED),
    ]
    kernel32.LockFileEx.restype = wintypes.BOOL
    kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(OVERLAPPED),
    ]
    kernel32.UnlockFileEx.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    _CACHED_USER_SID: Optional[str] = None

    def get_current_user_sid() -> str:
        global _CACHED_USER_SID
        if _CACHED_USER_SID is not None:
            return _CACHED_USER_SID
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(token, TokenUser, buf, needed.value, ctypes.byref(needed)):
                raise OSError(ctypes.get_last_error(), "GetTokenInformation(TokenUser) failed")
            tu = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
            sid_str_ptr = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(tu.User.Sid, ctypes.byref(sid_str_ptr)):
                raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
            try:
                sid = str(sid_str_ptr.value)
            finally:
                kernel32.LocalFree(sid_str_ptr)
            _CACHED_USER_SID = sid
            return sid
        finally:
            kernel32.CloseHandle(token)

    def _apply_protected_dacl(path: str, *, is_dir: bool) -> None:
        sid = get_current_user_sid()
        if is_dir:
            sddl = f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        else:
            sddl = f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)"
        sd_ptr = wintypes.LPVOID()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise OSError(ctypes.get_last_error(), f"ConvertStringSecurityDescriptorToSecurityDescriptorW failed for {path}")
        try:
            present = wintypes.BOOL(False)
            dacl = wintypes.LPVOID()
            defaulted = wintypes.BOOL(False)
            if not advapi32.GetSecurityDescriptorDacl(sd_ptr, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
                raise OSError(ctypes.get_last_error(), f"GetSecurityDescriptorDacl failed for {path}")
            sec_info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            err = advapi32.SetNamedSecurityInfoW(str(path), SE_FILE_OBJECT, sec_info, None, None, dacl, None)
            if err != 0:
                raise PermissionError(err, f"SetNamedSecurityInfoW failed for {path} (winerr={err})")
        finally:
            kernel32.LocalFree(sd_ptr)

    def is_reparse_point_path(path: str | Path) -> bool:
        """检测路径是否为 NTFS Reparse Point（同时覆盖 Symlink 与 Directory Junction）。"""
        attrs = kernel32.GetFileAttributesW(str(path))
        if attrs == 0xFFFFFFFF:
            return False
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)

    def win_inspect_handle(handle: int) -> dict[str, Any]:
        info = BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            err = ctypes.get_last_error()
            raise OSError(err, f"GetFileInformationByHandle failed (winerr={err})")
        ftype = int(kernel32.GetFileType(handle))
        file_index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        file_size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
        attrs = int(info.dwFileAttributes)
        return {
            "attrs": attrs,
            "is_reparse": bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT),
            "is_dir": bool(attrs & FILE_ATTRIBUTE_DIRECTORY),
            "is_readonly": bool(attrs & FILE_ATTRIBUTE_READONLY),
            "dev": int(info.dwVolumeSerialNumber),
            "ino": file_index,
            "nlink": int(info.nNumberOfLinks),
            "size": file_size,
            "file_type": ftype,
        }

    def win_get_path_dev_ino(path: str | Path) -> str:
        """获取规范路径的 Win32 (VolumeSerialNumber:FileIndex) 并拒绝 Reparse Point。"""
        p_str = str(path)
        attrs = kernel32.GetFileAttributesW(p_str)
        if attrs == 0xFFFFFFFF:
            return "missing"
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return "reparse"
        if not (attrs & FILE_ATTRIBUTE_DIRECTORY):
            return "not_dir"
        h = kernel32.CreateFileW(
            p_str,
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h == INVALID_HANDLE_VALUE:
            return "missing"
        try:
            st = win_inspect_handle(h)
            if st["is_reparse"]:
                return "reparse"
            if not st["is_dir"]:
                return "not_dir"
            return f"{st['dev']}:{st['ino']}"
        finally:
            kernel32.CloseHandle(h)

    def win_get_path_dev_ino_tuple(path: str | Path) -> Optional[tuple[int, int]]:
        raw = win_get_path_dev_ino(path)
        if ":" not in raw:
            return None
        try:
            d, i = raw.split(":", 1)
            return (int(d), int(i))
        except ValueError:
            return None

    def ensure_win_private_dir(path: Path) -> Path:
        """创建并收紧目录 NTFS DACL 为仅当前用户/SYSTEM/Administrators 完全控制，拒绝 Reparse Point。"""
        if is_reparse_point_path(path):
            raise PermissionError(f"拒绝使用符号链接或 Junction 作为私有目录：{path}")
        path.mkdir(parents=True, exist_ok=True)
        if is_reparse_point_path(path):
            raise PermissionError(f"目标路径为符号链接或 Junction：{path}")
        if not path.is_dir():
            raise PermissionError(f"目标路径不是合法私有目录：{path}")
        _apply_protected_dacl(str(path), is_dir=True)
        return path

    def restrict_win_file_acl(path: Path) -> None:
        if is_reparse_point_path(path):
            raise PermissionError(f"拒绝修改符号链接或 Reparse Point 权限：{path}")
        _apply_protected_dacl(str(path), is_dir=False)

    def verify_win_private_path(path: Path, *, is_dir: bool) -> None:
        if is_reparse_point_path(path):
            raise PermissionError(f"拒绝访问 Reparse Point：{path}")
        if is_dir and not path.is_dir():
            raise PermissionError(f"不是目录：{path}")
        if not is_dir and not path.is_file():
            raise PermissionError(f"不是普通文件：{path}")

    @contextmanager
    def win_open_pinned_dir_chain(
        root_dir: Path,
        dir_parts: tuple[str, ...],
        *,
        create_missing: bool = False,
        expected_root_dev_ino: Optional[tuple[int, int]] = None,
        expected_chain_dev_inos: Optional[tuple[tuple[int, int], ...]] = None,
    ) -> Iterator[tuple[Path, tuple[tuple[int, int], ...]]]:
        """逐级以 CreateFileW(BACKUP_SEMANTICS|OPEN_REPARSE_POINT) 钉住目录句柄（省略 FILE_SHARE_DELETE），
        在句柄持有期内彻底阻断重命名、删除或 Junction 替换 TOCTOU。
        """
        if expected_chain_dev_inos is not None and len(expected_chain_dev_inos) != 1 + len(dir_parts):
            raise ValueError(
                f"IPC 目录链校验长度不匹配：期望 {len(expected_chain_dev_inos)} 级，实际路径 {1 + len(dir_parts)} 级 ({root_dir})"
            )
        handles: list[int] = []
        observed: list[tuple[int, int]] = []
        try:
            cur = Path(os.path.realpath(str(root_dir)))
            if is_reparse_point_path(root_dir):
                raise ValueError(f"拒绝使用符号链接或 Junction 作为信任根目录：{root_dir}")
            h_root = kernel32.CreateFileW(
                str(cur),
                FILE_READ_ATTRIBUTES,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if h_root == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                raise ValueError(f"安全打开根目录失败 ({cur}): winerr={err}")
            handles.append(h_root)
            rst = win_inspect_handle(h_root)
            if rst["is_reparse"] or not rst["is_dir"]:
                raise ValueError(f"信任根目录为 Reparse Point 或非目录：{cur}")
            root_di = (rst["dev"], rst["ino"])
            exp_root = expected_chain_dev_inos[0] if expected_chain_dev_inos is not None else expected_root_dev_ino
            if exp_root is not None and root_di != exp_root:
                raise ValueError(f"信任根目录身份已变化：{root_dir}")
            observed.append(root_di)

            for idx, part in enumerate(dir_parts, start=1):
                if not part or part in (".", "..") or "/" in part or "\\" in part:
                    raise ValueError(f"非法路径分量：{part!r}")
                nxt = cur / part
                if create_missing and not nxt.exists() and not is_reparse_point_path(nxt):
                    try:
                        os.mkdir(str(nxt))
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        raise ValueError(f"安全创建中间目录失败 ({part}): {exc}") from exc
                h_nxt = kernel32.CreateFileW(
                    str(nxt),
                    FILE_READ_ATTRIBUTES,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_nxt == INVALID_HANDLE_VALUE:
                    err = ctypes.get_last_error()
                    raise ValueError(f"拒绝跟随符号链接/Junction 或无法打开中间目录 ({part}): winerr={err}")
                handles.append(h_nxt)
                nst = win_inspect_handle(h_nxt)
                if nst["is_reparse"] or not nst["is_dir"]:
                    raise ValueError(f"中间目录为 Reparse Point 或非目录：{nxt}")
                part_di = (nst["dev"], nst["ino"])
                if expected_chain_dev_inos is not None and part_di != expected_chain_dev_inos[idx]:
                    raise ValueError(f"IPC 中间目录身份已被替换 ({part})：{root_dir}")
                observed.append(part_di)
                cur = nxt

            yield cur, tuple(observed)
        finally:
            for h in reversed(handles):
                try:
                    kernel32.CloseHandle(h)
                except Exception:
                    pass

    def win_atomic_write_in_pinned_dir(target_dir: Path, filename: str, data: bytes, *, restrict_acl: bool = True) -> None:
        """在已被句柄钉住的目标目录内通过 CREATE_NEW + FlushFileBuffers + MoveFileExW 原子写入文件。"""
        tmp_path = target_dir / f".{filename}.{os.getpid()}.{time.time_ns()}.tmp"
        dst_path = target_dir / filename
        h = kernel32.CreateFileW(
            str(tmp_path),
            GENERIC_WRITE,
            0,
            None,
            CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateFileW(CREATE_NEW) failed for {tmp_path} (winerr={err})")
        try:
            view = memoryview(data)
            written_total = 0
            while written_total < len(view):
                chunk = view[written_total: written_total + 65536].tobytes()
                written = wintypes.DWORD(0)
                if not kernel32.WriteFile(h, chunk, len(chunk), ctypes.byref(written), None):
                    err = ctypes.get_last_error()
                    raise OSError(err, f"WriteFile failed for {tmp_path} (winerr={err})")
                if written.value == 0:
                    raise OSError("short write on Windows handle")
                written_total += int(written.value)
            kernel32.FlushFileBuffers(h)
        except BaseException:
            kernel32.CloseHandle(h)
            try:
                kernel32.DeleteFileW(str(tmp_path))
            except Exception:
                pass
            raise
        kernel32.CloseHandle(h)
        try:
            if restrict_acl:
                restrict_win_file_acl(tmp_path)
            if is_reparse_point_path(dst_path):
                raise PermissionError(f"拒绝覆盖符号链接或 Reparse Point：{dst_path}")
            if not kernel32.MoveFileExW(str(tmp_path), str(dst_path), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH):
                err = ctypes.get_last_error()
                raise OSError(err, f"MoveFileExW failed ({tmp_path} -> {dst_path}, winerr={err})")
        except BaseException:
            try:
                kernel32.DeleteFileW(str(tmp_path))
            except Exception:
                pass
            raise

    def win_safe_read_regular_file(
        path: Path,
        *,
        root_dir: Path,
        dir_parts: tuple[str, ...],
        file_name: str,
        max_bytes: int,
        require_single_link: bool = True,
        expected_root_dev_ino: Optional[tuple[int, int]] = None,
        expected_chain_dev_inos: Optional[tuple[tuple[int, int], ...]] = None,
    ) -> bytes:
        with win_open_pinned_dir_chain(
            root_dir,
            dir_parts,
            create_missing=False,
            expected_root_dev_ino=expected_root_dev_ino,
            expected_chain_dev_inos=expected_chain_dev_inos,
        ) as (pinned_dir, _chain):
            target = pinned_dir / file_name
            h = kernel32.CreateFileW(
                str(target),
                GENERIC_READ,
                FILE_SHARE_READ,
                None,
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if h == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                raise ValueError(f"安全打开文件失败 ({path}): winerr={err}")
            try:
                st = win_inspect_handle(h)
                if st["file_type"] != FILE_TYPE_DISK:
                    raise ValueError(f"目标不是磁盘普通文件（疑似管道/设备）：{path}")
                if st["is_reparse"] or st["is_dir"]:
                    raise ValueError(f"目标为 Reparse Point 或目录：{path}")
                if require_single_link and st["nlink"] != 1:
                    raise ValueError(f"拒绝读取多硬链接文件（nlink={st['nlink']}）：{path}")
                if st["size"] > max_bytes:
                    raise ValueError(f"文件体积超过上限 ({st['size']} > {max_bytes} bytes): {path}")
                chunks: list[bytes] = []
                total = 0
                buf = ctypes.create_string_buffer(65536)
                read_n = wintypes.DWORD(0)
                while True:
                    if not kernel32.ReadFile(h, buf, 65536, ctypes.byref(read_n), None):
                        err = ctypes.get_last_error()
                        raise ValueError(f"读取文件失败 ({path}): winerr={err}")
                    if read_n.value == 0:
                        break
                    total += int(read_n.value)
                    if total > max_bytes:
                        raise ValueError(f"读取时文件体积超过上限 ({max_bytes} bytes): {path}")
                    chunks.append(buf.raw[: read_n.value])
                return b"".join(chunks)
            finally:
                kernel32.CloseHandle(h)

    def _clear_readonly_attr(path_str: str) -> None:
        attrs = kernel32.GetFileAttributesW(path_str)
        if attrs != 0xFFFFFFFF and (attrs & FILE_ATTRIBUTE_READONLY):
            kernel32.SetFileAttributesW(path_str, attrs & ~FILE_ATTRIBUTE_READONLY)

    def _rmtree_no_reparse_follow(dir_path: Path) -> None:
        """递归删除已核验目录内容；遇子 Symlink/Junction 绝不进入，仅直接移除链接本身。"""
        with os.scandir(str(dir_path)) as it:
            for entry in it:
                ep = entry.path
                attrs = kernel32.GetFileAttributesW(ep)
                if attrs == 0xFFFFFFFF:
                    continue
                is_reparse = bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
                is_dir = bool(attrs & FILE_ATTRIBUTE_DIRECTORY)
                if is_reparse:
                    if is_dir:
                        kernel32.RemoveDirectoryW(ep)
                    else:
                        _clear_readonly_attr(ep)
                        kernel32.DeleteFileW(ep)
                elif is_dir:
                    _rmtree_no_reparse_follow(Path(ep))
                    _clear_readonly_attr(ep)
                    if not kernel32.RemoveDirectoryW(ep):
                        err = ctypes.get_last_error()
                        raise OSError(err, f"RemoveDirectoryW failed for {ep} (winerr={err})")
                else:
                    _clear_readonly_attr(ep)
                    if not kernel32.DeleteFileW(ep):
                        err = ctypes.get_last_error()
                        raise OSError(err, f"DeleteFileW failed for {ep} (winerr={err})")

    def win_remove_worktree_verified(
        mount_path: Path,
        parent_parts: tuple[str, ...],
        wt_name: str,
        staging_name: str,
        expected_dev_ino: tuple[int, int],
    ) -> tuple[bool, str]:
        try:
            with win_open_pinned_dir_chain(mount_path, parent_parts, create_missing=False) as (parent_dir, _chain):
                wt_path = parent_dir / wt_name
                staging_path = parent_dir / staging_name
                h_wt = kernel32.CreateFileW(
                    str(wt_path),
                    FILE_READ_ATTRIBUTES,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_wt == INVALID_HANDLE_VALUE:
                    return False, f"path_unsafe_in_remove: open_target_failed(winerr={ctypes.get_last_error()})"
                try:
                    wst = win_inspect_handle(h_wt)
                    if wst["is_reparse"] or not wst["is_dir"]:
                        return False, "path_unsafe_in_remove: target_is_reparse_or_not_dir"
                    if (wst["dev"], wst["ino"]) != expected_dev_ino:
                        return False, "path_unsafe_in_remove: dev_ino_mismatch_before_rename"
                finally:
                    kernel32.CloseHandle(h_wt)

                if not kernel32.MoveFileExW(str(wt_path), str(staging_path), MOVEFILE_WRITE_THROUGH):
                    return False, f"path_unsafe_in_remove: atomic_stage_rename_failed(winerr={ctypes.get_last_error()})"

                h_st = kernel32.CreateFileW(
                    str(staging_path),
                    FILE_READ_ATTRIBUTES,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_st == INVALID_HANDLE_VALUE:
                    return False, f"path_unsafe_in_remove: open_staged_failed(winerr={ctypes.get_last_error()})"
                try:
                    sst = win_inspect_handle(h_st)
                    if sst["is_reparse"] or not sst["is_dir"] or (sst["dev"], sst["ino"]) != expected_dev_ino:
                        return False, "path_unsafe_in_remove: dev_ino_swapped_during_rename"
                    _rmtree_no_reparse_follow(staging_path)
                finally:
                    kernel32.CloseHandle(h_st)

                _clear_readonly_attr(str(staging_path))
                if not kernel32.RemoveDirectoryW(str(staging_path)):
                    return False, f"remove_staged_worktree_dir_failed: winerr={ctypes.get_last_error()}"
            return True, ""
        except Exception as exc:
            return False, f"remove_staged_worktree_failed: {exc}"

    def acquire_file_lock(lf: TextIO | Any, *, non_blocking: bool = False) -> None:
        import msvcrt

        handle = msvcrt.get_osfhandle(lf.fileno())
        flags = LOCKFILE_EXCLUSIVE_LOCK | (LOCKFILE_FAIL_IMMEDIATELY if non_blocking else 0)
        ov = OVERLAPPED()
        if not kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)):
            err = ctypes.get_last_error()
            if err == ERROR_LOCK_VIOLATION:
                raise BlockingIOError(err, "File lock is already held by another process")
            raise OSError(err, f"LockFileEx failed (winerr={err})")

    def release_file_lock(lf: TextIO | Any) -> None:
        import msvcrt

        handle = msvcrt.get_osfhandle(lf.fileno())
        ov = OVERLAPPED()
        kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))

    def is_pid_alive(pid: Any) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            err = ctypes.get_last_error()
            return err == ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return int(code.value) == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(h)

    def detached_popen_kwargs() -> dict[str, Any]:
        # 注意：Windows 上严禁同时传 DETACHED_PROCESS 与 CREATE_NO_WINDOW（会触发 WinError 87）
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flags}

    def hidden_popen_kwargs() -> dict[str, Any]:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}

else:
    import fcntl

    def is_reparse_point_path(path: str | Path) -> bool:
        try:
            return Path(path).is_symlink()
        except OSError:
            return False

    def win_get_path_dev_ino(path: str | Path) -> str:
        try:
            st = os.lstat(str(path))
            if not stat.S_ISDIR(st.st_mode):
                return "not_dir"
            return f"{st.st_dev}:{st.st_ino}"
        except OSError:
            return "missing"

    def win_get_path_dev_ino_tuple(path: str | Path) -> Optional[tuple[int, int]]:
        try:
            st = os.lstat(str(path))
            return (st.st_dev, st.st_ino)
        except OSError:
            return None

    def acquire_file_lock(lf: TextIO | Any, *, non_blocking: bool = False) -> None:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
        fcntl.flock(lf.fileno(), flags)

    def release_file_lock(lf: TextIO | Any) -> None:
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def is_pid_alive(pid: Any) -> bool:
        if not isinstance(pid, int) or pid <= 1:
            return False
        try:
            wpid, _ = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                return False
        except (ChildProcessError, OSError):
            pass
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    def detached_popen_kwargs() -> dict[str, Any]:
        return {"start_new_session": True}

    def hidden_popen_kwargs() -> dict[str, Any]:
        return {}


@contextmanager
def exclusive_file_lock(lock_path: Path, *, non_blocking: bool = False) -> Iterator[TextIO]:
    """跨平台排他文件锁上下文管理器（POSIX flock / Windows LockFileEx）。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lf:
        acquire_file_lock(lf, non_blocking=non_blocking)
        try:
            yield lf
        finally:
            try:
                release_file_lock(lf)
            except OSError:
                pass
