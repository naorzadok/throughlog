"""Processes that are the machine working, not you working.

A ``LONG_RUN`` is defined as "≥50% CPU for ≥30 minutes with nobody at the
keyboard". That is an excellent description of an overnight training run. It is an
equally excellent description of Windows Defender, of the search indexer, and — the
case that gives this module its reason to exist — of ``System Idle Process``, whose
CPU percentage *is the fraction of the CPU that nothing is using*. The busier the
machine is doing nothing, the more work the journal recorded.

Measured on the store this was written against: 151.6 hours filed as
``System Idle Process`` and 9.7 as ``MsMpEng.exe``, against 20.9 hours of genuine
unattended compute (``python src/train.py`` and its multiprocessing workers). Seven
eighths of the one number the journal stated as a hard fact was an artifact of the
threshold, and it was stated in hours, which is the unit people repeat out loud.

**A system run is a measurement error, not a quiet kind of work.** That is what
separates this list from every other filter in the codebase and decides how each
side treats it: the capture adapter does not emit one at all (the same posture as
``shell.DEFAULT_TRIVIAL`` never emitting ``ls``), while the *render* side, which
meets days already on disk, keeps the row and files it under machine activity — it
declines to count it, and equally declines to hide it.

Why a leaf module rather than a constant in ``proc_monitor``: both sides have to
agree, forever. A day captured after this shipped and a day rendered from before it
must resolve the same names, or the fix produces two subtly different histories —
the same argument that put the ``git log`` primitives in ``gitlog.py`` where both
the watcher and ``tl adopt`` could reach them without a source adapter and a CLI
module importing each other. This module imports nothing from the package.

Precision over recall, like ``privacy/app_policy.py`` and ``activity.py``: a false
positive silently deletes real unattended compute, which is the one thing the
``LONG_RUN`` event type exists to catch. Every entry here names a specific OS,
security or indexing daemon. Nothing generic, nothing that a user could plausibly
be *using* — ``explorer`` and ``python`` are deliberately absent.
"""

from __future__ import annotations

from pathlib import PureWindowsPath

# Matched **exactly** on the executable stem, the same discipline the app denylist
# and the activity classifier use, so `whatsapp-bridge` is not caught by `whatsapp`
# and — the case that matters here — a user's `system-monitor.py` is not caught by
# `system`.
#
# Windows: the kernel's own accounting, the service hosts, and the three background
# jobs that actually sustain 50% CPU for half an hour — Defender, Search, Update.
_WINDOWS: tuple[str, ...] = (
    "system idle process", "system", "registry", "memory compression", "idle",
    "smss", "csrss", "wininit", "winlogon", "services", "lsass", "svchost",
    "dwm", "fontdrvhost", "audiodg", "spoolsv", "taskhostw", "sihost", "ctfmon",
    "runtimebroker", "dllhost", "wmiprvse", "conhost",
    "msmpeng", "nissrv", "mpdefendercoreservice", "securityhealthservice",
    "mssense", "sensendr", "smartscreen",
    "searchindexer", "searchprotocolhost", "searchfilterhost", "searchapp",
    "tiworker", "trustedinstaller", "wuauclt", "usoclient", "mousocoreworker",
    "compattelrunner", "backgroundtaskhost", "backgroundtransferhost",
    "defrag", "wsappx", "waasmedicagent",
    # The two screens Windows shows when there is provably nobody in the session:
    # the lock screen and the sign-in/credential UI. They are foreground windows,
    # so the focus sessionizer times them like any app, and they are not idle
    # either — locking the machine *is* input, so the idle threshold restarts at
    # the moment you walk away. Measured on the store this was written against:
    # 7.5 hours of `LockApp.exe` against 33 of real work, 15% of every focus hour
    # the journal had. `explorer` stays absent for the opposite reason — you can
    # genuinely spend a morning in it.
    "lockapp", "logonui",
)

# Third-party endpoint security. These are here for the same reason MsMpEng is:
# a real-time scanner pinning a core through the night is the single most common
# way a machine looks busy while its owner is asleep.
_SECURITY: tuple[str, ...] = (
    "avp", "avastsvc", "avgsvc", "avguix", "mcshield", "masvc", "ccsvchst",
    "nortonsecurity", "ekrn", "egui", "bdagent", "vsserv", "mbamservice",
    "sentinelagent", "csfalconservice", "cbdefense", "cylancesvc",
    "sophosfilescanner", "sophoshealth", "savservice", "tmbmsrv", "ntrtscan",
)

# Backup and file sync. Not security, same shape: a daemon reconciling gigabytes
# unattended. Nobody has ever described their day as three hours of OneDrive.
_SYNC: tuple[str, ...] = (
    "onedrive", "dropbox", "googledrivefs", "googledrivesync", "filecoauth",
    "backblaze", "bzserv", "bzbui", "bzfilelist", "igfxem", "boxsync",
)

# macOS: the kernel, Spotlight's indexers, Time Machine, and the photo/iCloud
# daemons. `mdworker_shared` and `photoanalysisd` in particular will happily run
# for hours after a large import.
_MACOS: tuple[str, ...] = (
    "kernel_task", "launchd", "windowserver", "mds", "mds_stores", "mdworker",
    "mdworker_shared", "mdsync", "backupd", "backupd-helper", "photoanalysisd",
    "photolibraryd", "cloudd", "bird", "fseventsd", "distnoted", "syspolicyd",
    "xprotectservice", "coreaudiod", "spindump", "reportcrash",
)

# Linux: kernel threads plus the package/index daemons. Kernel worker threads are
# named `kworker/3:1H`, so those are matched by prefix below rather than exactly.
_LINUX: tuple[str, ...] = (
    "systemd", "systemd-journald", "systemd-udevd", "systemd-oomd", "journald",
    "kswapd0", "khugepaged", "kcompactd0", "kthreadd", "irqbalance",
    "udisksd", "packagekitd", "snapd", "unattended-upgr", "apt", "dpkg",
    "tracker-miner-fs", "tracker-miner-fs-3", "tracker-extract",
    "baloo_file", "baloo_file_extr", "updatedb", "mandb", "plymouthd",
)

SYSTEM_PROCESSES: frozenset[str] = frozenset(
    _WINDOWS + _SECURITY + _SYNC + _MACOS + _LINUX)

# Prefix matches, used only where the kernel mints a *numbered family* of names and
# an exact list is therefore impossible to write. Matched against the raw name, not
# the stem: `kworker/3:1H` contains a slash, which any path split would read as a
# directory and reduce to `3:1h`. Kernel threads never arrive with a path, so
# checking the raw string cannot over-reach. Kept short on purpose — a prefix rule
# is how a denylist starts swallowing things nobody put on it.
SYSTEM_PREFIXES: tuple[str, ...] = ("kworker/", "ksoftirqd/", "migration/",
                                    "rcu_", "watchdog/", "irq/")


def stem(process: str) -> str:
    """Lowercased executable basename with ``.exe``/``.app`` stripped.

    ``PureWindowsPath`` splits on both separators, so this reads a POSIX path on
    Windows and a Windows path in a replayed corpus — the store outlives the
    machine that wrote it, and a name that fails to normalize fails *open* into
    being counted as work.
    """
    name = PureWindowsPath(str(process or "").strip().strip('"')).name.lower()
    for suffix in (".exe", ".app", ".com"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def is_system_process(process: str) -> bool:
    """Whether `process` is the machine keeping itself alive rather than work.

    Empty is **False**: an unnamed process is not evidence of a system daemon, and
    the whole list is written to err toward keeping a run we are unsure about.
    """
    raw = str(process or "").strip().strip('"').lower()
    if not raw:
        return False
    if any(raw.startswith(p) for p in SYSTEM_PREFIXES):
        return True
    return stem(raw) in SYSTEM_PROCESSES


def is_machine_session(payload: dict) -> bool:
    """Whether a session-shaped payload describes machine activity.

    Reads ``process`` and falls back to ``anchor`` because that is the order the
    archive writes them: ``build_archive_section`` renders ``anchor or process``,
    and a ``LONG_RUN`` carries no anchor, so the process name is what a re-read
    archive line hands back.
    """
    p = payload or {}
    return is_system_process(str(p.get("process") or p.get("anchor") or ""))
