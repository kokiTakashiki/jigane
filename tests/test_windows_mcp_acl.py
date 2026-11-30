"""Windows の DACL を実行環境に依存せず、ACE の順序と権限ごとに確かめる。"""

import ctypes
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from jigane.llm_runs import windows_mcp_acl as acl

_OWNER = b"owner"
_EVERYONE = b"everyone"
_AUTHENTICATED = b"authenticated"
_OTHER_GROUP = b"other group"
_READ = 0x0001
_WRITE = 0x0002
_DELETE_CHILD = 0x0040
_WRITE_DAC = 0x00040000
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_GENERIC_ALL = 0x10000000
_ALLOW_OBJECT_ACE = 5
_INHERIT_ONLY_ACE = 0x08
_OWNER_RIGHTS_SID = 71


@pytest.mark.parametrize(
    ("denied_sid", "allowed_sid", "deny_first", "expected"),
    [
        (_AUTHENTICATED, _AUTHENTICATED, True, acl.Access.READ),
        (_EVERYONE, _AUTHENTICATED, True, acl.Access.READ),
        (_AUTHENTICATED, _EVERYONE, True, acl.Access.READ | acl.Access.WRITE),
        (_OTHER_GROUP, _AUTHENTICATED, True, acl.Access.READ | acl.Access.WRITE),
        (_AUTHENTICATED, _AUTHENTICATED, False, acl.Access.READ | acl.Access.WRITE),
    ],
    ids=["same-sid", "everyone", "authenticated-only", "unknown-membership", "later-deny"],
)
def test_dacl_respects_deny_order_and_membership(
    denied_sid: bytes, allowed_sid: bytes, *, deny_first: bool, expected: acl.Access
) -> None:
    deny = acl._Ace(allow=False, mask=_WRITE, sid=denied_sid)
    allow = acl._Ace(allow=True, mask=_GENERIC_READ | _WRITE, sid=allowed_sid)
    entries = (deny, allow) if deny_first else (allow, deny)
    assert (
        acl._other_access(entries, {_OWNER}, _EVERYONE, _AUTHENTICATED, directory=False)
        == expected
    )


@pytest.mark.parametrize(
    ("sid", "mask", "directory", "expected"),
    [
        (_OWNER, _READ | _WRITE_DAC, False, acl.Access(0)),
        (_EVERYONE, _WRITE_DAC, False, acl.Access.WRITE),
        (_EVERYONE, _GENERIC_WRITE, False, acl.Access.WRITE),
        (_EVERYONE, _GENERIC_ALL, False, acl.Access.READ | acl.Access.WRITE),
        (_EVERYONE, _DELETE_CHILD, False, acl.Access(0)),
        (_EVERYONE, _DELETE_CHILD, True, acl.Access.WRITE),
    ],
    ids=["trusted", "change-dacl", "generic-write", "generic-all", "file", "delete-child"],
)
def test_dacl_classifies_write_rights(
    sid: bytes, mask: int, *, directory: bool, expected: acl.Access
) -> None:
    entries = (acl._Ace(allow=True, mask=mask, sid=sid),)
    assert (
        acl._other_access(entries, {_OWNER}, _EVERYONE, _AUTHENTICATED, directory=directory)
        == expected
    )


@pytest.mark.parametrize("flags", [0, _INHERIT_ONLY_ACE], ids=["applies-here", "inherit-only"])
def test_unsupported_ace_is_rejected_only_when_it_applies(flags: int) -> None:
    header = acl._AclHeader(ace_count=1)
    entry = acl._AceHeader(kind=_ALLOW_OBJECT_ACE, flags=flags)
    api = acl._SecurityApi.__new__(acl._SecurityApi)

    def get_ace(_dacl: ctypes.c_void_p, _index: int, output: ctypes.c_void_p) -> bool:
        pointer = ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))
        pointer.contents.value = ctypes.addressof(entry)
        return True

    api.get_ace = get_ace
    dacl = ctypes.c_void_p(ctypes.addressof(header))
    if flags:
        assert list(api.entries(dacl)) == []
    else:
        with pytest.raises(OSError, match="評価できない種類の ACE"):
            list(api.entries(dacl))


@pytest.mark.parametrize(
    ("null_dacl", "expected"),
    [
        (True, acl.Access.READ | acl.Access.WRITE),
        (False, acl.Access(0)),
    ],
    ids=["null-dacl-allows-access", "owner-rights-are-trusted"],
)
def test_other_access_handles_null_dacl_and_owner_rights(
    monkeypatch: pytest.MonkeyPatch, *, null_dacl: bool, expected: acl.Access
) -> None:
    owner = ctypes.create_string_buffer(_OWNER)
    owner_pointer = ctypes.c_void_p(ctypes.addressof(owner))
    dacl = acl._AclHeader(ace_count=1)
    dacl_pointer = ctypes.c_void_p(None if null_dacl else ctypes.addressof(dacl))
    owner_rights = acl._Ace(allow=True, mask=_GENERIC_ALL, sid=bytes([_OWNER_RIGHTS_SID]))
    api = SimpleNamespace(
        user_sid=lambda: _OWNER,
        well_known_sid=lambda kind: bytes([kind]),
        descriptor=lambda _path: nullcontext((owner_pointer, dacl_pointer)),
        sid_length=lambda _sid: len(_OWNER),
        entries=lambda _dacl: (owner_rights,),
    )
    monkeypatch.setattr(acl, "_SecurityApi", lambda: api)
    assert acl.other_access(Path("settings.json"), directory=False) == expected
