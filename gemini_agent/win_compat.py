"""Windows 跨平台安全兼容层（零第三方依赖，纯 Python 标准库 + ctypes Win32 API）。

提供与 macOS/POSIX 路径等价的安全原语：
1. NTFS 当前用户独占 Protected DACL（拒绝 Everyone/Users 继承，等价 0700/0600），基于已打开句柄设置与有效 ACE/Owner 核验；
2. 逐级 CreateFileW(FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES, 省略 FILE_SHARE_DELETE,
   FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS) 句柄钉住，参与内核 IoCheckShareAccess 阻断重命名/删除，
   同时拦截 NTFS Symlink 与 Directory Junction（Reparse Point），并复核 (VolumeSerialNumber, FileIndex)、GetFinalPathNameByHandleW 与硬链接数；
3. 基于已打开句柄的递归工作树清理（SetFileInformationByHandle，绝不跟随 Reparse Point，支持安全回滚或真实暂存路径上报）；
4. LockFileEx 单链接普通文件排他锁（防硬链接截断，替代 fcntl.flock）；
5. OpenProcess + GetExitCodeProcess 进程存活探测与 CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW 后台进程参数。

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
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    # Win32 constants
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_LIST_DIRECTORY = 0x0001
    FILE_TRAVERSE = 0x0020
    FILE_READ_ATTRIBUTES = 0x0080
    FILE_WRITE_ATTRIBUTES = 0x0100
    DELETE = 0x00010000
    READ_CONTROL = 0x00020000
    WRITE_DAC = 0x00040000

    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004

    CREATE_NEW = 1
    OPEN_EXISTING = 3
    OPEN_ALWAYS = 4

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
    ERROR_SHARING_VIOLATION = 32
    ERROR_LOCK_VIOLATION = 33
    ERROR_FILE_EXISTS = 80
    ERROR_ALREADY_EXISTS = 183

    LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

    TOKEN_QUERY = 0x0008
    TokenUser = 1
    SE_FILE_OBJECT = 1
    OWNER_SECURITY_INFORMATION = 0x00000001
    DACL_SECURITY_INFORMATION = 0x00000004
    PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
    SE_DACL_PRESENT = 0x0004
    SE_DACL_PROTECTED = 0x1000
    SDDL_REVISION_1 = 1
    AclSizeInformation = 2
    ACCESS_ALLOWED_ACE_TYPE = 0x00
    ACCESS_DENIED_ACE_TYPE = 0x01

    FileBasicInfo = 0
    FileDispositionInfo = 4

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    # Pinning directory access mask: includes FILE_LIST_DIRECTORY | FILE_TRAVERSE so NTFS IoCheckShareAccess
    # enforces our omitted FILE_SHARE_DELETE and blocks concurrent rename/delete with ERROR_SHARING_VIOLATION.
    DIR_PIN_ACCESS = FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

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

    class ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", wintypes.BYTE),
            ("AceFlags", wintypes.BYTE),
            ("AceSize", wintypes.WORD),
        ]

    class FILE_BASIC_INFO(ctypes.Structure):
        _fields_ = [
            ("CreationTime", ctypes.c_longlong),
            ("LastAccessTime", ctypes.c_longlong),
            ("LastWriteTime", ctypes.c_longlong),
            ("ChangeTime", ctypes.c_longlong),
            ("FileAttributes", wintypes.DWORD),
        ]

    class FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [
            ("DeleteFile", ctypes.c_byte),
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
    kernel32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, wintypes.LPVOID]
    kernel32.CreateDirectoryW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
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
    advapi32.IsValidSid.argtypes = [wintypes.LPVOID]
    advapi32.IsValidSid.restype = wintypes.BOOL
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
    advapi32.GetSecurityDescriptorControl.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD
    advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    advapi32.SetSecurityInfo.restype = wintypes.DWORD
    advapi32.GetAclInformation.argtypes = [wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.c_int]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID)]
    advapi32.GetAce.restype = wintypes.BOOL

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
            sid = _sid_ptr_to_string(tu.User.Sid)
            _CACHED_USER_SID = sid
            return sid
        finally:
            kernel32.CloseHandle(token)

    def get_trusted_owner_sids() -> frozenset[str]:
        return frozenset({get_current_user_sid().upper(), "S-1-5-18", "S-1-5-32-544"})

    def get_trusted_sids() -> frozenset[str]:
        # S-1-3-4 (Owner Rights) only grants permissions to the current object owner,
        # which win_verify_private_handle independently verifies is in get_trusted_owner_sids().
        return frozenset({get_current_user_sid().upper(), "S-1-5-18", "S-1-5-32-544", "S-1-3-4"})

    def _sid_ptr_to_string(sid_ptr: Any) -> str:
        if not sid_ptr or not advapi32.IsValidSid(sid_ptr):
            raise PermissionError("Invalid Win32 SID pointer")
        sid_str_ptr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str_ptr)):
            raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
        try:
            return str(sid_str_ptr.value)
        finally:
            kernel32.LocalFree(sid_str_ptr)

    @contextmanager
    def _protected_sd_context(*, is_dir: bool) -> Iterator[wintypes.LPVOID]:
        sid = get_current_user_sid()
        if is_dir:
            sddl = f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        else:
            sddl = f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)"
        sd_ptr = wintypes.LPVOID()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise OSError(ctypes.get_last_error(), "ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
        try:
            yield sd_ptr
        finally:
            kernel32.LocalFree(sd_ptr)

    def is_reparse_point_path(path: str | Path) -> bool:
        """检测路径是否为 NTFS Reparse Point（同时覆盖 Symlink 与 Directory Junction）。"""
        attrs = kernel32.GetFileAttributesW(str(path))
        if attrs == 0xFFFFFFFF:
            return False
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)

    def _strip_win_extended_prefix(raw: str) -> str:
        """严格规范化合法的 Win32 扩展路径前缀（仅接受 \\\\?\\X:\\... 与 \\\\?\\UNC\\server\\share\\...，拒绝 Volume GUID 与设备命名空间）。"""
        if len(raw) > 8 and raw[:8].upper() == "\\\\?\\UNC\\":
            rest = raw[8:]
            if not rest or rest[0] in ("\\", "/"):
                raise PermissionError(f"非法的 Win32 扩展 UNC 路径：{raw}")
            return "\\\\" + rest
        if raw.startswith("\\\\?\\"):
            if len(raw) >= 6 and raw[4].isalpha() and raw[5] == ":" and (len(raw) == 6 or raw[6] in ("\\", "/")):
                return (raw[4:6] + "\\") if len(raw) == 6 else raw[4:]
            raise PermissionError(f"不支持的 Win32 卷或设备命名空间路径：{raw}")
        if raw.startswith("\\\\.\\"):
            raise PermissionError(f"不支持的 Win32 设备命名空间路径：{raw}")
        return raw

    def ensure_no_reparse_in_raw_path(raw_path: str | Path) -> Path:
        """在调用 realpath 解析前逐级检查原始路径链，拒绝任何已存在的符号链接或 Directory Junction 祖先/自身。
        属性查询仅允许明确的 FILE_NOT_FOUND / PATH_NOT_FOUND 继续创建，其余错误一律 fail-closed 拒绝。
        """
        raw_clean = _strip_win_extended_prefix(str(raw_path).strip())
        expanded = Path(raw_clean).expanduser()
        abs_path = Path(os.path.abspath(str(expanded)))
        parts = abs_path.parts
        if not parts:
            return abs_path
        cur = Path(parts[0])
        for part in parts[1:]:
            cur = cur / part
            attrs = kernel32.GetFileAttributesW(str(cur))
            if attrs == 0xFFFFFFFF:
                err = ctypes.get_last_error()
                if err in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
                    break
                raise PermissionError(err, f"原始路径属性核验失败，拒绝继续访问 ({cur}): winerr={err}")
            if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                raise PermissionError(f"拒绝通过符号链接或 Junction 访问私有路径：{cur} (raw={raw_path})")
        return abs_path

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

    def win_get_final_path_by_handle(handle: int) -> str:
        """获取已打开句柄的内核规范路径（剥离 \\\\?\\ 前缀）。"""
        needed = kernel32.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if needed == 0:
            err = ctypes.get_last_error()
            raise OSError(err, f"GetFinalPathNameByHandleW(size) failed (winerr={err})")
        buf = ctypes.create_unicode_buffer(int(needed) + 2)
        written = kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
        if written == 0 or written >= len(buf):
            err = ctypes.get_last_error()
            raise OSError(err, f"GetFinalPathNameByHandleW failed (winerr={err})")
        raw = str(buf.value)
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[len("\\\\?\\UNC\\"):]
        if raw.startswith("\\\\?\\"):
            return raw[4:]
        return raw

    def _norm_dir_for_parent_cmp(p: str) -> str:
        s = os.path.normcase(p.rstrip("\\/"))
        if len(s) == 2 and s[1] == ":":
            return s + "\\"
        return s

    def _assert_child_final_path(
        parent_final: str,
        child_final: str,
        expected_name: str,
        *,
        child_dev_ino: Optional[tuple[int, int]] = None,
    ) -> None:
        p_norm = _norm_dir_for_parent_cmp(parent_final)
        c_trimmed = child_final.rstrip("\\/")
        c_dir = _norm_dir_for_parent_cmp(os.path.dirname(c_trimmed))
        c_base = os.path.normcase(os.path.basename(c_trimmed))
        if c_dir != p_norm:
            raise PermissionError(
                f"句柄路径归属不匹配：期望父目录 {parent_final!r} 下的 {expected_name!r}，实际为 {child_final!r}"
            )
        if c_base != os.path.normcase(expected_name):
            # 兼容合法 8.3 短文件名别名（如 RUNNER~1），仅在非重解析点且 (dev, ino) 与已打开句柄完全一致时放行！
            if child_dev_ino is not None:
                alias_path = os.path.join(parent_final, expected_name)
                h_alias = kernel32.CreateFileW(
                    alias_path,
                    FILE_READ_ATTRIBUTES,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_alias != INVALID_HANDLE_VALUE:
                    try:
                        ast = win_inspect_handle(h_alias)
                        if not ast["is_reparse"] and (ast["dev"], ast["ino"]) == child_dev_ino:
                            return
                    finally:
                        kernel32.CloseHandle(h_alias)
            raise PermissionError(
                f"句柄路径归属不匹配：期望父目录 {parent_final!r} 下的 {expected_name!r}，实际为 {child_final!r}"
            )

    def win_verify_private_handle(
        handle: int,
        *,
        is_dir: bool,
        require_protected: bool = False,
        require_single_link: bool = True,
        label: str = "",
    ) -> dict[str, Any]:
        """在已打开句柄上严格核验：非 Reparse Point、预期对象类型、单硬链接、受信 Owner SID 及仅受信主体 DACL。"""
        st = win_inspect_handle(handle)
        target_desc = label or f"handle({handle})"
        if st["is_reparse"]:
            raise PermissionError(f"拒绝访问符号链接或 Reparse Point：{target_desc}")
        if is_dir:
            if not st["is_dir"]:
                raise PermissionError(f"不是目录：{target_desc}")
        else:
            if st["is_dir"]:
                raise PermissionError(f"不是普通文件（实际为目录）：{target_desc}")
            if st["file_type"] != FILE_TYPE_DISK:
                raise PermissionError(f"不是磁盘普通文件（file_type={st['file_type']}）：{target_desc}")
            if require_single_link and st["nlink"] != 1:
                raise PermissionError(f"拒绝使用多硬链接私有文件（nlink={st['nlink']}）：{target_desc}")

        owner_ptr = wintypes.LPVOID()
        dacl_ptr = wintypes.LPVOID()
        sd_ptr = wintypes.LPVOID()
        err = advapi32.GetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_ptr),
            None,
            ctypes.byref(dacl_ptr),
            None,
            ctypes.byref(sd_ptr),
        )
        if err != 0:
            raise PermissionError(err, f"GetSecurityInfo failed for {target_desc} (winerr={err})")
        try:
            trusted_owners = get_trusted_owner_sids()
            trusted_aces = get_trusted_sids()
            owner_sid = _sid_ptr_to_string(owner_ptr).upper()
            if owner_sid not in trusted_owners:
                raise PermissionError(f"私有对象所有者不受信任（owner={owner_sid}）：{target_desc}")

            ctrl = wintypes.WORD(0)
            rev = wintypes.DWORD(0)
            if not advapi32.GetSecurityDescriptorControl(sd_ptr, ctypes.byref(ctrl), ctypes.byref(rev)):
                raise OSError(ctypes.get_last_error(), f"GetSecurityDescriptorControl failed for {target_desc}")
            if not (ctrl.value & SE_DACL_PRESENT) or not dacl_ptr.value:
                raise PermissionError(f"私有对象缺少有效 DACL（NULL DACL 不安全）：{target_desc}")
            if require_protected and not (ctrl.value & SE_DACL_PROTECTED):
                raise PermissionError(f"私有对象 DACL 未开启继承保护（SE_DACL_PROTECTED）：{target_desc}")

            acl_info = ACL_SIZE_INFORMATION()
            if not advapi32.GetAclInformation(
                dacl_ptr, ctypes.byref(acl_info), ctypes.sizeof(acl_info), AclSizeInformation
            ):
                raise OSError(ctypes.get_last_error(), f"GetAclInformation failed for {target_desc}")
            if acl_info.AceCount == 0:
                raise PermissionError(f"私有对象 DACL 为空：{target_desc}")

            cur_user_sid = get_current_user_sid().upper()
            for idx in range(int(acl_info.AceCount)):
                ace_ptr = wintypes.LPVOID()
                if not advapi32.GetAce(dacl_ptr, idx, ctypes.byref(ace_ptr)):
                    raise OSError(ctypes.get_last_error(), f"GetAce({idx}) failed for {target_desc}")
                hdr = ctypes.cast(ace_ptr, ctypes.POINTER(ACE_HEADER)).contents
                if hdr.AceType == ACCESS_ALLOWED_ACE_TYPE:
                    if hdr.AceSize < 12:
                        raise PermissionError(f"私有对象包含畸形 ALLOW ACE：{target_desc}")
                    sid_addr = int(ctypes.cast(ace_ptr, ctypes.c_void_p).value or 0) + 8
                    ace_sid = _sid_ptr_to_string(wintypes.LPVOID(sid_addr)).upper()
                    if ace_sid not in trusted_aces:
                        raise PermissionError(f"私有对象包含非授权主体权限（SID={ace_sid}）：{target_desc}")
                elif hdr.AceType == ACCESS_DENIED_ACE_TYPE:
                    if hdr.AceSize >= 12:
                        sid_addr = int(ctypes.cast(ace_ptr, ctypes.c_void_p).value or 0) + 8
                        ace_sid = _sid_ptr_to_string(wintypes.LPVOID(sid_addr)).upper()
                        if ace_sid == cur_user_sid:
                            raise PermissionError(f"私有对象包含拒绝当前用户的 DENY ACE：{target_desc}")
                else:
                    raise PermissionError(f"私有对象包含不受支持的 ACE 类型（type={hdr.AceType}）：{target_desc}")
            return st
        finally:
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr)

    def _verify_handle_owner_trusted(handle: int, *, label: str = "") -> dict[str, Any]:
        st = win_inspect_handle(handle)
        target_desc = label or f"handle({handle})"
        if st["is_reparse"]:
            raise PermissionError(f"拒绝修改符号链接或 Reparse Point 权限：{target_desc}")
        owner_ptr = wintypes.LPVOID()
        sd_ptr = wintypes.LPVOID()
        err = advapi32.GetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION,
            ctypes.byref(owner_ptr),
            None,
            None,
            None,
            ctypes.byref(sd_ptr),
        )
        if err != 0:
            raise PermissionError(err, f"GetSecurityInfo(owner) failed for {target_desc} (winerr={err})")
        try:
            owner_sid = _sid_ptr_to_string(owner_ptr).upper()
            if owner_sid not in get_trusted_owner_sids():
                raise PermissionError(f"拒绝修改非信任所有者对象的权限（owner={owner_sid}）：{target_desc}")
            return st
        finally:
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr)

    def _apply_protected_dacl_handle(handle: int, *, is_dir: bool, label: str = "") -> None:
        """在已打开且核验身份/所有者的句柄上应用受保护私有 DACL，并复核生效结果。"""
        st = _verify_handle_owner_trusted(handle, label=label)
        target_desc = label or f"handle({handle})"
        if is_dir and not st["is_dir"]:
            raise PermissionError(f"目标句柄不是目录：{target_desc}")
        if not is_dir:
            if st["is_dir"] or st["file_type"] != FILE_TYPE_DISK:
                raise PermissionError(f"目标句柄不是普通磁盘文件：{target_desc}")
            if st["nlink"] != 1:
                raise PermissionError(f"拒绝修改多硬链接文件权限（nlink={st['nlink']}）：{target_desc}")
        with _protected_sd_context(is_dir=is_dir) as sd_ptr:
            present = wintypes.BOOL(False)
            dacl = wintypes.LPVOID()
            defaulted = wintypes.BOOL(False)
            if not advapi32.GetSecurityDescriptorDacl(
                sd_ptr, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
            ):
                raise OSError(ctypes.get_last_error(), f"GetSecurityDescriptorDacl failed for {target_desc}")
            sec_info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            err = advapi32.SetSecurityInfo(handle, SE_FILE_OBJECT, sec_info, None, None, dacl, None)
            if err != 0:
                raise PermissionError(err, f"SetSecurityInfo failed for {target_desc} (winerr={err})")
        # NTFS 将所有继承 ACE 直接物化在对象 DACL 中，复核有效 ACE 集合仅含受信主体（兼容受限令牌沙箱环境）
        win_verify_private_handle(handle, is_dir=is_dir, require_protected=False, label=target_desc)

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

    def _create_private_dir_once(target: Path) -> None:
        with _protected_sd_context(is_dir=True) as sd_ptr:
            sa = SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = sd_ptr
            sa.bInheritHandle = False
            if not kernel32.CreateDirectoryW(str(target), ctypes.byref(sa)):
                err = ctypes.get_last_error()
                if err != ERROR_ALREADY_EXISTS:
                    raise OSError(err, f"CreateDirectoryW failed for {target} (winerr={err})")

    def _open_ancestor_dir_for_chain(
        target: Path | str,
        *,
        require_pin: bool,
        extra_access: int = 0,
    ) -> tuple[int, bool, dict[str, Any]]:
        """打开祖先或末端目录句柄：优先使用 DIR_PIN_ACCESS（省略 FILE_SHARE_DELETE）钉住；
        仅当非末端系统/沙箱遍历祖先因缺少 FILE_LIST_DIRECTORY 返回 ERROR_ACCESS_DENIED 时，
        降级为 FILE_READ_ATTRIBUTES | FILE_FLAG_OPEN_REPARSE_POINT 句柄并记录 (dev, ino) 供末端打开后二次复核。
        """
        h = kernel32.CreateFileW(
            str(target),
            DIR_PIN_ACCESS | extra_access,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h != INVALID_HANDLE_VALUE:
            try:
                st = win_inspect_handle(h)
                if st["is_reparse"] or not st["is_dir"]:
                    raise PermissionError(f"路径分量不是真实目录（疑似 Reparse Point）：{target}")
                return h, True, st
            except BaseException:
                kernel32.CloseHandle(h)
                raise

        err = ctypes.get_last_error()
        if require_pin or extra_access != 0 or err != ERROR_ACCESS_DENIED:
            raise PermissionError(err, f"无法安全钉住目录路径分量 ({target}): winerr={err}")

        h_ro = kernel32.CreateFileW(
            str(target),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h_ro == INVALID_HANDLE_VALUE:
            err2 = ctypes.get_last_error()
            raise PermissionError(err2, f"无法核验遍历祖先目录 ({target}): winerr={err2}")
        try:
            st_ro = win_inspect_handle(h_ro)
            if st_ro["is_reparse"] or not st_ro["is_dir"]:
                raise PermissionError(f"遍历祖先不是真实目录（疑似 Reparse Point）：{target}")
            return h_ro, False, st_ro
        except BaseException:
            kernel32.CloseHandle(h_ro)
            raise

    def _reverify_unpinned_ancestors_and_final_path(
        unpinned_ancestors: list[tuple[str, tuple[int, int]]],
        leaf_handle: int,
        expected_parent_final: str,
        expected_leaf_name: str,
        expected_abs_target: Path,
    ) -> str:
        """在末端句柄已打开/钉住的状态下，核验其父子归属、原始路径对应的对象 (dev, ino) 身份（兼容 \\\\?\\ 与 8.3 合法别名）
        及所有只读遍历祖先的 (dev, ino) 均未发生重解析替换。
        """
        leaf_st = win_inspect_handle(leaf_handle)
        if leaf_st["is_reparse"]:
            raise PermissionError(f"私有路径末端已变为重解析点：{expected_abs_target}")
        leaf_di = (leaf_st["dev"], leaf_st["ino"])
        leaf_final = win_get_final_path_by_handle(leaf_handle)
        _assert_child_final_path(expected_parent_final, leaf_final, expected_leaf_name, child_dev_ino=leaf_di)

        h_raw = kernel32.CreateFileW(
            str(expected_abs_target),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h_raw == INVALID_HANDLE_VALUE:
            err_r = ctypes.get_last_error()
            raise PermissionError(err_r, f"复核原始私有路径身份失败 ({expected_abs_target}): winerr={err_r}")
        try:
            rst = win_inspect_handle(h_raw)
            if rst["is_reparse"] or (rst["dev"], rst["ino"]) != leaf_di:
                raise PermissionError(
                    f"私有路径末端句柄与原始路径对象身份不一致（疑似祖先被替换）：expected={expected_abs_target}, actual={leaf_final}"
                )
        finally:
            kernel32.CloseHandle(h_raw)

        for raw_anc, exp_id in unpinned_ancestors:
            h_chk = kernel32.CreateFileW(
                raw_anc,
                FILE_READ_ATTRIBUTES,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                None,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if h_chk == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                raise PermissionError(err, f"复核遍历祖先目录失败 ({raw_anc}): winerr={err}")
            try:
                cst = win_inspect_handle(h_chk)
                if cst["is_reparse"] or not cst["is_dir"] or (cst["dev"], cst["ino"]) != exp_id:
                    raise PermissionError(f"检测到遍历祖先目录身份变化或重解析替换：{raw_anc}")
            finally:
                kernel32.CloseHandle(h_chk)
        return leaf_final

    def ensure_win_private_dir(path: Path) -> Path:
        """从盘符根逐级验证并钉住可列举祖先目录句柄（省略 FILE_SHARE_DELETE 并拒绝任何 Reparse Point），
        在末端句柄打开且全链身份一致的前提下应用与复核独占 Protected DACL。
        """
        abs_target = ensure_no_reparse_in_raw_path(path)
        parts = abs_target.parts
        if not parts:
            raise PermissionError(f"非法私有目录路径：{path}")

        pinned_handles: list[int] = []
        unpinned_ancestors: list[tuple[str, tuple[int, int]]] = []
        try:
            anchor = parts[0]
            is_root_leaf = len(parts) == 1
            h_anchor, anchor_pinned, ast = _open_ancestor_dir_for_chain(
                anchor,
                require_pin=is_root_leaf,
                extra_access=(READ_CONTROL | WRITE_DAC) if is_root_leaf else 0,
            )
            pinned_handles.append(h_anchor)
            if not anchor_pinned:
                unpinned_ancestors.append((str(anchor), (ast["dev"], ast["ino"])))
            cur_final = win_get_final_path_by_handle(h_anchor)

            rel_parts = parts[1:]
            for idx, part in enumerate(rel_parts):
                is_leaf = idx == (len(rel_parts) - 1)
                nxt = Path(cur_final) / part
                attrs = kernel32.GetFileAttributesW(str(nxt))
                if attrs == 0xFFFFFFFF:
                    err = ctypes.get_last_error()
                    if err not in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
                        raise PermissionError(err, f"检查路径分量失败 ({nxt}): winerr={err}")
                    if is_leaf:
                        _create_private_dir_once(nxt)
                    else:
                        if not kernel32.CreateDirectoryW(str(nxt), None):
                            cerr = ctypes.get_last_error()
                            if cerr != ERROR_ALREADY_EXISTS:
                                raise PermissionError(cerr, f"创建中间目录失败 ({nxt}): winerr={cerr}")
                elif attrs & FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError(f"拒绝通过符号链接或 Junction 访问私有目录：{nxt}")

                h_cur, cur_pinned, cst = _open_ancestor_dir_for_chain(
                    nxt,
                    require_pin=is_leaf,
                    extra_access=(READ_CONTROL | WRITE_DAC) if is_leaf else 0,
                )
                pinned_handles.append(h_cur)
                if not cur_pinned:
                    unpinned_ancestors.append((str(nxt), (cst["dev"], cst["ino"])))
                nxt_final = win_get_final_path_by_handle(h_cur)
                _assert_child_final_path(cur_final, nxt_final, part, child_dev_ino=(cst["dev"], cst["ino"]))
                if is_leaf:
                    _reverify_unpinned_ancestors_and_final_path(unpinned_ancestors, h_cur, cur_final, part, abs_target)
                    _apply_protected_dacl_handle(h_cur, is_dir=True, label=nxt_final)
                cur_final = nxt_final
            return Path(cur_final)
        finally:
            for h in reversed(pinned_handles):
                try:
                    kernel32.CloseHandle(h)
                except Exception:
                    pass

    def restrict_win_file_acl(path: Path) -> None:
        abs_target = ensure_no_reparse_in_raw_path(path)
        h = kernel32.CreateFileW(
            str(abs_target),
            READ_CONTROL | WRITE_DAC | FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            if err in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
                raise FileNotFoundError(err, f"私有文件已不存在 ({abs_target}): winerr={err}")
            raise PermissionError(err, f"无法安全打开私有文件 {abs_target} (winerr={err})")
        try:
            _apply_protected_dacl_handle(h, is_dir=False, label=str(abs_target))
        finally:
            kernel32.CloseHandle(h)

    def win_copy_file_dacl(src_path: Path, dst_path: Path) -> None:
        """从已有普通非重解析文件复制 DACL（含 SE_DACL_PROTECTED 状态）到新临时文件句柄。"""
        h_src = kernel32.CreateFileW(
            str(src_path),
            READ_CONTROL | FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h_src == INVALID_HANDLE_VALUE:
            return
        try:
            st_src = win_inspect_handle(h_src)
            if st_src["is_reparse"] or st_src["is_dir"] or st_src["file_type"] != FILE_TYPE_DISK:
                raise PermissionError(f"源配置文件不是合法普通文件：{src_path}")
            dacl_ptr = wintypes.LPVOID()
            sd_ptr = wintypes.LPVOID()
            err = advapi32.GetSecurityInfo(
                h_src,
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                None,
                None,
                ctypes.byref(dacl_ptr),
                None,
                ctypes.byref(sd_ptr),
            )
            if err != 0:
                raise PermissionError(err, f"读取源文件 DACL 失败 ({src_path}): winerr={err}")
            try:
                ctrl = wintypes.WORD(0)
                rev = wintypes.DWORD(0)
                if not advapi32.GetSecurityDescriptorControl(sd_ptr, ctypes.byref(ctrl), ctypes.byref(rev)):
                    raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorControl failed")
                if not (ctrl.value & SE_DACL_PRESENT) or not dacl_ptr.value:
                    return
                protect_flag = (
                    PROTECTED_DACL_SECURITY_INFORMATION
                    if (ctrl.value & SE_DACL_PROTECTED)
                    else UNPROTECTED_DACL_SECURITY_INFORMATION
                )
                h_dst = kernel32.CreateFileW(
                    str(dst_path),
                    READ_CONTROL | WRITE_DAC | FILE_READ_ATTRIBUTES,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_dst == INVALID_HANDLE_VALUE:
                    err2 = ctypes.get_last_error()
                    raise PermissionError(err2, f"打开目标临时文件设置 DACL 失败 ({dst_path}): winerr={err2}")
                try:
                    st_dst = win_inspect_handle(h_dst)
                    if st_dst["is_reparse"] or st_dst["is_dir"] or st_dst["file_type"] != FILE_TYPE_DISK or st_dst["nlink"] != 1:
                        raise PermissionError(f"目标临时文件安全属性异常：{dst_path}")
                    err3 = advapi32.SetSecurityInfo(
                        h_dst, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION | protect_flag, None, None, dacl_ptr, None
                    )
                    if err3 != 0:
                        raise PermissionError(err3, f"复制源文件 DACL 失败 ({dst_path}): winerr={err3}")
                finally:
                    kernel32.CloseHandle(h_dst)
            finally:
                if sd_ptr.value:
                    kernel32.LocalFree(sd_ptr)
        finally:
            kernel32.CloseHandle(h_src)

    def win_create_private_temp_file(parent_dir: Path, prefix: str, suffix: str) -> tuple[int, Path]:
        """在创建瞬间即通过 SECURITY_ATTRIBUTES 注入受保护独占 DACL (SE_DACL_PROTECTED)，返回 (crt_fd, tmp_path)。"""
        parent_dir.mkdir(parents=True, exist_ok=True)
        with _protected_sd_context(is_dir=False) as sd_ptr:
            sa = SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = sd_ptr
            sa.bInheritHandle = False
            for attempt in range(32):
                cand = parent_dir / f"{prefix}{os.getpid()}.{time.time_ns()}.{attempt}{suffix}"
                h = kernel32.CreateFileW(
                    str(cand),
                    GENERIC_READ | GENERIC_WRITE | READ_CONTROL | FILE_READ_ATTRIBUTES,
                    0,
                    ctypes.byref(sa),
                    CREATE_NEW,
                    FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h == INVALID_HANDLE_VALUE:
                    err = ctypes.get_last_error()
                    if err in (ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS):
                        continue
                    raise OSError(err, f"CreateFileW(private temp) failed for {cand} (winerr={err})")
                transferred = False
                try:
                    win_verify_private_handle(h, is_dir=False, require_protected=True, label=str(cand))
                    fd = msvcrt.open_osfhandle(int(h), os.O_RDWR | os.O_BINARY)
                    transferred = True
                    return fd, cand
                except BaseException:
                    if not transferred:
                        kernel32.CloseHandle(h)
                    try:
                        kernel32.DeleteFileW(str(cand))
                    except Exception:
                        pass
                    raise
        raise OSError("Failed to allocate unique private temp file")

    def win_read_private_file_bytes(
        path: Path,
        *,
        max_bytes: int = 2 * 1024 * 1024,
        require_protected: bool = False,
        require_single_link: bool = True,
    ) -> bytes:
        """在同一条钉住父目录链与同一个文件句柄上原子完成：原始路径无重解析点校验 + Owner/DACL/单链接校验 + 内容读取，
        彻底消除 verify_win_private_path 与 read_bytes/read_text 分离造成的 TOCTOU 窗口。
        """
        abs_target = ensure_no_reparse_in_raw_path(path)
        parts = abs_target.parts
        if len(parts) < 2:
            raise PermissionError(f"非法私有文件路径：{path}")
        anchor = parts[0]
        dir_parts = parts[1:-1]
        file_name = parts[-1]

        dir_handles: list[int] = []
        unpinned_ancestors: list[tuple[str, tuple[int, int]]] = []
        try:
            parent_is_anchor = len(dir_parts) == 0
            h_anc, anc_pinned, ast = _open_ancestor_dir_for_chain(
                anchor,
                require_pin=parent_is_anchor,
                extra_access=READ_CONTROL if parent_is_anchor else 0,
            )
            dir_handles.append(h_anc)
            if not anc_pinned:
                unpinned_ancestors.append((str(anchor), (ast["dev"], ast["ino"])))
            cur_final = win_get_final_path_by_handle(h_anc)
            if parent_is_anchor:
                win_verify_private_handle(h_anc, is_dir=True, require_protected=False, label=cur_final)

            for idx, part in enumerate(dir_parts):
                is_parent = idx == (len(dir_parts) - 1)
                nxt = Path(cur_final) / part
                h_dir, dir_pinned, dst = _open_ancestor_dir_for_chain(
                    nxt,
                    require_pin=is_parent,
                    extra_access=READ_CONTROL if is_parent else 0,
                )
                dir_handles.append(h_dir)
                if not dir_pinned:
                    unpinned_ancestors.append((str(nxt), (dst["dev"], dst["ino"])))
                nxt_final = win_get_final_path_by_handle(h_dir)
                _assert_child_final_path(cur_final, nxt_final, part, child_dev_ino=(dst["dev"], dst["ino"]))
                if is_parent:
                    win_verify_private_handle(h_dir, is_dir=True, require_protected=False, label=nxt_final)
                cur_final = nxt_final

            target = Path(cur_final) / file_name
            h = kernel32.CreateFileW(
                str(target),
                GENERIC_READ | READ_CONTROL | FILE_READ_ATTRIBUTES,
                FILE_SHARE_READ,
                None,
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if h == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                raise PermissionError(err, f"无法安全打开私有文件 ({abs_target}): winerr={err}")
            try:
                target_final = _reverify_unpinned_ancestors_and_final_path(
                    unpinned_ancestors, h, cur_final, file_name, abs_target
                )
                st = win_verify_private_handle(
                    h,
                    is_dir=False,
                    require_protected=require_protected,
                    require_single_link=require_single_link,
                    label=target_final,
                )
                if st["size"] > max_bytes:
                    raise ValueError(f"私有文件体积超过上限 ({st['size']} > {max_bytes} bytes): {abs_target}")
                chunks: list[bytes] = []
                total = 0
                buf = ctypes.create_string_buffer(65536)
                read_n = wintypes.DWORD(0)
                while True:
                    if not kernel32.ReadFile(h, buf, 65536, ctypes.byref(read_n), None):
                        err2 = ctypes.get_last_error()
                        raise OSError(err2, f"读取私有文件失败 ({abs_target}): winerr={err2}")
                    if read_n.value == 0:
                        break
                    total += int(read_n.value)
                    if total > max_bytes:
                        raise ValueError(f"读取私有文件时体积超过上限 ({max_bytes} bytes): {abs_target}")
                    chunks.append(buf.raw[: read_n.value])
                return b"".join(chunks)
            finally:
                kernel32.CloseHandle(h)
        finally:
            for hd in reversed(dir_handles):
                try:
                    kernel32.CloseHandle(hd)
                except Exception:
                    pass

    def verify_win_private_path(
        path: Path,
        *,
        is_dir: bool,
        require_protected: bool = False,
    ) -> None:
        abs_target = ensure_no_reparse_in_raw_path(path)
        flags = FILE_FLAG_OPEN_REPARSE_POINT | (FILE_FLAG_BACKUP_SEMANTICS if is_dir else 0)
        h = kernel32.CreateFileW(
            str(abs_target),
            READ_CONTROL | FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            flags,
            None,
        )
        if h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            if err in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
                raise FileNotFoundError(err, f"私有路径已不存在 ({abs_target}): winerr={err}")
            raise PermissionError(err, f"无法打开私有路径进行核验 ({abs_target}): winerr={err}")
        try:
            win_verify_private_handle(h, is_dir=is_dir, require_protected=require_protected, label=str(abs_target))
        finally:
            kernel32.CloseHandle(h)

    def _reverify_pinned_chain(
        handles: list[int],
        expected_dev_inos: list[tuple[int, int]],
        parts: tuple[str, ...],
    ) -> str:
        """复核整条钉住目录句柄链的 (dev, ino) 与父子规范路径包含关系，返回末端目录内核规范路径。"""
        prev_final = ""
        for idx, h in enumerate(handles):
            st = win_inspect_handle(h)
            if st["is_reparse"] or not st["is_dir"]:
                raise ValueError(f"钉住目录链第 {idx} 级已变为异常对象")
            if (st["dev"], st["ino"]) != expected_dev_inos[idx]:
                raise ValueError(f"钉住目录链第 {idx} 级身份不一致")
            cur_final = win_get_final_path_by_handle(h)
            if idx > 0:
                _assert_child_final_path(prev_final, cur_final, parts[idx - 1])
            prev_final = cur_final
        return prev_final

    @contextmanager
    def win_open_pinned_dir_chain(
        root_dir: Path,
        dir_parts: tuple[str, ...],
        *,
        create_missing: bool = False,
        expected_root_dev_ino: Optional[tuple[int, int]] = None,
        expected_chain_dev_inos: Optional[tuple[tuple[int, int], ...]] = None,
        private_from_idx: Optional[int] = None,
    ) -> Iterator[tuple[Path, tuple[tuple[int, int], ...]]]:
        """逐级以 CreateFileW(DIR_PIN_ACCESS, 省略 FILE_SHARE_DELETE, BACKUP_SEMANTICS|OPEN_REPARSE_POINT) 钉住目录句柄，
        通过内核共享冲突阻断句柄持有期内的重命名/删除/Junction 替换，并支持应用自有子目录的受保护 DACL 创建与核验。
        """
        if expected_chain_dev_inos is not None and len(expected_chain_dev_inos) != 1 + len(dir_parts):
            raise ValueError(
                f"IPC 目录链校验长度不匹配：期望 {len(expected_chain_dev_inos)} 级，实际路径 {1 + len(dir_parts)} 级 ({root_dir})"
            )
        handles: list[int] = []
        observed: list[tuple[int, int]] = []
        try:
            if is_reparse_point_path(root_dir):
                raise ValueError(f"拒绝使用符号链接或 Junction 作为信任根目录：{root_dir}")
            cur_str = os.path.realpath(str(root_dir))
            root_priv = private_from_idx is not None and private_from_idx <= 0
            root_access = DIR_PIN_ACCESS | (READ_CONTROL if root_priv else 0) | (WRITE_DAC if (root_priv and create_missing) else 0)
            h_root = kernel32.CreateFileW(
                cur_str,
                root_access,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if h_root == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                raise ValueError(f"安全打开根目录失败 ({cur_str}): winerr={err}")
            handles.append(h_root)
            rst = win_inspect_handle(h_root)
            if rst["is_reparse"] or not rst["is_dir"]:
                raise ValueError(f"信任根目录为 Reparse Point 或非目录：{cur_str}")
            if root_priv:
                win_verify_private_handle(h_root, is_dir=True, require_protected=False, label=cur_str)
            root_di = (rst["dev"], rst["ino"])
            exp_root = expected_chain_dev_inos[0] if expected_chain_dev_inos is not None else expected_root_dev_ino
            if exp_root is not None and root_di != exp_root:
                raise ValueError(f"信任根目录身份已变化：{root_dir}")
            observed.append(root_di)
            cur = Path(win_get_final_path_by_handle(h_root))

            for idx, part in enumerate(dir_parts, start=1):
                if not part or part in (".", "..") or "/" in part or "\\" in part or ":" in part:
                    raise ValueError(f"非法路径分量：{part!r}")
                nxt = cur / part
                is_priv = private_from_idx is not None and idx >= private_from_idx
                if create_missing and not nxt.exists() and not is_reparse_point_path(nxt):
                    try:
                        if is_priv:
                            _create_private_dir_once(nxt)
                        else:
                            os.mkdir(str(nxt))
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        raise ValueError(f"安全创建中间目录失败 ({part}): {exc}") from exc

                part_access = DIR_PIN_ACCESS | (READ_CONTROL if is_priv else 0) | (WRITE_DAC if (is_priv and create_missing) else 0)
                h_nxt = kernel32.CreateFileW(
                    str(nxt),
                    part_access,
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
                nxt_final = win_get_final_path_by_handle(h_nxt)
                _assert_child_final_path(str(cur), nxt_final, part)
                if is_priv:
                    if create_missing:
                        # 对已有或新建的 IPC 私有目录：先确认所有者受信，若继承了旧宽松权限则立即在句柄上收紧为 Protected DACL
                        try:
                            win_verify_private_handle(
                                h_nxt,
                                is_dir=True,
                                require_protected=(idx == private_from_idx),
                                label=nxt_final,
                            )
                        except PermissionError:
                            _apply_protected_dacl_handle(h_nxt, is_dir=True, label=nxt_final)
                    else:
                        win_verify_private_handle(
                            h_nxt,
                            is_dir=True,
                            require_protected=False,
                            label=nxt_final,
                        )
                part_di = (nst["dev"], nst["ino"])
                if expected_chain_dev_inos is not None and part_di != expected_chain_dev_inos[idx]:
                    raise ValueError(f"IPC 中间目录身份已被替换 ({part})：{root_dir}")
                observed.append(part_di)
                cur = Path(nxt_final)

            final_dir = Path(_reverify_pinned_chain(handles, observed, dir_parts))
            yield final_dir, tuple(observed)
        finally:
            for h in reversed(handles):
                try:
                    kernel32.CloseHandle(h)
                except Exception:
                    pass

    def win_atomic_write_in_pinned_dir(
        target_dir: Path,
        filename: str,
        data: bytes,
        *,
        restrict_acl: bool = True,
    ) -> None:
        """在已被句柄钉住的目标目录内通过 CREATE_NEW（创建起即带受保护 DACL）+ FlushFileBuffers + MoveFileExW 原子写入文件。"""
        if not filename or filename in (".", "..") or "/" in filename or "\\" in filename or ":" in filename:
            raise ValueError(f"非法文件名：{filename!r}")
        tmp_name = f".{filename}.{os.getpid()}.{time.time_ns()}.tmp"
        tmp_path = target_dir / tmp_name
        dst_path = target_dir / filename

        if restrict_acl:
            with _protected_sd_context(is_dir=False) as sd_ptr:
                sa = SECURITY_ATTRIBUTES()
                sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
                sa.lpSecurityDescriptor = sd_ptr
                sa.bInheritHandle = False
                h = kernel32.CreateFileW(
                    str(tmp_path),
                    GENERIC_WRITE | READ_CONTROL | WRITE_DAC | FILE_READ_ATTRIBUTES,
                    0,
                    ctypes.byref(sa),
                    CREATE_NEW,
                    FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
        else:
            h = kernel32.CreateFileW(
                str(tmp_path),
                GENERIC_WRITE | FILE_READ_ATTRIBUTES,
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
            tmp_final = win_get_final_path_by_handle(h)
            _assert_child_final_path(str(target_dir), tmp_final, tmp_name)
            if restrict_acl:
                win_verify_private_handle(h, is_dir=False, require_protected=True, label=tmp_final)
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
        private_from_idx: Optional[int] = None,
        require_private_file: bool = False,
    ) -> bytes:
        with win_open_pinned_dir_chain(
            root_dir,
            dir_parts,
            create_missing=False,
            expected_root_dev_ino=expected_root_dev_ino,
            expected_chain_dev_inos=expected_chain_dev_inos,
            private_from_idx=private_from_idx,
        ) as (pinned_dir, _chain):
            target = pinned_dir / file_name
            access = GENERIC_READ | (READ_CONTROL if require_private_file else 0)
            h = kernel32.CreateFileW(
                str(target),
                access,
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
                target_final = win_get_final_path_by_handle(h)
                _assert_child_final_path(str(pinned_dir), target_final, file_name)
                if require_private_file:
                    st = win_verify_private_handle(
                        h,
                        is_dir=False,
                        require_protected=False,
                        require_single_link=require_single_link,
                        label=str(path),
                    )
                else:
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

    def _clear_readonly_on_handle(handle: int, attrs: int, *, is_dir: bool, nlink: int, label: str) -> None:
        if not (attrs & FILE_ATTRIBUTE_READONLY):
            return
        if not is_dir and nlink != 1:
            raise PermissionError(f"拒绝清除多硬链接文件的只读属性（nlink={nlink}）：{label}")
        new_attrs = attrs & ~FILE_ATTRIBUTE_READONLY
        if new_attrs == 0:
            new_attrs = FILE_ATTRIBUTE_NORMAL
        fbi = FILE_BASIC_INFO()
        fbi.FileAttributes = new_attrs
        if not kernel32.SetFileInformationByHandle(handle, FileBasicInfo, ctypes.byref(fbi), ctypes.sizeof(fbi)):
            err = ctypes.get_last_error()
            raise OSError(err, f"SetFileInformationByHandle(FileBasicInfo) failed for {label} (winerr={err})")

    def _mark_delete_on_handle(handle: int, *, label: str) -> None:
        fdi = FILE_DISPOSITION_INFO()
        fdi.DeleteFile = 1
        if not kernel32.SetFileInformationByHandle(handle, FileDispositionInfo, ctypes.byref(fdi), ctypes.sizeof(fdi)):
            err = ctypes.get_last_error()
            raise OSError(err, f"SetFileInformationByHandle(FileDispositionInfo) failed for {label} (winerr={err})")

    def _rmtree_pinned_handle(
        dir_handle: int,
        dir_final_path: str,
        expected_vol_dev: int,
        deleted_any: list[bool],
    ) -> None:
        """在每一级目录句柄均不共享 FILE_SHARE_DELETE 钉住的前提下安全递归清空：
        - 绝不跟随任何子 Symlink/Junction（仅通过句柄标记删除链接本身）；
        - 每个子项打开时均以 FILE_FLAG_OPEN_REPARSE_POINT 打开并校验 GetFinalPathNameByHandleW 严格落于当前钉住父目录内；
        - 普通文件若需清除只读属性，强制要求 nlink == 1，防止篡改外部硬链接属性。
        """
        with os.scandir(dir_final_path) as it:
            names = [entry.name for entry in it]

        for name in names:
            if name in ("", ".", ".."):
                continue
            child_path = os.path.join(dir_final_path, name)
            # 优先直接以无 FILE_SHARE_DELETE 的目录钉住权限打开（单次打开即可直接用于子目录递归，彻底消除关句柄再重开的替换窗口！）
            h_child = kernel32.CreateFileW(
                child_path,
                DIR_PIN_ACCESS | FILE_WRITE_ATTRIBUTES | DELETE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            opened_pinned_no_share_delete = h_child != INVALID_HANDLE_VALUE
            if not opened_pinned_no_share_delete:
                err_first = ctypes.get_last_error()
                if err_first == ERROR_FILE_NOT_FOUND:
                    continue
                # 仅对不支持目录遍历位的特殊只读普通文件回退属性+删除权限打开（若回退打开结果实为非重解析目录则拒绝递归！）
                h_child = kernel32.CreateFileW(
                    child_path,
                    DELETE | FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_child == INVALID_HANDLE_VALUE:
                    err2 = ctypes.get_last_error()
                    if err2 == ERROR_FILE_NOT_FOUND:
                        continue
                    raise OSError(err2, f"打开待清理子项失败 ({child_path}): winerr={err2}")

            sub_needs_fallback_rmdir = False
            c_final = ""
            try:
                cst = win_inspect_handle(h_child)
                c_final = win_get_final_path_by_handle(h_child)
                _assert_child_final_path(dir_final_path, c_final, name)
                if cst["is_reparse"]:
                    # Reparse Point（Junction 或 Symlink）：绝不进入，仅直接在当前句柄上标记删除重解析点本身
                    if not cst["is_dir"]:
                        _clear_readonly_on_handle(
                            h_child, cst["attrs"], is_dir=False, nlink=cst["nlink"], label=c_final
                        )
                    _mark_delete_on_handle(h_child, label=c_final)
                    deleted_any[0] = True
                elif cst["is_dir"]:
                    if not opened_pinned_no_share_delete:
                        raise PermissionError(f"子目录未能以禁止删除共享模式钉住，拒绝递归清理：{c_final}")
                    if cst["dev"] != expected_vol_dev:
                        raise PermissionError(f"拒绝跨卷递归清理挂载点：{c_final}")
                    # 全程持有同一个 h_child 句柄完成递归清空与自身删除标记，零重开窗口！
                    _rmtree_pinned_handle(h_child, c_final, expected_vol_dev, deleted_any)
                    _clear_readonly_on_handle(
                        h_child, cst["attrs"], is_dir=True, nlink=1, label=c_final
                    )
                    # 严格通过同一已钉住句柄标记删除，绝不关句柄后按路径调用 RemoveDirectoryW（Low #16）
                    _mark_delete_on_handle(h_child, label=c_final)
                    deleted_any[0] = True
                else:
                    if cst["file_type"] != FILE_TYPE_DISK:
                        raise PermissionError(f"拒绝清理非磁盘普通文件：{c_final}")
                    _clear_readonly_on_handle(
                        h_child, cst["attrs"], is_dir=False, nlink=cst["nlink"], label=c_final
                    )
                    _mark_delete_on_handle(h_child, label=c_final)
                    deleted_any[0] = True
            finally:
                kernel32.CloseHandle(h_child)

    def _try_rollback_staged_worktree(
        parent_dir: Path,
        wt_path: Path,
        staging_path: Path,
        expected_dev_ino: tuple[int, int],
    ) -> bool:
        """仅在尚未删除任何子项且原路径空闲、暂存目录身份完全一致时，在钉住的父目录内回滚改名。"""
        if kernel32.GetFileAttributesW(str(wt_path)) != 0xFFFFFFFF:
            return False
        h_chk = kernel32.CreateFileW(
            str(staging_path),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h_chk == INVALID_HANDLE_VALUE:
            return False
        try:
            st = win_inspect_handle(h_chk)
            if st["is_reparse"] or not st["is_dir"] or (st["dev"], st["ino"]) != expected_dev_ino:
                return False
            chk_final = win_get_final_path_by_handle(h_chk)
            _assert_child_final_path(str(parent_dir), chk_final, staging_path.name)
        except Exception:
            return False
        finally:
            kernel32.CloseHandle(h_chk)
        if not kernel32.MoveFileExW(str(staging_path), str(wt_path), MOVEFILE_WRITE_THROUGH):
            return False
        h_rb = kernel32.CreateFileW(
            str(wt_path),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if h_rb == INVALID_HANDLE_VALUE:
            return False
        try:
            rst = win_inspect_handle(h_rb)
            return not rst["is_reparse"] and rst["is_dir"] and (rst["dev"], rst["ino"]) == expected_dev_ino
        finally:
            kernel32.CloseHandle(h_rb)

    def win_remove_worktree_verified(
        mount_path: Path,
        parent_parts: tuple[str, ...],
        wt_name: str,
        staging_name: str,
        expected_dev_ino: tuple[int, int],
    ) -> tuple[bool, str, str]:
        """返回 (ok, error_message, actual_remaining_path)。"""
        fallback_wt = str(mount_path.joinpath(*parent_parts, wt_name))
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
                    return False, f"path_unsafe_in_remove: open_target_failed(winerr={ctypes.get_last_error()})", str(wt_path)
                try:
                    wst = win_inspect_handle(h_wt)
                    if wst["is_reparse"] or not wst["is_dir"]:
                        return False, "path_unsafe_in_remove: target_is_reparse_or_not_dir", str(wt_path)
                    if (wst["dev"], wst["ino"]) != expected_dev_ino:
                        return False, "path_unsafe_in_remove: dev_ino_mismatch_before_rename", str(wt_path)
                    wt_final = win_get_final_path_by_handle(h_wt)
                    _assert_child_final_path(str(parent_dir), wt_final, wt_name)
                finally:
                    kernel32.CloseHandle(h_wt)

                if not kernel32.MoveFileExW(str(wt_path), str(staging_path), MOVEFILE_WRITE_THROUGH):
                    return (
                        False,
                        f"path_unsafe_in_remove: atomic_stage_rename_failed(winerr={ctypes.get_last_error()})",
                        str(wt_path),
                    )

                deleted_any = [False]
                h_st = kernel32.CreateFileW(
                    str(staging_path),
                    DIR_PIN_ACCESS | FILE_WRITE_ATTRIBUTES | DELETE,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if h_st == INVALID_HANDLE_VALUE:
                    open_err = ctypes.get_last_error()
                    rolled = _try_rollback_staged_worktree(parent_dir, wt_path, staging_path, expected_dev_ino)
                    rem = str(wt_path) if rolled else str(staging_path)
                    return False, f"path_unsafe_in_remove: open_staged_failed(winerr={open_err})", rem

                root_deleted_via_handle = False
                st_final = str(staging_path)
                try:
                    sst = win_inspect_handle(h_st)
                    st_final = win_get_final_path_by_handle(h_st)
                    _assert_child_final_path(str(parent_dir), st_final, staging_name)
                    if sst["is_reparse"] or not sst["is_dir"] or (sst["dev"], sst["ino"]) != expected_dev_ino:
                        raise PermissionError("path_unsafe_in_remove: dev_ino_swapped_during_rename")
                    _rmtree_pinned_handle(h_st, st_final, sst["dev"], deleted_any)
                    _clear_readonly_on_handle(h_st, sst["attrs"], is_dir=True, nlink=1, label=st_final)
                    # 严格在同一钉住句柄上标记删除，失败则保留暂存目录并如实返回剩余路径（Low #16）
                    _mark_delete_on_handle(h_st, label=st_final)
                    deleted_any[0] = True
                except Exception as exc:
                    kernel32.CloseHandle(h_st)
                    h_st = INVALID_HANDLE_VALUE
                    rem = str(staging_path)
                    if not deleted_any[0]:
                        if _try_rollback_staged_worktree(parent_dir, wt_path, staging_path, expected_dev_ino):
                            rem = str(wt_path)
                    return False, f"remove_staged_worktree_failed: {exc}", rem
                finally:
                    if h_st != INVALID_HANDLE_VALUE:
                        kernel32.CloseHandle(h_st)
            return True, "", ""
        except Exception as exc:
            return False, f"remove_staged_worktree_failed: {exc}", fallback_wt

    def _lock_raw_handle(handle: int, *, non_blocking: bool = False) -> None:
        flags = LOCKFILE_EXCLUSIVE_LOCK | (LOCKFILE_FAIL_IMMEDIATELY if non_blocking else 0)
        ov = OVERLAPPED()
        if not kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)):
            err = ctypes.get_last_error()
            if err == ERROR_LOCK_VIOLATION:
                raise BlockingIOError(err, "File lock is already held by another process")
            raise OSError(err, f"LockFileEx failed (winerr={err})")

    def win_open_locked_instance_file(
        lock_path: Path,
        *,
        non_blocking: bool = True,
        restrict_acl: bool = True,
    ) -> TextIO:
        """以 CreateFileW(FILE_FLAG_OPEN_REPARSE_POINT) 打开单链接普通锁文件、收紧 DACL 并加锁，彻底阻断硬链接截断。"""
        abs_lock = ensure_no_reparse_in_raw_path(lock_path)
        abs_lock.parent.mkdir(parents=True, exist_ok=True)
        access = GENERIC_READ | GENERIC_WRITE | FILE_READ_ATTRIBUTES | (READ_CONTROL | WRITE_DAC if restrict_acl else 0)
        if restrict_acl:
            with _protected_sd_context(is_dir=False) as sd_ptr:
                sa = SECURITY_ATTRIBUTES()
                sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
                sa.lpSecurityDescriptor = sd_ptr
                sa.bInheritHandle = False
                h = kernel32.CreateFileW(
                    str(abs_lock),
                    access,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    ctypes.byref(sa),
                    OPEN_ALWAYS,
                    FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
        else:
            h = kernel32.CreateFileW(
                str(abs_lock),
                access,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_ALWAYS,
                FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
        if h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise PermissionError(err, f"无法安全打开锁文件 {abs_lock} (winerr={err})")
        transferred = False
        try:
            st = win_inspect_handle(h)
            if st["is_reparse"] or st["is_dir"] or st["file_type"] != FILE_TYPE_DISK:
                raise PermissionError(f"锁文件不是合法磁盘普通文件：{abs_lock}")
            if st["nlink"] != 1:
                raise PermissionError(f"拒绝使用多硬链接锁文件（nlink={st['nlink']}）：{abs_lock}")
            if restrict_acl:
                _apply_protected_dacl_handle(h, is_dir=False, label=str(abs_lock))
            _lock_raw_handle(h, non_blocking=non_blocking)
            fd = msvcrt.open_osfhandle(int(h), os.O_RDWR)
            transferred = True
            try:
                return os.fdopen(fd, "r+", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
        finally:
            if not transferred:
                kernel32.CloseHandle(h)

    def acquire_file_lock(lf: TextIO | Any, *, non_blocking: bool = False) -> None:
        handle = msvcrt.get_osfhandle(lf.fileno())
        st = win_inspect_handle(handle)
        if st["is_reparse"] or st["is_dir"] or st["file_type"] != FILE_TYPE_DISK or st["nlink"] != 1:
            raise PermissionError(f"拒绝锁定异常或多硬链接文件（nlink={st['nlink']}）")
        _lock_raw_handle(handle, non_blocking=non_blocking)

    def release_file_lock(lf: TextIO | Any) -> None:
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

    def ensure_no_reparse_in_raw_path(raw_path: str | Path) -> Path:
        p = Path(os.path.abspath(str(Path(str(raw_path).strip()).expanduser())))
        if p.is_symlink():
            raise PermissionError(f"拒绝使用符号链接作为私有路径：{p}")
        return p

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
    """跨平台排他文件锁上下文管理器（POSIX flock / Windows 单链接句柄 LockFileEx）。"""
    if IS_WINDOWS:
        lf = win_open_locked_instance_file(lock_path, non_blocking=non_blocking, restrict_acl=True)
        try:
            yield lf
        finally:
            try:
                release_file_lock(lf)
            except OSError:
                pass
            try:
                lf.close()
            except OSError:
                pass
        return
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
