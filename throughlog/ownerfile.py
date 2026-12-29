"""Files only the owner's account can open.

The database holds window titles and file paths, and the data folder can be moved
anywhere, including a drive whose folders are readable by every account on the
machine. So access is set on the file itself instead of being inherited from wherever
it happens to live.

On Windows that means an access list with one entry, the current user, that does not
inherit from the folder. Elsewhere it is mode 0600. The result is read back rather than
assumed: a drive without permissions (exFAT, some network shares) can accept the call
and ignore it. Administrators can still take ownership; only disk encryption answers that.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

UNSUPPORTED = "this drive does not keep file permissions"


def restrict(path: str | Path) -> str:
    """Limit ``path`` to the current user. Returns "" or what went wrong; never raises,
    because a file that is too open is still better than a day that was not recorded."""
    try:
        if is_restricted(path):
            return ""
        if sys.platform == "win32":
            _win_restrict(str(path))
        else:
            os.chmod(path, 0o600)
        return "" if is_restricted(path) else UNSUPPORTED
    except Exception as exc:        # ctypes surprises included
        return f"{type(exc).__name__}: {getattr(exc, 'strerror', None) or exc}"


def is_restricted(path: str | Path) -> bool:
    """Whether the current user is the only account the file's own rules let in."""
    if sys.platform != "win32":
        return stat.S_IMODE(os.stat(path).st_mode) & 0o077 == 0
    return _win_access(str(path)).replace("D:PAI(", "D:P(") == _win_owner_only()


# --------------------------------------------------------------------------- #
# Windows, through the system's own library so nothing has to be installed
# --------------------------------------------------------------------------- #
_DACL = 0x00000004                  # DACL_SECURITY_INFORMATION
_DACL_PROTECTED = 0x80000004        # ... and stop inheriting from the folder
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SDDL_REVISION = 1
_sid = ""


def _win_libs():
    import ctypes
    from ctypes import wintypes as w
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    ker = ctypes.WinDLL("kernel32", use_last_error=True)
    ptr, pptr = ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
    pdw = ctypes.POINTER(w.DWORD)
    ker.GetCurrentProcess.restype = w.HANDLE
    ker.CloseHandle.argtypes = [w.HANDLE]
    ker.LocalFree.argtypes = [ptr]
    adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    adv.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, ptr, w.DWORD, pdw]
    adv.ConvertSidToStringSidW.argtypes = [ptr, pptr]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, pptr, pdw]
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ptr, w.DWORD, w.DWORD, pptr, pdw]
    adv.SetFileSecurityW.argtypes = [w.LPCWSTR, w.DWORD, ptr]
    adv.GetFileSecurityW.argtypes = [w.LPCWSTR, w.DWORD, ptr, w.DWORD, pdw]
    return ctypes, w, adv, ker


def _win_user_sid() -> str:
    """The current account's identifier. Fixed for the life of the process."""
    global _sid
    if _sid:
        return _sid
    ctypes, w, adv, ker = _win_libs()
    token = w.HANDLE()
    if not adv.OpenProcessToken(ker.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        need = w.DWORD()
        adv.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(need))
        buf = ctypes.create_string_buffer(need.value)
        if not adv.GetTokenInformation(token, _TOKEN_USER, buf, need, ctypes.byref(need)):
            raise ctypes.WinError(ctypes.get_last_error())
        text = ctypes.c_void_p()
        # TOKEN_USER starts with a pointer to the SID.
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        if not adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        _sid = ctypes.wstring_at(text.value)
        ker.LocalFree(text)
    finally:
        ker.CloseHandle(token)
    return _sid


def _win_rule(use):
    """Build the one-entry access list and hand it to ``use(adv, descriptor)``."""
    ctypes, _w, adv, ker = _win_libs()
    sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:P(A;;FA;;;{_win_user_sid()})", _SDDL_REVISION, ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return use(adv, sd)
    finally:
        ker.LocalFree(sd)


def _win_restrict(path: str) -> None:
    import ctypes

    def apply(adv, sd) -> None:
        if not adv.SetFileSecurityW(path, _DACL_PROTECTED, sd):
            raise ctypes.WinError(ctypes.get_last_error())
    _win_rule(apply)


def _win_owner_only() -> str:
    """That access list as Windows writes it. Some accounts come back as a short name
    ("SY") instead of the number that went in, so the number cannot be compared."""
    return _win_rule(lambda _adv, sd: _win_text(sd))


def _win_text(descriptor) -> str:
    ctypes, _w, adv, ker = _win_libs()
    text = ctypes.c_void_p()
    if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, _SDDL_REVISION, _DACL, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(text.value)
    finally:
        ker.LocalFree(text)


def _win_access(path: str) -> str:
    """The file's access list in Windows' text form, e.g. ``D:P(A;;FA;;;S-1-5-...)``."""
    ctypes, w, adv, _ker = _win_libs()
    need = w.DWORD()
    adv.GetFileSecurityW(path, _DACL, None, 0, ctypes.byref(need))
    if not need.value:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(need.value)
    if not adv.GetFileSecurityW(path, _DACL, buf, need, ctypes.byref(need)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _win_text(buf)
