"""Subprocess launch flags shared by every place this package shells out.

``pythonw`` (the tray, the autostart launcher) has no console, so a console child
such as ``git.exe`` or ``taskkill`` is given a brand-new *visible* one — one flashing
window per launch. ``CREATE_NO_WINDOW`` suppresses it. The attribute only exists on
Windows, hence the ``getattr``: ``0`` is the neutral value everywhere else.

A leaf module (imports nothing from the package) so ``gitlog``, ``generated``,
``deploy``, ``synthrun`` and the adapters can all depend on it without a cycle.
Pass it as ``creationflags=NO_WINDOW``.
"""
from __future__ import annotations

import subprocess

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
