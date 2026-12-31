"""Is the drive that holds the journal encrypted?

File permissions stop another account on this machine. They do not stop someone who
takes the disk out, and only disk encryption does. So ThroughLog asks Windows and says
what it hears.

The official query (``Win32_EncryptableVolume``, ``manage-bde``) needs an administrator.
Explorer shows the same fact to everyone, through a shell property that Microsoft does
not document. Because it is undocumented, only its two plain answers are believed, on
and off. In between (encrypting, suspended, locked, waiting for activation), and for
anything unexpected, the answer is "unknown".
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Callable

ON, OFF, UNKNOWN = "on", "off", "unknown"

_ANSWERS = {1: ON, 2: OFF}
_WAIT_SEC = 2.0

ADVICE = {
    ON: "",
    OFF: ("Someone who takes this disk can read your journal. Turn on Device encryption "
          "(or BitLocker) in Windows Settings, under Privacy & security."),
    UNKNOWN: "ThroughLog could not tell whether this drive is encrypted.",
}


def protection(path: str | Path, *, probe: Callable[[str], int | None] | None = None,
               wait_sec: float = _WAIT_SEC) -> str:
    """``on``, ``off`` or ``unknown`` for the drive holding ``path``. Never raises and
    never waits longer than ``wait_sec``: a drive that does not answer must not hold up a
    settings page. The probe has its own thread, which also keeps COM out of the caller's."""
    answer: list[int | None] = []

    def ask() -> None:
        try:
            answer.append((probe or _shell_property)(str(path)))
        except Exception:           # ctypes surprises included: no answer is "unknown"
            pass

    worker = threading.Thread(target=ask, name="disk-encryption", daemon=True)
    worker.start()
    worker.join(wait_sec)
    got = answer[0] if answer else None
    return _ANSWERS.get(got, UNKNOWN) if type(got) is int else UNKNOWN


def _shell_property(path: str) -> int | None:
    """System.Volume.BitLockerProtection of the drive, or None when it has none."""
    if sys.platform != "win32":
        return None
    import ctypes
    import uuid

    class PropertyKey(ctypes.Structure):
        _fields_ = [("fmtid", ctypes.c_byte * 16), ("pid", ctypes.c_uint32)]

    class Variant(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                    ("value", ctypes.c_int32), ("rest", ctypes.c_byte * 12)]

    kernel, ole = ctypes.WinDLL("kernel32"), ctypes.OleDLL("ole32")
    propsys, shell = ctypes.OleDLL("propsys"), ctypes.OleDLL("shell32")

    # The real path first: a data folder can be a link onto another drive.
    drive = ctypes.create_unicode_buffer(261)
    if not kernel.GetVolumePathNameW(ctypes.c_wchar_p(os.path.realpath(path)), drive, 261):
        return None
    if kernel.GetDriveTypeW(drive) not in (2, 3):       # removable or fixed, not a network
        return None

    ole.CoInitializeEx(None, 2)                         # apartment-threaded, as the shell wants
    try:
        key = PropertyKey()
        propsys.PSGetPropertyKeyFromName(
            ctypes.c_wchar_p("System.Volume.BitLockerProtection"), ctypes.byref(key))
        iid = (ctypes.c_byte * 16).from_buffer_copy(
            uuid.UUID("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99").bytes_le)     # IPropertyStore
        props = ctypes.c_void_p()
        shell.SHGetPropertyStoreFromParsingName(drive, None, 0, iid, ctypes.byref(props))
        methods = ctypes.cast(
            props, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(methods[2])
        get_value = ctypes.WINFUNCTYPE(
            ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(PropertyKey),
            ctypes.POINTER(Variant))(methods[5])
        try:
            found = Variant()
            get_value(props, ctypes.byref(key), ctypes.byref(found))
            return found.value if found.vt == 3 else None       # VT_I4, nothing to free
        finally:
            release(props)
    finally:
        ole.CoUninitialize()
