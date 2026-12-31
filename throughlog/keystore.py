"""Where the model key is kept: Windows Credential Manager, not a text file.

A key in ``config.json`` is readable by anything that can read the folder, and it goes
along with every backup or copy of it. Credential Manager encrypts it for the owner's
Windows account and keeps it on this machine.

A key already in ``config.json`` keeps working and is never moved by itself: that file is
the owner's, so only saving a key or ``tl key move`` touches it. Where Credential Manager
is not available, the file and the environment variable work as before.

Nothing here prints or returns a key inside a message.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from typing import Any, Callable, Protocol

CREDENTIALS = "Windows Credential Manager"
CONFIG_FILE = "config.json"
UNAVAILABLE = f"{CREDENTIALS} is not available here"

_TARGET = "ThroughLog model API key"
_GENERIC = 1                        # CRED_TYPE_GENERIC
_THIS_MACHINE = 2                   # CRED_PERSIST_LOCAL_MACHINE: does not roam with the account
_NOT_FOUND = 1168                   # ERROR_NOT_FOUND


class KeyStore(Protocol):
    """What this module needs from a store. Each call raises OSError when refused."""
    def read(self) -> str: ...
    def write(self, key: str) -> None: ...
    def delete(self) -> bool: ...


class _Credential(ctypes.Structure):
    """CREDENTIALW, with the pointers this module does not use left untyped."""
    _fields_ = [("Flags", ctypes.c_uint32), ("Type", ctypes.c_uint32),
                ("TargetName", ctypes.c_wchar_p), ("Comment", ctypes.c_wchar_p),
                ("LastWritten", ctypes.c_uint32 * 2),
                ("CredentialBlobSize", ctypes.c_uint32), ("CredentialBlob", ctypes.c_void_p),
                ("Persist", ctypes.c_uint32), ("AttributeCount", ctypes.c_uint32),
                ("Attributes", ctypes.c_void_p), ("TargetAlias", ctypes.c_wchar_p),
                ("UserName", ctypes.c_wchar_p)]


class CredentialManager:
    """One entry in the current Windows account's own store."""

    def __init__(self, api: Any = None, last_error: Callable[[], int] | None = None) -> None:
        self._api = api or _windows_api()
        self._last_error = last_error or ctypes.get_last_error

    def _refused(self, what: str) -> OSError:
        return OSError(f"{CREDENTIALS} refused to {what} the key (error {self._last_error()})")

    def read(self) -> str:
        found = ctypes.POINTER(_Credential)()
        if not self._api.CredReadW(_TARGET, _GENERIC, 0, ctypes.byref(found)):
            if self._last_error() == _NOT_FOUND:
                return ""
            raise self._refused("read")
        try:
            cred = found.contents
            blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        finally:
            self._api.CredFree(found)
        try:
            return blob.decode("utf-8")
        except UnicodeDecodeError:
            # `from None`: the original error carries the bytes of the key.
            raise OSError(f"the key in {CREDENTIALS} is not readable text") from None

    def write(self, key: str) -> None:
        raw = key.encode("utf-8")
        blob = ctypes.create_string_buffer(raw, len(raw))
        cred = _Credential(Type=_GENERIC, TargetName=_TARGET, UserName="ThroughLog",
                           CredentialBlobSize=len(raw),
                           CredentialBlob=ctypes.cast(blob, ctypes.c_void_p),
                           Persist=_THIS_MACHINE)
        if not self._api.CredWriteW(ctypes.byref(cred), 0):
            raise self._refused("save")

    def delete(self) -> bool:
        """Whether there was a key to delete."""
        if self._api.CredDeleteW(_TARGET, _GENERIC, 0):
            return True
        if self._last_error() == _NOT_FOUND:
            return False
        raise self._refused("delete")


def _windows_api() -> Any:
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    dword, text = ctypes.c_uint32, ctypes.c_wchar_p
    api.CredReadW.argtypes = [text, dword, dword, ctypes.POINTER(ctypes.POINTER(_Credential))]
    api.CredWriteW.argtypes = [ctypes.POINTER(_Credential), dword]
    api.CredDeleteW.argtypes = [text, dword, dword]
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    return api


def _under_test() -> bool:
    """Whether this process is a test run. Dozens of tests build a client or open the
    settings page, and one that forgot to pass a fake would read or replace the owner's
    real key, so the store is closed to all of them here."""
    main = Path(getattr(sys.modules.get("__main__"), "__file__", None) or "")
    return bool({main.stem, main.parent.stem} & {"unittest", "pytest"}
                or main.stem.startswith("test_"))


def system_store() -> KeyStore | None:
    """This machine's store, or None where there is none."""
    if sys.platform != "win32" or _under_test():
        return None
    try:
        return CredentialManager()
    except (OSError, AttributeError):       # a Windows without these calls
        return None


def save(key: str) -> str:
    """Keep ``key`` in the store. Returns "" or why it could not. The key is read back,
    because the caller is about to erase the only other copy."""
    keys = system_store()
    if keys is None:
        return UNAVAILABLE
    try:
        keys.write(key)
        return "" if keys.read() == key else f"{CREDENTIALS} did not keep the key"
    except OSError as exc:
        return str(exc)


def saved_key() -> str:
    """The key in the store, or "". A store that fails is said, never fatal: a run
    without a model still records everything."""
    keys = system_store()
    if keys is None:
        return ""
    try:
        return keys.read()
    except OSError as exc:
        print(f"[tl] {exc}", file=sys.stderr)
        return ""


def find_key(inline: str, env_name: str) -> tuple[str, str]:
    """The key to use and the name of the place it came from; ("", "") without one.

    ``config.json`` first, because a key typed there by hand was meant to be used. The
    store comes before the environment so that a key saved in Settings takes effect."""
    from throughlog.config import is_sample_value
    if (inline or "").strip() and not is_sample_value(inline):
        return inline, CONFIG_FILE
    saved = saved_key()
    if saved:
        return saved, CREDENTIALS
    from_env = os.environ.get(env_name, "")
    return (from_env, f"${env_name}") if from_env else ("", "")
