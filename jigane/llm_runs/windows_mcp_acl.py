"""Windows の MCP 登録の所有者と DACL を、設定の内容を開かず検査する。"""

import ctypes
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from enum import IntFlag
from pathlib import Path
from typing import NamedTuple

_MAX_SID_BYTES = 68  # SECURITY_MAX_SID_SIZE
_PROCESS_TOKEN = -4  # GetCurrentProcessToken() の疑似ハンドル
_TOKEN_USER = 1
_FILE_OBJECT = 1
_OWNER_AND_DACL = 0x0005  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
_READ_DATA = 0x0001  # ディレクトリでは FILE_LIST_DIRECTORY
_WRITE_DATA = 0x0116  # WRITE_ATTRIBUTES | WRITE_EA | APPEND_DATA | WRITE_DATA
_WRITE_FILE = 0x0D0000 | _WRITE_DATA  # WRITE_OWNER | WRITE_DAC | DELETE とデータの変更
_DELETE_CHILD = 0x0040
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_GENERIC_ALL = 0x10000000
_ALLOW_ACE = 0
_DENY_ACE = 1
_INHERIT_ONLY_ACE = 0x08
_WORLD_SID = 1
_AUTHENTICATED_USERS_SID = 17
_SYSTEM_SID = 22
_ADMINISTRATORS_SID = 26
_OWNER_RIGHTS_SID = 71


class Access(IntFlag):
    READ = 1
    WRITE = 2


class OwnerMismatchError(OSError):
    """所有者が許可した主体のどれでもない。"""


class _Ace(NamedTuple):
    allow: bool
    mask: int
    sid: bytes


class _AclHeader(ctypes.Structure):
    _fields_ = [
        ("revision", ctypes.c_ubyte),
        ("reserved", ctypes.c_ubyte),
        ("size", ctypes.c_uint16),
        ("ace_count", ctypes.c_uint16),
        ("reserved2", ctypes.c_uint16),
    ]


class _AceHeader(ctypes.Structure):
    _fields_ = [
        ("kind", ctypes.c_ubyte),
        ("flags", ctypes.c_ubyte),
        ("size", ctypes.c_uint16),
        ("mask", ctypes.c_uint32),
    ]


class _SecurityApi:
    def __init__(self) -> None:
        # WinDLL は Windows でだけ提供される。POSIX の import では DLL を引かない。
        load = vars(ctypes)["WinDLL"]
        security = load("advapi32.dll")
        kernel = load("kernel32.dll")
        pointer = ctypes.c_void_p
        dword = ctypes.c_uint32
        self.get_security = security.GetNamedSecurityInfoW
        self.get_security.argtypes = [ctypes.c_wchar_p, dword, dword, *([pointer] * 5)]
        self.get_security.restype = dword
        self.free = kernel.LocalFree
        self.free.argtypes = [pointer]
        self.free.restype = pointer
        self.get_token = security.GetTokenInformation
        self.get_token.argtypes = [pointer, dword, pointer, dword, pointer]
        self.make_sid = security.CreateWellKnownSid
        self.make_sid.argtypes = [dword, pointer, pointer, pointer]
        self.sid_length = security.GetLengthSid
        self.sid_length.argtypes = [pointer]
        self.sid_length.restype = dword
        self.get_ace = security.GetAce
        self.get_ace.argtypes = [pointer, dword, pointer]

    def user_sid(self) -> bytes:
        # TOKEN_USER は先頭に SID_AND_ATTRIBUTES、その先頭に SID へのポインターを置く。
        buffer = ctypes.create_string_buffer(ctypes.sizeof(ctypes.c_void_p) * 2 + _MAX_SID_BYTES)
        size = ctypes.c_uint32()
        if not self.get_token(
            _PROCESS_TOKEN, _TOKEN_USER, buffer, len(buffer), ctypes.byref(size)
        ):
            raise OSError("GetTokenInformation に失敗しました")
        sid = ctypes.c_void_p.from_buffer(buffer)
        return ctypes.string_at(sid, self.sid_length(sid))

    def well_known_sid(self, kind: int) -> bytes:
        buffer = ctypes.create_string_buffer(_MAX_SID_BYTES)
        size = ctypes.c_uint32(len(buffer))
        if not self.make_sid(kind, None, buffer, ctypes.byref(size)):
            raise OSError("CreateWellKnownSid に失敗しました")
        return ctypes.string_at(buffer, size.value)

    @contextmanager
    def descriptor(self, path: Path) -> Iterator[tuple[ctypes.c_void_p, ctypes.c_void_p]]:
        owner, dacl, descriptor = (ctypes.c_void_p() for _ in range(3))
        status = self.get_security(
            str(path),
            _FILE_OBJECT,
            _OWNER_AND_DACL,
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        if status:
            raise OSError(f"GetNamedSecurityInfoW に失敗しました（{status}）")
        try:
            if not descriptor or not owner:
                raise OSError("所有者を含むセキュリティ記述子がありません")
            yield owner, dacl
        finally:
            self.free(descriptor)

    def entries(self, dacl: ctypes.c_void_p) -> Iterator[_Ace]:
        header = ctypes.cast(dacl, ctypes.POINTER(_AclHeader)).contents
        for index in range(header.ace_count):
            pointer = ctypes.c_void_p()
            if not self.get_ace(dacl, index, ctypes.byref(pointer)) or pointer.value is None:
                raise OSError("GetAce に失敗しました")
            entry = ctypes.cast(pointer, ctypes.POINTER(_AceHeader)).contents
            if entry.flags & _INHERIT_ONLY_ACE:
                continue
            if entry.kind not in (_ALLOW_ACE, _DENY_ACE):
                raise OSError("MCP の DACL に評価できない種類の ACE があります")
            sid_address = pointer.value + ctypes.sizeof(_AceHeader)
            sid = ctypes.string_at(sid_address, self.sid_length(sid_address))
            yield _Ace(entry.kind == _ALLOW_ACE, entry.mask, sid)


def _specific_mask(mask: int, write_mask: int) -> int:
    if mask & _GENERIC_ALL:
        return _READ_DATA | write_mask
    if mask & _GENERIC_READ:
        mask |= _READ_DATA
    if mask & _GENERIC_WRITE:
        mask |= _WRITE_DATA
    return mask & (_READ_DATA | write_mask)


def _other_access(
    entries: Iterable[_Ace],
    trusted: set[bytes],
    everyone: bytes,
    authenticated_users: bytes,
    *,
    directory: bool,
) -> Access:
    # 各ビットの最初に該当した ACE がそのビットを決める。別 SID の拒否は、許可側の
    # トークンにも必ず該当すると分かるものだけを使う。任意のトークンのグループ構成は
    # DACL から確定できないため、確定しない拒否で許可を消さず、安全側の上限を取る。
    write_mask = _WRITE_FILE | (_DELETE_CHILD if directory else 0)
    denied: dict[bytes, int] = {}
    granted = 0
    for allow, mask, sid in entries:
        relevant = _specific_mask(mask, write_mask)
        if not allow:
            denied[sid] = denied.get(sid, 0) | relevant
        elif sid not in trusted:
            blocked = denied.get(sid, 0)
            if sid == authenticated_users:
                blocked |= denied.get(everyone, 0)
            granted |= relevant & ~blocked
    access = Access.READ if granted & _READ_DATA else Access(0)
    if granted & write_mask:
        access |= Access.WRITE
    return access


def other_access(path: Path, *, directory: bool) -> Access:
    """設定を開かず、信頼対象の SID 以外に DACL が許しうる読み書きを返す。"""
    api = _SecurityApi()
    trusted = {
        api.user_sid(),
        api.well_known_sid(_SYSTEM_SID),
        api.well_known_sid(_ADMINISTRATORS_SID),
    }
    with api.descriptor(path) as (owner, dacl):
        if ctypes.string_at(owner, api.sid_length(owner)) not in trusted:
            raise OwnerMismatchError
        if not dacl:
            return Access.READ | Access.WRITE  # NULL DACL は全許可。空の DACL とは異なる。
        # OWNER RIGHTS は上で確認した所有者にだけ適用される。
        trusted.add(api.well_known_sid(_OWNER_RIGHTS_SID))
        return _other_access(
            api.entries(dacl),
            trusted,
            api.well_known_sid(_WORLD_SID),
            api.well_known_sid(_AUTHENTICATED_USERS_SID),
            directory=directory,
        )
