"""Event bus — the ONLY path to persistence.

Every source adapter calls `bus.emit(event)`. The bus runs the privacy gate and hands
what comes out of it to the database (``store.py``). Nothing reaches disk without passing
the gate.

Durability is part of the contract too. When ``emit`` returns True the event is on disk,
so neither killing the process nor a power cut loses it. File saves are the exception: they
are written in groups, and up to ``store.GROUP_SEC`` of them can be lost that way.

Nothing the database does stops capture. What it cannot take waits in a file beside it
(``waiting.py``) until it can, and ``stats()``, which the supervisor puts in its status
file, says what is wrong.
"""

from __future__ import annotations

from collections import Counter
from typing import Callable

from throughlog.schema import NormalizedEvent
from throughlog.store import Database
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate as default_gate, Dropped
from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY
from throughlog.privacy.diff_policy import DiffPolicy, DEFAULT_POLICY
from throughlog.privacy.titles import Inside

GateFn = Callable[[NormalizedEvent, Allowlist, DiffPolicy, AppPolicy, "Inside | None"],
                  "NormalizedEvent | Dropped"]


class EventBus:
    def __init__(self, allowlist: Allowlist,
                 gate_fn: GateFn = default_gate, *,
                 store: Database,
                 diff_policy: DiffPolicy = DEFAULT_POLICY,
                 app_policy: AppPolicy = DEFAULT_APP_POLICY):
        self.allowlist = allowlist
        self.gate_fn = gate_fn
        self.diff_policy = diff_policy
        self.app_policy = app_policy
        # Privacy mode: asked for every event, so switching it works at once. Answers None
        # when it is off, else which windows belong to a tracked project.
        self.title_rule: Callable[[], Inside | None] = lambda: None
        self.store = store
        self.written = 0
        self.dropped: Counter[str] = Counter()
        self.redactions: Counter[str] = Counter()

    def emit(self, event: NormalizedEvent) -> bool:
        """Gate, then persist. True when the event was let in, False when it was dropped.
        A True that could not be kept is counted as lost in ``stats()``."""
        result = self.gate_fn(event, self.allowlist, self.diff_policy, self.app_policy,
                              self.title_rule())
        if isinstance(result, Dropped):
            self.dropped[result.reason] += 1
            return False

        if result.privacy is not None:
            for r in result.privacy.redactions:
                self.redactions[r] += 1

        if self._was_forgotten(result):
            self.dropped["forgotten"] += 1
            return False

        self.written += 1
        stored = result.to_dict()
        try:
            self.store.add_event(stored)
        except Exception as exc:        # nobody foresaw it, and it must not cost the event
            self.store.set_aside(stored, f"unexpected {type(exc).__name__}")
        return True

    def _was_forgotten(self, event: NormalizedEvent) -> bool:
        """A copy of something the user asked to forget must not land again."""
        try:
            return self.store.is_forgotten(event.to_dict())
        except Exception as exc:        # when in doubt, record it
            self.store.report(f"unexpected {type(exc).__name__}")
            return False

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "EventBus":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def stats(self) -> dict[str, object]:
        return {
            "written": self.written,
            "dropped_total": sum(self.dropped.values()),
            "dropped": dict(self.dropped),
            "redactions": dict(self.redactions),
            "database": self.store.health(),
        }
