"""tl serve — the local dashboard (M10): give the journal a face.

A read-only, stdlib-only web UI over the artifacts the pipeline already writes:
the per-project ``overview.md``, the cross-project ``executive_summary.md``, the
``daily.md`` feed, and a reconciled ``Timeline`` of the captured day — plus a live
capture badge read from ``data/daemon_status.json``.

Why this exists: the journal prose is already good; it just had no face. A local
dashboard is what makes the project screenshot-able and is the surface every later
phase (agent reports, cloud sync) renders into.

Design follows the repo's "pure core + thin driver" rule: the HTML is built by
**pure functions** (``md_to_html``, ``render_page``, ``overview_html`` …) that are
unit-tested directly; the ``http.server`` handler is a thin driver. No new runtime
dependencies — markdown is rendered by a tiny, escaping converter that covers
exactly the subset our journal uses. Nothing here touches an LLM or the privacy gate
(it only reads already-gated, already-synthesized output).
"""

from __future__ import annotations

import html
import json
import os
import re
import secrets
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from throughlog import config as cfgmod
from throughlog import diskcrypt, keystore, oldtime, retention, store, titles, upgrade
from throughlog.timeline import save_count
from throughlog.config import BASE_DIR, data_dir, load_config, load_projects
from throughlog.safejson import UnreadableFile
from throughlog.schema import (
    FOCUS_SESSION, DEEP_WORK, LONG_RUN, FILE_CHANGE, GIT_COMMIT,
    NARRATION, CLIPBOARD, AGENT_REPORT,
)

DEFAULT_PORT = 8799   # not 8787, so older agent hooks cannot reach the dashboard by mistake


# --------------------------------------------------------------------------- #
# Markdown + journal presentation.
#
# ``md_to_html`` is a tiny, safe converter for the journal subset (NO third-party
# dep) that escapes everything before re-marking a known set of constructs. It
# and the grouping/collapsing renderers live in ``throughlog.journal_view`` — a
# pure, I/O-free core — leaving this module the thin HTTP driver it should be.
# It is re-exported here because it is part of this module's public surface.
# --------------------------------------------------------------------------- #
from throughlog import journal_view, synthesize  # noqa: E402  (after the constants)
from throughlog.journal_view import (          # noqa: E402
    md_to_html, render_day_page, render_overview, render_summary_page,
)

_LEADING_TIME = re.compile(r"^\[\d{1,2}:\d{2}\]\s*")


def _expand(u: Any) -> bool:
    """``?expand=1`` — the JS-free "open everything" switch on the journal pages.

    It exists for find-in-page: a browser cannot be relied on to open a
    ``<details>`` when Ctrl+F matches text inside it, so there has to be a way to
    render the whole document flat. Anything unparseable means "collapsed", which
    is the cheap answer.
    """
    try:
        return parse_qs(getattr(u, "query", "") or "").get("expand", [""])[0] == "1"
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------- #
# Status badge (read from the capture supervisor's heartbeat file)
# --------------------------------------------------------------------------- #
def read_status(data_dir_path: Path) -> dict[str, Any] | None:
    p = data_dir_path / "daemon_status.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def status_badge(status: dict[str, Any] | None, *, now: datetime | None = None,
                 stale_after_sec: float = 120.0) -> tuple[str, str]:
    """(css_class, label) for the live-capture badge. A heartbeat older than
    ``stale_after_sec`` is treated as offline even if the file says ``alive``."""
    if not status:
        return ("off", "Not running")
    hb = str(status.get("heartbeat", ""))
    stale = True
    try:
        dt = datetime.fromisoformat(hb)
        ref = now or datetime.now(dt.tzinfo)
        stale = (ref - dt).total_seconds() > stale_after_sec
    except (ValueError, TypeError):
        stale = True
    if not status.get("alive", False) or stale:
        seen = hb[11:16] if len(hb) >= 16 else hb
        return ("off", f"Offline · last seen {seen}" if hb else "Offline")
    if status.get("paused"):
        return ("paused", "Paused")
    return ("live", "Recording")


def capture_is_live(data_dir_path: str | Path, *,
                    now: datetime | None = None) -> bool:
    """True if a capture supervisor is currently recording/paused (a fresh heartbeat
    in ``daemon_status.json``). Lets ``tl up`` avoid starting a SECOND engine when
    capture is already running — via the tray or ``tl capture`` — so the badge stays
    truthful across all three launch surfaces and events are never double-written."""
    cls, _ = status_badge(read_status(Path(data_dir_path)), now=now)
    return cls in ("live", "paused")


# --------------------------------------------------------------------------- #
# Journal discovery + small readers
# --------------------------------------------------------------------------- #
def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _overview_title(overview_path: Path) -> str:
    for line in _read(overview_path).splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def discover_projects(journal_dir: Path,
                      registry: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """[(project_id, display_name)] for every ``project_*`` dir that has output."""
    registry = registry or {}
    out: list[tuple[str, str]] = []
    if journal_dir.exists():
        for d in sorted(journal_dir.glob("project_*")):
            if not d.is_dir():
                continue
            pid = d.name[len("project_"):]
            name = registry.get(pid) or _overview_title(d / "overview.md") or pid
            out.append((pid, name))
    return out


def _overview_excerpt(overview_md: str, limit: int = 240) -> str:
    """The first prose paragraph under '## Current State' (or the first paragraph),
    truncated — used for the project card preview."""
    lines = overview_md.splitlines()
    body: list[str] = []
    capturing = False
    for line in lines:
        if line.startswith("## "):
            if capturing:
                break
            capturing = "current state" in line.lower()
            continue
        if capturing and line.strip():
            body.append(line.strip())
        elif capturing and body:
            break
    text = " ".join(body) or _first_paragraph(overview_md)
    text = re.sub(r"[*`#]", "", text).strip()
    return (text[:limit] + "…") if len(text) > limit else text


def _first_paragraph(md: str) -> str:
    buf: list[str] = []
    for line in md.splitlines():
        if line.startswith("#") or not line.strip():
            if buf:
                break
            continue
        buf.append(line.strip())
    return " ".join(buf)


# --------------------------------------------------------------------------- #
# Page shell (CSS + nav)
# --------------------------------------------------------------------------- #
_CSS = """
@font-face{font-family:"Space Grotesk";font-style:normal;font-weight:300 700;
font-display:swap;src:url("/static/space-grotesk.ttf") format("truetype")}
:root{--bg:#0f1115;--panel:#171a21;--panel2:#1d212b;--bd:#262b36;--fg:#e6e9ef;
--mut:#9aa4b2;--acc:#7aa2f7;--green:#3fb950;--amber:#d29922;--grey:#6e7681;
--display:"Space Grotesk",-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.55 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif}
.brand,h1,h2,h3{font-family:var(--display)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
code{background:#11141a;border:1px solid var(--bd);border-radius:5px;
padding:.05em .4em;font:13px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace}
header{display:flex;align-items:center;justify-content:space-between;
padding:14px 22px;border-bottom:1px solid var(--bd);background:var(--panel)}
.brand{font-size:17px}.brand .sub{color:var(--mut);font-size:12px;margin-left:6px}
.badge{display:inline-flex;align-items:center;gap:8px;font-size:13px;
padding:6px 12px;border-radius:999px;border:1px solid var(--bd);background:var(--panel2)}
.badge .dot{width:9px;height:9px;border-radius:50%;background:var(--grey)}
.badge.live .dot{background:var(--green);box-shadow:0 0 0 3px rgba(63,185,80,.18)}
.badge.paused .dot{background:var(--amber)}
.badge.private .dot{background:var(--acc)}.badge.private{margin-left:auto;margin-right:16px}
.badge.live{color:#7ee2a8}.badge.paused{color:#f0d58c}
.layout{display:grid;grid-template-columns:240px 1fr;min-height:calc(100vh - 57px)}
nav{border-right:1px solid var(--bd);background:var(--panel);padding:16px 12px}
nav a{display:block;padding:8px 12px;border-radius:8px;color:var(--fg);margin-bottom:2px}
nav a:hover{background:var(--panel2);text-decoration:none}
nav a.active{background:var(--acc);color:#0b0e14;font-weight:600}
.navlabel{color:var(--mut);font-size:11px;text-transform:uppercase;
letter-spacing:.08em;margin:18px 12px 6px}
main{padding:26px 30px;max-width:980px}
h1{font-size:24px;margin:.2em 0 .6em}h2{font-size:18px;margin:1.1em 0 .5em}
h3{font-size:15px;color:var(--mut);margin:1em 0 .3em;text-transform:uppercase;
letter-spacing:.04em}
.sech{margin-top:4px}
.card{background:var(--panel);border:1px solid var(--bd);border-radius:14px;
padding:18px 22px;margin-bottom:22px}
.card.overview h1{border-bottom:1px solid var(--bd);padding-bottom:.3em}
hr{border:0;border-top:1px solid var(--bd);margin:18px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}
.pcard{background:var(--panel2);border:1px solid var(--bd);border-radius:12px;
padding:16px 18px;display:block;color:var(--fg)}
.pcard:hover{border-color:var(--acc);text-decoration:none}
.pcard b{display:block;margin-bottom:6px}
.pcard p{color:var(--mut);font-size:13px;margin:0}
.empty{color:var(--mut)}
/* The board: one card per project — time, threads, buttons. Wider than .grid's
   cards because a thread is a sentence, and a sentence wrapped to four lines is
   the wall this page exists to stop being. */
.board{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px}
.board .pboard{margin:0;display:flex;flex-direction:column;gap:10px}
.board h3{margin:0;font-family:var(--display);font-size:16px;color:var(--fg);
text-transform:none;letter-spacing:0}
.board h3 a{color:var(--fg)}
.small{font-size:12px}
.ptime{display:flex;align-items:center;gap:8px}
.ptime b{font-size:20px;font-family:var(--display)}
.spark{overflow:visible;margin-left:auto}
.spark .sb{fill:var(--acc)}
.spark .sb.z{fill:var(--bd)}
.tlabel{text-transform:uppercase;letter-spacing:.05em;font-size:11px;
border-top:1px solid var(--bd);padding-top:9px}
ul.threads{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:5px}
ul.threads li{font-size:13px}
.board .btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:auto;padding-top:4px}
.board .btn{padding:6px 12px;font-size:13px}
.reads{display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:14px}
/* "Where you left off" — the strip above a project's prose. The day rows are a
   grid rather than a flex row so the dates and durations line up into columns
   you can scan down, which is the whole point of five days at once. */
.leftoff .lo-days{display:flex;flex-direction:column;gap:2px;margin-bottom:4px}
.lo-day{display:grid;grid-template-columns:96px 62px 1fr auto;gap:10px;
align-items:baseline;padding:6px 8px;border-radius:8px}
.lo-day:hover{background:var(--panel2)}
.lo-when{color:var(--mut);font-size:13px}
.lo-dur{font-family:var(--display);font-size:14px}
.lo-what{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lo-chips{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}
.lo-cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));
gap:14px 22px;margin-top:6px}
.lo-col{display:flex;flex-direction:column;gap:8px}
.pills{display:flex;gap:6px;flex-wrap:wrap}
@media(max-width:700px){.lo-day{grid-template-columns:1fr auto}
.lo-what{grid-column:1/-1;white-space:normal}.lo-chips{display:none}}
.timeline{display:flex;flex-direction:column;gap:2px}
.ev{display:grid;grid-template-columns:54px 92px 1fr;gap:12px;align-items:baseline;
padding:7px 10px;border-radius:8px}
.ev:hover{background:var(--panel2)}
.ev .evt{color:var(--mut);font:13px ui-monospace,Consolas,monospace}
.ev .evk{font-size:11px;text-transform:uppercase;letter-spacing:.04em;
color:var(--mut);border-left:3px solid var(--grey);padding-left:8px}
.ev.focus .evk,.ev.deep .evk{border-color:var(--acc)}
.ev.commit .evk{border-color:var(--green)}
.ev.file .evk{border-color:#a371f7}
.ev.note .evk{border-color:var(--amber)}
.ev.agent .evk{border-color:#f778ba}
.ev .evb{font-size:14px}
.btn{font:14px inherit;cursor:pointer;color:var(--fg);background:var(--panel2);
border:1px solid var(--bd);border-radius:8px;padding:8px 14px}
.btn:hover{border-color:var(--acc)}.btn.primary{background:var(--acc);color:#0b0e14;
border-color:var(--acc);font-weight:600}.btn.warn{border-color:var(--amber)}
.problem{border:1px solid var(--amber);border-radius:8px;padding:8px 12px;margin:0 0 14px}
.controls{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.controls form{display:inline;margin:0}
.ask form{display:flex;gap:8px;margin:.4em 0 0}
.ask .askin{flex:1;font:15px inherit;color:var(--fg);background:var(--panel2);
border:1px solid var(--bd);border-radius:8px;padding:9px 12px}
.ask .askin:focus{outline:none;border-color:var(--acc)}
.answer{margin-top:14px;border-top:1px solid var(--bd);padding-top:10px}
.chart text{fill:var(--mut);font:12px -apple-system,Segoe UI,Roboto,sans-serif}
.chart .lbl{fill:var(--fg)}
.chart rect{fill:var(--acc)}
.fld{display:block;margin:.6em 0}
.fld label{display:block;color:var(--mut);font-size:13px;margin-bottom:4px}
.fld input[type=text],.fld input[type=password],.fld input[type=number],
.fld textarea{width:100%;
font:14px inherit;color:var(--fg);background:var(--panel2);border:1px solid var(--bd);
border-radius:8px;padding:8px 11px}
.fld textarea{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
font-size:13px;resize:vertical}
.fld select{appearance:none;-webkit-appearance:none;width:100%;max-width:260px;
font:14px inherit;color:var(--fg);color-scheme:dark;cursor:pointer;
background:linear-gradient(180deg,var(--panel2),#191d27);
border:1px solid var(--bd);border-radius:10px;padding:10px 40px 10px 13px;
background-image:url("data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='12'%20height='12'%20viewBox='0%200%2012%2012'%3E%3Cpath%20d='M2.5%204.5l3.5%203.5%203.5-3.5'%20stroke='%237aa2f7'%20stroke-width='1.6'%20fill='none'%20stroke-linecap='round'%20stroke-linejoin='round'/%3E%3C/svg%3E"),linear-gradient(180deg,var(--panel2),#191d27);
background-repeat:no-repeat;background-position:right 14px center,0 0;background-size:12px,100%;
transition:border-color .15s ease,box-shadow .15s ease}
.fld select:hover{border-color:var(--acc)}
.fld select:focus{outline:none;border-color:var(--acc);
box-shadow:0 0 0 3px rgba(122,162,247,.20)}
.fld select option{background:var(--panel2);color:var(--fg)}
.fld select option:checked{background:var(--panel2);color:var(--acc)}
.fld .hint{display:block;color:var(--mut);font-size:12px;margin-top:10px;line-height:1.4}
.fld.row{display:flex;align-items:center;gap:8px}.fld.row label{margin:0}
.proj{display:flex;justify-content:space-between;gap:12px;padding:9px 0;
border-bottom:1px solid var(--bd)}.proj:last-child{border-bottom:0}
.proj .meta{color:var(--mut);font-size:12px}
.note{color:var(--amber);font-size:13px;margin:.3em 0}
.ok{color:var(--green);font-size:13px;margin:.3em 0}
.tl-inv{width:100%;border-collapse:collapse;font-size:13px}
.tl-inv th{text-align:left;color:var(--mut);font-weight:600;font-size:12px;
padding:4px 10px 6px 0;border-bottom:1px solid var(--bd);white-space:nowrap}
.tl-inv td{padding:4px 10px 4px 0;border-bottom:1px solid var(--bd);vertical-align:top}
.tl-inv tr:last-child td{border-bottom:0}
.tl-inv code{font-size:12px;color:var(--acc)}
/* --- journal_view: weeks > days > sections, native <details>, no JS -------- */
.jv h2{font-size:20px;margin:.2em 0 .7em}
.jv .tools{margin:0 0 14px;font-size:13px}
.jv .tools .mut{color:var(--mut)}
.jv .proj-head{font-size:15px;color:var(--acc);text-transform:none;letter-spacing:0;
margin:22px 0 8px;padding-bottom:6px;border-bottom:1px solid var(--bd)}
.jv .proj-head:first-of-type{margin-top:4px}
details.grp{border:1px solid var(--bd);border-radius:10px;margin:8px 0;
background:var(--panel2)}
details.grp>summary{display:flex;align-items:center;gap:8px;flex-wrap:wrap;
padding:10px 14px;cursor:pointer;list-style:none;border-radius:10px;
transition:background .12s ease}
details.grp>summary::-webkit-details-marker{display:none}
details.grp>summary::before{content:"";flex:none;width:0;height:0;
border-left:5px solid var(--mut);border-top:4px solid transparent;
border-bottom:4px solid transparent;transition:transform .15s ease}
details.grp[open]>summary::before{transform:rotate(90deg)}
details.grp>summary:hover{background:#20242e}
details.grp>summary:hover::before{border-left-color:var(--acc)}
details.grp .gtitle{font-family:var(--display);font-size:14px}
details.grp .gtitle.mut{color:var(--mut)}
details.grp .dow,details.grp .tag{color:var(--mut);font-size:12px}
details.grp .tag{font:11px ui-monospace,Consolas,monospace;opacity:.7}
details.grp .dbody{padding:2px 14px 12px;border-top:1px solid var(--bd)}
details.grp.lvl0{background:var(--panel2)}
details.grp.lvl0>summary .gtitle{font-size:15px;font-weight:600}
details.grp.lvl1{background:#191d26}
details.grp.lvl2,details.grp.lvl3{background:#161a22}
details.grp.lvl3{margin:6px 0}
details.grp.lvl3>summary{padding:7px 12px}
details.grp.mutgrp>summary .chip{opacity:.75}
.chip{display:inline-flex;align-items:center;gap:4px;font-size:11px;color:var(--mut);
background:var(--panel);border:1px solid var(--bd);border-radius:999px;padding:1px 9px;
white-space:nowrap}
.chip b{color:var(--fg);font-weight:600}
.chip.sub{background:transparent}
.chip.mut{background:transparent;border-style:dashed;opacity:.8}
.jv h4.sub{font-size:12px;color:var(--mut);text-transform:uppercase;
letter-spacing:.05em;margin:14px 0 .2em;font-family:var(--display)}
.jv .dbody>*:first-child{margin-top:6px}
ul.files{margin:6px 0;padding-left:20px;columns:2;column-gap:26px}
ul.files li{font:13px ui-monospace,SFMono-Regular,Consolas,monospace;
break-inside:avoid;margin:1px 0}
ul.files .dg{color:var(--mut);font-size:11px}
@media (max-width:760px){ul.files{columns:1}}
.jv .statusbar{color:var(--mut);font-size:13px;border-bottom:1px solid var(--bd);
padding-bottom:10px;margin-bottom:4px}
/* --- the day's shape: ribbon + one row per block --------------------------- */
.daynav{display:flex;gap:10px;align-items:center;flex-wrap:wrap;color:var(--mut)}
.dayhead{color:var(--mut);font-size:13px;margin:0 0 14px}
.dayhead b{color:var(--fg);font-size:15px}
.ribbon{position:relative;margin:6px 0 4px}
.ribbon .axis{position:relative;height:16px}
.ribbon .tick{position:absolute;top:0;transform:translateX(-50%)}
.ribbon .tick i{display:block;width:1px;height:5px;margin:0 auto;background:var(--bd)}
.ribbon .tick em{display:block;font:10px ui-monospace,Consolas,monospace;
color:var(--mut);font-style:normal}
.ribbon .lane{position:relative;height:18px;margin-bottom:3px;border-radius:4px;
background:linear-gradient(90deg,var(--panel2),var(--panel2))}
.ribbon .bar{position:absolute;top:0;height:18px;border-radius:4px;
background:var(--grey);min-width:2px}
.legend{display:flex;gap:14px;flex-wrap:wrap;color:var(--mut);font-size:11px;
margin:8px 0 16px}
.legend .lg{display:inline-flex;align-items:center;gap:5px}
.legend i{width:10px;height:10px;border-radius:3px;background:var(--grey);
display:inline-block}
.k-work{background:var(--acc)!important}.k-meeting{background:#bb86fc!important}
.k-review{background:#4dd0c4!important}.k-docs{background:var(--amber)!important}
.k-agent{background:#f778ba!important}.k-run{background:#c98a3a!important}
.k-idle{background:#39404e!important}.k-private{background:#4a5162!important}
details.grp.blk>summary .btime{font:12px ui-monospace,Consolas,monospace;
color:var(--mut);flex:none}
details.grp.blk>summary .bkind{font-size:11px;color:#0b0e14;font-weight:600;
border-radius:999px;padding:1px 8px;flex:none}
details.grp.blk>summary .bkind.k-idle,details.grp.blk>summary .bkind.k-private{
color:var(--fg)}
details.grp.blk .timeline{margin:6px 0}
.jv .statusbar p{margin:0}
.jv .panel{border-top:1px solid var(--bd);padding-top:2px;margin-top:16px}
.jv .panel:first-of-type{border-top:0}
.jv .panel h2{font-size:15px;color:var(--mut);text-transform:uppercase;
letter-spacing:.04em;margin:10px 0 .3em}
.jv .jump{margin-top:20px;padding-top:14px;border-top:1px solid var(--bd)}
"""


def render_page(title: str, body: str, *, projects: list[tuple[str, str]],
                active: str = "", status: dict[str, Any] | None = None,
                privacy_mode: bool = False, titles_problem: str = "") -> str:
    badge_cls, badge_lbl = status_badge(status)
    problems = [store.problem_line(status) if badge_cls != "off" else "", titles_problem]
    mode = ('<div class="badge private"><span class=dot></span>Privacy mode on</div>'
            if privacy_mode else "")
    for problem in filter(None, problems):
        body = f'<div class=problem role=status>{html.escape(problem)}</div>{body}'
    proj_links = "".join(
        f'<a href="/project/{html.escape(pid, quote=True)}"'
        f' class="{"active" if active == pid else ""}">{html.escape(name)}</a>'
        for pid, name in projects
    ) or '<div class="navlabel" style="margin:6px 12px">none yet</div>'
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)} · ThroughLog</title><style>{_CSS}</style></head><body>"
        '<header><div class=brand><b>ThroughLog</b>'
        '<span class=sub>private · local</span></div>'
        f'{mode}<div class="badge {badge_cls}"><span class=dot></span>{html.escape(badge_lbl)}</div></header>'
        '<div class=layout><nav>'
        f'<a href="/" class="{"active" if active == "overview" else ""}">Overview</a>'
        f'<a href="/timeline" class="{"active" if active == "timeline" else ""}">Timeline</a>'
        f'<a href="/summaries" class="{"active" if active == "summaries" else ""}">Summaries</a>'
        f'<a href="/settings" class="{"active" if active == "settings" else ""}">Settings</a>'
        '<div class=navlabel>Projects</div>'
        f"{proj_links}</nav>"
        f"<main>{body}</main></div></body></html>"
    )


# --------------------------------------------------------------------------- #
# Views (pure, given the on-disk artifacts)
# --------------------------------------------------------------------------- #
def recent_day_labels(today: str, n: int = journal_view.SPARK_DAYS) -> list[str]:
    """The last ``n`` calendar days ending at ``today``, oldest first, ISO.

    Calendar days and not "the days that have a file": a fixed axis is what makes
    a gap in the sparkline mean *nothing happened* rather than *nothing was
    written*, and what makes two projects' weeks line up under each other.
    """
    try:
        end = datetime.strptime(str(today)[:10], "%Y-%m-%d").date()
    except ValueError:
        end = datetime.now().date()
    return [(end - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


def week_shapes(data_dir_path: Path, journal_dir_path: Path,
                day_labels: list[str],
                projects: list[dict[str, Any]] | None = None) -> list[Any]:
    """A :class:`blocks.DayShape` for each of ``day_labels`` that has one.

    Saved shape first, raw day second — a read-through with a warm path. The
    saved shape is a few kilobytes and already folded; folding a raw day costs
    real time (a heavy day in this store is 16 MB), so the raw path exists only
    to cover the days between the last synthesis and now, and shrinks to nothing
    as the nightly run writes them.

    Attribution still comes from ``projects.json`` on the raw path, because
    ``day_events`` recategorizes — a project adopted today is credited for the
    days it worked on before it was tracked.
    """
    from throughlog import blocks as blocksmod
    out: list[Any] = []
    for label in day_labels:
        key = label.replace("-", "")
        saved = synthesize.load_day_shape(journal_dir_path, key)
        if saved is not None:
            out.append(saved)
            continue
        events = day_events(data_dir_path, key, projects or [])
        if not events:
            continue
        fold = blocksmod.day_fold(key, events)
        out.append(blocksmod.DayShape(date=label, blocks=tuple(fold.blocks),
                                      machine_sec=blocksmod.machine_seconds(events)))
    return out


def _hours_note(folder: Path, days: list[str]) -> str:
    """Why the hours of ``days`` are missing or low, where the old recorder counted them."""
    text = oldtime.note(folder, days)
    return f'<p class="mut small">{html.escape(text)}</p>' if text else ""


def board_html(journal_dir: Path, projects: list[tuple[str, str]], *,
               data_dir_path: Path | None = None, today: str = "") -> str:
    """The project board: per project, time this week, what is open, buttons."""
    if not projects:
        return ('<section class="card"><p class="empty">No journal yet. Run '
                '<code>python -m throughlog.cli synthesize --replay --no-llm</code> '
                'then refresh.</p></section>')
    labels = recent_day_labels(today or datetime.now().date().isoformat())
    shapes: list[Any] = []
    if data_dir_path is not None:
        try:
            shapes = week_shapes(data_dir_path, journal_dir, labels,
                                 _safe_load_projects())
        except Exception:       # a view must never be the thing that 500s
            shapes = []
    per = journal_view.project_day_seconds(shapes)
    cards: list[journal_view.BoardCard] = []
    for pid, name in projects:
        pdir = journal_dir / f"project_{pid}"
        days = per.get(pid, {})
        cards.append(journal_view.BoardCard(
            pid=pid, name=name,
            threads=tuple(journal_view.parse_threads(_read(pdir / "overview.md"))),
            week=tuple(days.get(d, 0) for d in labels),
            day_labels=tuple(labels),
            has_entries=(pdir / "entries").is_dir()
            and any((pdir / "entries").glob("*.md")),
            has_archive=(pdir / "archive.md").exists(),
        ))
    note = _hours_note(journal_dir, labels) if shapes else ""
    return note + journal_view.render_board(cards, measured=bool(shapes))


def overview_html(journal_dir: Path, projects: list[tuple[str, str]], *,
                  controls_html: str = "", chart_svg: str = "",
                  ask_html: str = "", data_dir_path: Path | None = None,
                  today: str = "") -> str:
    """``/`` — a board and a launchpad, not a reading surface.

    The executive summary, the latest period summary and the daily feed all used
    to open here, three walls of prose above the projects. They are the things
    you read *deliberately*, and they are all still one click away at
    ``/summaries``; what this page is actually opened for is to see what is
    still open and go somewhere. So it leads with state — time this week, open
    threads, buttons — and links to the prose instead of printing it.
    """
    parts: list[str] = ["<h1>Overview</h1>"]

    if controls_html:
        parts.append(controls_html)
    if ask_html:
        parts.append(ask_html)
    if chart_svg:
        parts.append('<h2 class="sech">Time per project (today)</h2>'
                     f'<section class="card chart">{chart_svg}</section>')

    parts.append('<h2 class="sech">Projects</h2>')
    parts.append(board_html(journal_dir, projects, data_dir_path=data_dir_path,
                            today=today))

    reads: list[str] = []
    sdir = journal_dir / "summaries"
    if sdir.is_dir() and any(sdir.glob("*.md")):
        reads.append('<a href="/summaries">Weekly &amp; monthly summaries →</a>')
    if _read(journal_dir / "executive_summary.md").strip() or \
            _read(journal_dir / "daily.md").strip():
        reads.append('<a href="/summaries">Executive summary &amp; daily feed →</a>')
    if reads:
        parts.append('<section class="card reads">'
                     + " &nbsp;·&nbsp; ".join(reads) + "</section>")
    return "\n".join(parts)


def project_html(journal_dir: Path, pid: str) -> str:
    pdir = journal_dir / f"project_{pid}"
    overview = _read(pdir / "overview.md")
    if not overview.strip():
        return ('<section class="card"><p class="empty">No overview for this project '
                'yet.</p></section>')
    pid_q = html.escape(pid, quote=True)
    links: list[str] = []
    if (pdir / "archive.md").exists():
        links.append(f'<a href="/archive/{pid_q}">View full archive →</a>')
    if (pdir / "entries").is_dir() and any((pdir / "entries").glob("*.md")):
        links.append(f'<a href="/entries/{pid_q}">View detailed entries →</a>')
    links_html = (f'<p class="jump">{" &nbsp;·&nbsp; ".join(links)}</p>'
                  if links else "")
    # Above the prose, not instead of it: the overview says what the project is,
    # and this says what state you put it down in. Guarded because a view must
    # never be the thing that 500s a page whose prose is sitting right there.
    try:
        leftoff = journal_view.render_leftoff(
            journal_view.build_leftoff(
                oldtime.without_hours(_read(pdir / "archive.md"), journal_dir), overview))
    except Exception:
        leftoff = ""
    return leftoff + render_overview(overview, extra_html=links_html)


def archive_html(journal_dir: Path, pid: str, *, expand: bool = False) -> str:
    archive = _read(journal_dir / f"project_{pid}" / "archive.md")
    if not archive.strip():
        return '<section class="card"><p class="empty">No archive yet.</p></section>'
    pid_q = html.escape(pid, quote=True)
    back = f'<p><a href="/project/{pid_q}">← back to overview</a></p>'
    body = render_day_page(oldtime.without_hours(archive, journal_dir), expand=expand,
                           base=f"/archive/{quote(pid)}",
                           empty="No archive yet.")
    note = _hours_note(journal_dir, re.findall(r"(?m)^## (\d{4}-\d{2}-\d{2})", archive))
    return f"{back}{note}{body}"


def entries_html(journal_dir: Path, pid: str, month: str | None = None, *,
                 expand: bool = False) -> str:
    """Render ONE month of the tier-2 detailed entries (newest by default), with links to
    the other months — never the whole year as a single page. ``month`` is honored only
    when it matches an existing month file, so a crafted value can never escape the dir."""
    entries_dir = journal_dir / f"project_{pid}" / "entries"
    months = sorted((p.stem for p in entries_dir.glob("*.md")), reverse=True) \
        if entries_dir.is_dir() else []
    if not months:
        return ('<section class="card"><p class="empty">No detailed entries yet.</p>'
                '</section>')
    sel = month if month in months else months[0]
    pid_q = html.escape(pid, quote=True)
    back = f'<p><a href="/project/{pid_q}">← back to overview</a></p>'
    nav = " &nbsp;·&nbsp; ".join(
        (f'<strong>{html.escape(m)}</strong>' if m == sel
         else f'<a href="/entries/{pid_q}/{html.escape(m, quote=True)}">{html.escape(m)}</a>')
        for m in months)
    body = render_day_page(oldtime.without_hours(_read(entries_dir / f"{sel}.md"), journal_dir),
                           expand=expand,
                           base=f"/entries/{quote(pid)}/{quote(sel)}",
                           empty="No detailed entries yet.")
    return (f'{back}<section class="card"><p>Entry periods: {nav}</p></section>{body}')


_PROSE_OPEN_LINES = 30


def _prose_tail(journal_dir: Path) -> str:
    """The executive summary and the daily feed, collapsed, below the periods.

    These moved off ``/`` when it became a board — but "cut from the home page"
    had to mean *moved*, not deleted, so they live here with the rest of the
    reading. Collapsed because the daily feed is the whole corpus of daily
    paragraphs: on this store it is the longest single document the dashboard
    renders, and opening it by default is how a reading page becomes a wall
    again.
    """
    out: list[str] = []
    for name, title in (("executive_summary.md", "Executive summary"),
                        ("daily.md", "Daily feed")):
        md = _read(journal_dir / name)
        if not md.strip():
            continue
        lines = len(md.splitlines())
        # Short enough to read at a glance opens; the daily feed — every daily
        # paragraph ever written, and growing — does not.
        open_ = " open" if lines <= _PROSE_OPEN_LINES else ""
        out.append(f'<section class="card jv">'
                   f'<details class="grp lvl0"{open_}><summary>'
                   f'<span class="gtitle">{title}</span>'
                   f'<span class="chip mut"><b>{lines}</b>lines</span>'
                   f'</summary>{md_to_html(md)}</details></section>')
    return "".join(out)


def summary_html(journal_dir: Path, period: str | None = None, *,
                 expand: bool = False) -> str:
    """Render ONE period of the cross-project retrospective (newest by default), with links
    to the other periods. ``period`` is honored only when it matches an existing summary
    file stem, so a crafted value can never escape ``journal/summaries/``."""
    sdir = journal_dir / "summaries"
    periods = sorted((p.stem for p in sdir.glob("*.md")), reverse=True) \
        if sdir.is_dir() else []
    tail = _prose_tail(journal_dir)
    if not periods:
        return ('<h1>Summaries</h1><section class="card"><p class="empty">No weekly or '
                'monthly summaries yet. Turn one on in Settings → Journal &amp; summaries '
                '(and synthesize with an LLM key).</p></section>' + tail)
    sel = period if period in periods else periods[0]
    nav = " &nbsp;·&nbsp; ".join(
        (f'<strong>{html.escape(p)}</strong>' if p == sel
         else f'<a href="/summary/{html.escape(p, quote=True)}">{html.escape(p)}</a>')
        for p in periods)
    body = render_summary_page(_read(sdir / f"{sel}.md"), expand=expand,
                               base=f"/summary/{quote(sel)}")
    return (f'<h1>Summaries</h1><section class="card"><p>Periods: {nav}</p></section>'
            f"{body}{tail}")


_TYPE_CLASS = {
    FOCUS_SESSION: "focus", DEEP_WORK: "deep", LONG_RUN: "run",
    FILE_CHANGE: "file", GIT_COMMIT: "commit", NARRATION: "note",
    CLIPBOARD: "clip", AGENT_REPORT: "agent",
}


def timeline_events(data_dir_path: Path, date_key: str) -> list[Any]:
    """Reconciled events for a day. Falls back to the bundled replay corpus when no
    live capture exists yet, so the dashboard demos out of the box."""
    from throughlog import synthesize
    events_dir = data_dir_path / "events"
    day_file = events_dir / f"{date_key}.jsonl"
    days = store.captured_days(events_dir)
    candidates = [day_file] if day_file in days else days
    if not candidates:
        candidates = sorted((BASE_DIR / "data" / "events_replay").glob("*.jsonl"))
    events: list[Any] = []
    for c in candidates:
        events.extend(synthesize.load_events(c))
    return events


def day_files(data_dir_path: Path) -> dict[str, Path]:
    """``"20260808" -> path`` for every captured day, oldest key first.

    Falls back to the bundled replay corpus so the dashboard demos out of the box.
    Unlike :func:`timeline_events`, this never concatenates days: the Timeline is
    a view *of a day*, and a shape built from a month of files pretending to be
    one is not a shape.
    """
    ev = Path(data_dir_path) / "events"
    files = store.captured_days(ev)
    if not files:
        files = sorted((BASE_DIR / "data" / "events_replay").glob("*.jsonl"))
    return {f.stem: f for f in files if f.stem.isdigit() and len(f.stem) == 8}


def shape_days(journal_dir_path: Path) -> list[str]:
    """``["20260808", …]`` for every day with a saved shape in ``journal/shapes/``.

    Named in the store's ``YYYYMMDD`` form even though the files are ISO, so the
    two sources compose into one list of days without the caller translating.
    """
    sdir = Path(journal_dir_path) / synthesize.SHAPES_DIR
    if not sdir.exists():
        return []
    keys = (f.stem.replace("-", "") for f in sdir.glob("*.json"))
    return sorted(k for k in keys if k.isdigit() and len(k) == 8)


def all_days(data_dir_path: Path, journal_dir_path: Path | None = None) -> list[str]:
    """Every day the Timeline can draw: raw days, plus days only a shape survives.

    The union is what keeps *previous day* working across the retention boundary.
    Without it the arrows stop at the oldest raw file and the saved shapes are
    unreachable, which is the same as not having kept them.
    """
    days = set(day_files(data_dir_path))
    if journal_dir_path is not None:
        days |= set(shape_days(journal_dir_path))
    return sorted(days)


def resolve_day(days: dict[str, Path], requested: str) -> str:
    """The requested day if it was captured, else the most recent one.

    Landing on an empty "today" is the common case — the dashboard is usually
    opened to look at what already happened — so a day with no file resolves to
    the newest one that has content rather than to an empty page.

    With *nothing* captured there is no better day to offer, so the request is
    kept rather than resolved to the empty string: a first run before capture has
    written anything should read "no captured events for 2026-08-09", which is
    true and reassuring, not render a dateless page that looks broken.
    """
    if requested in days or not days:
        return requested
    return max(days)


def day_events(data_dir_path: Path, date_key: str,
               projects: list[dict[str, Any]] | None = None) -> list[Any]:
    """One day's events, attributed. Attribution is recomputed here, never read.

    ``categorize_events`` with no client is the deterministic signal stack alone —
    no LLM, no network — and it is the only way this page can know which project a
    block belongs to, because attribution is never frozen to disk
    (``run_pipeline`` recomputes it every run and writes nothing back)."""
    from throughlog import synthesize
    path = day_files(data_dir_path).get(date_key)
    if path is None:
        return []
    events = synthesize.load_events(path)
    try:
        from throughlog.categorize import categorize_events
        categorize_events(events, projects if projects is not None
                          else _safe_load_projects(), client=None)
    except Exception:
        pass                          # unattributed blocks still have a shape
    return events


def untracked_work(data_dir_path: Path, cfg: dict[str, Any],
                   projects: list[dict[str, Any]], *, now: datetime | None = None,
                   min_seconds: float = 900.0, limit: int = 5) -> list[Any]:
    """Folders (or editor workspaces) with recorded focus time that no project covers.

    Reads only events already on the log — this surfaces work, it never widens
    capture. It looks at the last days only, as long as titles outside projects are kept,
    and at nothing in privacy mode (``titles.suggestion_days``). Degrades to ``[]`` on
    any read problem — a suggestion card must never be able to break Settings."""
    from throughlog import adopt as adoptmod
    from throughlog.config import allowlist_roots
    from throughlog.privacy.allowlist import Allowlist
    from throughlog.timeline import load_jsonl

    try:
        files = titles.suggestion_days(Path(data_dir_path) / "events", cfg, now=now)
        raw: list[dict] = []
        for p in files:
            raw.extend(load_jsonl(p))
        if not raw:
            return []
        allow = Allowlist([str(r) for r in allowlist_roots(cfg, projects)])
        return adoptmod.suggest_untracked(
            raw, allow, min_seconds=min_seconds, limit=limit,
            search_roots=adoptmod.search_roots_from(projects),
            known_names=adoptmod.tracked_names(projects))
    except Exception:
        return []


def capture_inventory(data_dir_path: Path, *, days: int = 7) -> Any:
    """What the store actually holds, for the Settings "what's being captured" card.

    Bounded to the most recent ``days`` day-files for the same reason as
    :func:`untracked_work`: this runs on every Settings render, and a busy day is tens
    of thousands of events. A week is the right bound because the card is about the
    *shape* of capture, which saturates after a day or two — scanning the whole corpus
    would cost seconds to report the same field list. The count on the card names the
    window it measured, so the number is never presented as a lifetime total.

    Degrades to an empty inventory on any read problem; a disclosure card that can
    break Settings would teach people to stop opening it."""
    from throughlog.privacy import inventory as inv_mod
    try:
        return inv_mod.scan_events_dir(Path(data_dir_path) / "events", limit_days=days)
    except Exception:
        return inv_mod.Inventory()


def capture_inventory_html(inv: Any) -> str:
    """Render the inventory as a table of **key names and frequencies, never values**.

    That property is inherited from :mod:`throughlog.privacy.inventory`, which has no code
    path that can emit a window title or a path — which is the only reason this is safe to
    put on a web page at all. Everything is still escaped: a payload *key* comes from an
    adapter rather than from the world, but "the input is trusted" is exactly the assumption
    that stops being true the day someone adds an adapter.

    Measured from disk rather than derived from the schema, so it answers "what do you have
    on me?" with a fact instead of a promise — including the answer nobody wants, which is a
    key the gate was supposed to strip showing up in the list."""
    from throughlog.privacy import inventory as inv_mod
    if not getattr(inv, "events", 0):
        return ('<p class="empty">Nothing captured yet — this fills in once '
                'capture has run.</p>')
    rows = []
    for etype, key, n, meaning in inv_mod.rows(inv):
        total = inv.types.get(etype, 0) or 1
        rows.append(
            f'<tr><td class="meta">{html.escape(etype)}</td>'
            f'<td><code>{html.escape(key)}</code></td>'
            f'<td class="meta">{round(100 * n / total)}%</td>'
            f'<td>{html.escape(meaning) or "<span class=meta>&mdash;</span>"}</td></tr>')
    warn = ""
    if getattr(inv, "unexpected", None):
        names = ", ".join(sorted(inv.unexpected))
        warn = (f'<p class="note">Keys the gate should have stripped are present: '
                f'<b>{html.escape(names)}</b>. Please report this.</p>')
    return (f'<p class="empty" style="font-size:13px">Measured from the store itself: '
            f'{inv.events} events over the last {len(inv.days)} day(s). Field '
            f'<b>names</b> and how often they appear — never their values.</p>' + warn +
            '<div style="overflow-x:auto"><table class="tl-inv">'
            '<thead><tr><th>Event</th><th>Field</th><th>Seen</th><th>What it is</th>'
            '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


def _project_for_folder(folder: str, projects: list[dict[str, Any]]) -> dict[str, Any]:
    """The tracked project whose signal paths cover ``folder``, or ``{}``.

    Matched through ``Allowlist`` rather than string equality so a re-add resolves
    the same way capture does — case and separator normalization on Windows, and a
    subdirectory of a tracked path counting as covered by it. The containment runs in
    that direction only: a *parent* of a tracked folder is not that project."""
    from throughlog.privacy.allowlist import Allowlist
    try:
        want = str(Path(folder).expanduser().resolve())
    except OSError:
        return {}
    for p in projects:
        paths = [str(sp) for sp in (p.get("signals", {}) or {}).get("paths", []) or []]
        if paths and Allowlist(paths).allows(want):
            return p
    return {}


def backfill_project(entry: dict[str, Any], cfg: dict[str, Any],
                     projects: list[dict[str, Any]], data_dir_path: Path,
                     journal_dir_path: Path | None = None) -> int:
    """Replay a just-adopted project's git commits through the real bus.

    Cheap enough to run inside the POST: one bounded ``git log`` subprocess and a
    handful of ``bus.emit`` calls. Re-synthesis deliberately does *not* happen here —
    with an LLM it can take minutes, and a browser request is the wrong place for it,
    so the banner tells the user the recovered commits land at the next synthesis.

    ``projects`` must already contain ``entry``: the allowlist is derived from it, and
    the replayed commits are gated like any other event, so a stale registry would
    drop every one of them. Returns commits recovered; never raises — a failed replay
    must not undo an otherwise-successful project add."""
    from throughlog import adopt as adoptmod
    from throughlog.bus import EventBus
    from throughlog.config import allowlist_roots, diff_policy_from
    from throughlog.privacy.allowlist import Allowlist

    try:
        repos = adoptmod.repos_for_project(entry)
        if not repos:
            return 0
        ddir = Path(data_dir_path)
        bus = EventBus(ddir / "events",
                       Allowlist([str(r) for r in allowlist_roots(cfg, projects)]),
                       diff_policy=diff_policy_from(cfg, projects),
                       store=store.Database(ddir / store.DB_NAME))
        try:
            res = adoptmod.backfill_commits(bus.emit, repos, events_dir=ddir / "events",
                                            project_id=str(entry.get("id", "")),
                                            journal_dir=journal_dir_path)
        finally:
            bus.close()
        return res.commits_emitted
    except Exception:
        return 0


def _event_row(ev: Any) -> str:
    """One raw event, as a row. The unit both the flat list and a block body use."""
    from throughlog.synthesize import summarize_event
    line = (summarize_event(ev) or "").split("\n", 1)[0]
    text = _LEADING_TIME.sub("", line) or ev.type
    p = ev.payload or {}
    if p.get("folder"):
        n = save_count(p)
        text = f"build output in {p.get('path', '')}: {n} save{'' if n == 1 else 's'}"
    tm = ev.ts_wall[11:16] if len(ev.ts_wall) >= 16 else ev.ts_wall
    cls = _TYPE_CLASS.get(ev.type, "other")
    return (f'<div class="ev {cls}"><span class="evt">{html.escape(tm)}</span>'
            f'<span class="evk">{html.escape(ev.type)}</span>'
            f'<span class="evb">{html.escape(text)}</span></div>')


def timeline_html(events: list[Any]) -> str:
    """The raw flat list — every event, in order, nothing folded.

    Still reachable at ``?raw=1``, because this *is* the right view for the one
    job it was ever right for: auditing what was captured. It is simply not the
    right default, which is what :func:`day_shape_html` is for.
    """
    if not events:
        return ('<h1>Timeline</h1><section class="card"><p class="empty">No captured '
                'events yet.</p></section>')
    rows = [_event_row(ev) for ev in events]
    return (f'<h1>Timeline <span class="empty" style="font-size:14px">· {len(events)} '
            f'events</span></h1><section class="card"><div class="timeline">'
            f'{"".join(rows)}</div></section>')


def _day_nav(date_key: str, days: list[str], *, expand: bool) -> str:
    """Prev/next/raw links. Server-rendered, so the page still needs no JavaScript."""
    if not date_key:
        return "<h1>Timeline</h1>"
    idx = days.index(date_key) if date_key in days else -1
    prev_ = days[idx - 1] if idx > 0 else ""
    next_ = days[idx + 1] if 0 <= idx < len(days) - 1 else ""
    suffix = "&expand=1" if expand else ""
    label = f"{date_key[:4]}-{date_key[4:6]}-{date_key[6:]}"
    try:
        label += " · " + journal_view.day_label(
            datetime.strptime(date_key, "%Y%m%d").date())
    except ValueError:
        pass

    def link(key: str, text: str) -> str:
        if not key:
            return f'<span class="mut">{html.escape(text)}</span>'
        return (f'<a href="/timeline?date={html.escape(key, quote=True)}{suffix}">'
                f"{html.escape(text)}</a>")

    toggle = (f'<a href="/timeline?date={date_key}">↕ Collapse</a>' if expand
              else f'<a href="/timeline?date={date_key}&expand=1">↔ Expand all</a>')
    return (f'<h1>{html.escape(label)}</h1>'
            f'<p class="tools daynav">{link(prev_, "‹ Previous day")} '
            f'{link(next_, "Next day ›")} · {toggle} · '
            f'<a href="/timeline?date={date_key}&raw=1">raw event list</a></p>')


def _was_deleted(journal_dir_path: Path | None, date_key: str) -> bool:
    from throughlog import purged
    try:
        return journal_dir_path is not None and date_key in purged.days(journal_dir_path)
    except purged.Unknown:
        return False


def _iso_day(date_key: str) -> str:
    return f"{date_key[:4]}-{date_key[4:6]}-{date_key[6:]}"


def day_shape_html(data_dir_path: Path, date_key: str, days: list[str], *,
                   projects: list[dict[str, Any]] | None = None,
                   expand: bool = False,
                   journal_dir_path: Path | None = None) -> str:
    """The Timeline page: the day folded into blocks, with the raw rows inside them.

    Two sources, in that order. While the raw day is on disk it is folded live,
    which is what lets attribution follow ``projects.json`` on every read. Once
    retention has aged it out, the shape saved into ``journal/shapes/`` at
    synthesis time still draws the ribbon — the blocks without the rows inside
    them, which is the honest remainder. An event that arrives after that does not make
    the day whole again, so the saved shape stays (the raw list shows the event).
    """
    from throughlog import blocks as blocksmod
    plist = projects if projects is not None else _safe_load_projects()
    events = day_events(data_dir_path, date_key, plist)
    nav = _day_nav(date_key, days, expand=expand)
    if not events or _was_deleted(journal_dir_path, date_key):
        saved = (synthesize.load_day_shape(journal_dir_path, date_key)
                 if journal_dir_path is not None else None)
        if (saved is None or not saved.blocks) and not events:
            return (f'{nav}<section class="card"><p class="empty">No captured events '
                    "yet.</p></section>")
        if saved is not None and saved.blocks:
            return _saved_shape_html(
                saved, date_key, plist, nav, expand=expand,
                hours_note=_hours_note(journal_dir_path, [_iso_day(date_key)]))
    names = {str(p.get("id")): str(p.get("name") or p.get("id"))
             for p in plist or [] if p.get("id")}
    fold = blocksmod.day_fold(date_key, events)
    shape = blocksmod.DayShape(date=date_key, blocks=tuple(fold.blocks),
                               machine_sec=blocksmod.machine_seconds(events))
    # A day of commits and file saves has real work in it and no *measured*
    # session time, so leading with "0s recorded" states the opposite of the
    # truth. The block count is the honest headline in that case.
    lead = (f'<b>{html.escape(journal_view.fmt_dur(shape.active_sec))}</b> recorded · '
            if shape.active_sec else "")
    head = ('<p class="dayhead">' + lead
            + f'{len(fold.blocks)} blocks'
            + f' · {len(events)} events'
            + (f' · <span class="mut">{html.escape(journal_view.fmt_dur(shape.machine_sec))}'
               " machine activity</span>" if shape.machine_sec else "")
            + "</p>" + _hours_note(data_dir_path, [_iso_day(date_key)]))
    return journal_view.render_day_shape(
        fold, row_fn=_event_row,
        base_day=f"{date_key[:4]}-{date_key[4:6]}-{date_key[6:]}",
        names=names, expand=expand, nav_html=nav, head_html=head,
        raw_href=f"/timeline?date={date_key}&raw=1")


class _SavedFold:
    """A :class:`blocks.Fold` shape with no member events, for a purged day."""

    def __init__(self, shape: Any) -> None:
        from throughlog.blocks import Group
        self.groups = tuple(Group(b, ()) for b in shape.blocks)
        self.excluded: tuple[Any, ...] = ()


def _saved_shape_html(shape: Any, date_key: str, plist: list[dict[str, Any]],
                      nav: str, *, expand: bool = False, hours_note: str = "") -> str:
    """Draw a day whose raw events are gone, and say that is why it is thin.

    The distinction matters more than it looks: a day with no rows because
    nothing was captured and a day with no rows because the store aged out look
    identical, and only one of them means the tool stopped working.
    """
    names = {str(p.get("id")): str(p.get("name") or p.get("id"))
             for p in plist or [] if p.get("id")}
    lead = (f'<b>{html.escape(journal_view.fmt_dur(shape.active_sec))}</b> recorded · '
            if shape.active_sec else "")
    head = ('<p class="dayhead">' + lead + f"{len(shape.blocks)} blocks"
            + ' · <span class="mut">from the saved shape — the raw events for this '
              "day have aged out of <code>data/</code></span></p>" + hours_note)
    return journal_view.render_day_shape(
        _SavedFold(shape), row_fn=lambda ev: "",
        base_day=f"{date_key[:4]}-{date_key[4:6]}-{date_key[6:]}",
        names=names, expand=expand, nav_html=nav, head_html=head,
        empty_note="Raw events aged out; the shape is kept.")


# --------------------------------------------------------------------------- #
# Time-per-project chart (pure, deterministic — no LLM)
# --------------------------------------------------------------------------- #
def _fmt_dur(secs: int) -> str:
    """Compact human duration: ``95m`` -> ``1h35m``, ``40m`` -> ``40m``."""
    mins = max(0, int(secs)) // 60
    h, m = divmod(mins, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def project_durations(events: list[Any],
                      projects: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """[(display_name, seconds)] of session time attributed to each project, busiest
    first. Categorizes deterministically (``client=None`` — never touches the LLM)
    then sums ``duration_sec`` over focus/deep-work/long-run sessions.

    Machine runs are excluded (``throughlog/sysproc.py``). Relying on them simply
    failing to categorize would be luck: this is the one place on the dashboard that
    prints hours, so it states the rule itself.
    """
    from throughlog import sysproc
    from throughlog.categorize import categorize_events
    from throughlog.synthesize import group_by_project

    if not events or not projects:
        return []
    try:
        categorize_events(events, projects, client=None)
        groups = group_by_project(events)
    except Exception:
        return []
    names = {p["id"]: p.get("name", p["id"]) for p in projects}
    rows: list[tuple[str, int]] = []
    for pid, evs in groups.items():
        secs = 0
        for ev in evs:
            if ev.type in (FOCUS_SESSION, DEEP_WORK, LONG_RUN):
                if sysproc.is_machine_session(ev.payload):
                    continue
                try:
                    secs += int(oldtime.seconds(ev.payload) or 0)
                except (TypeError, ValueError):
                    pass
        if secs > 0:
            rows.append((names.get(pid, pid), secs))
    rows.sort(key=lambda r: (-r[1], r[0]))
    return rows


def project_time_svg(rows: list[tuple[str, int]]) -> str:
    """Inline horizontal-bar SVG for :func:`project_durations` output (injection-safe:
    every label is HTML-escaped; bar widths are clamped). Themed via the page CSS."""
    if not rows:
        return '<p class="empty">No tracked session time yet today.</p>'
    pad_l, bar_w, row_h = 150, 360, 30
    maxv = max(s for _, s in rows) or 1
    height = row_h * len(rows) + 8
    parts = [f'<svg viewBox="0 0 {pad_l + bar_w + 90} {height}" '
             f'width="100%" preserveAspectRatio="xMinYMin meet" '
             f'role="img" aria-label="Time per project">']
    for i, (name, secs) in enumerate(rows):
        y = i * row_h + 4
        w = max(2, round(bar_w * secs / maxv))
        label = html.escape(name if len(name) <= 22 else name[:21] + "…")
        parts.append(f'<text class="lbl" x="{pad_l - 8}" y="{y + 16}" '
                     f'text-anchor="end">{label}</text>')
        parts.append(f'<rect x="{pad_l}" y="{y + 4}" width="{w}" height="18" rx="4"/>')
        parts.append(f'<text x="{pad_l + w + 7}" y="{y + 17}">{_fmt_dur(secs)}</text>')
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------- #
# Control-panel views (forms) + the small bits they share
# --------------------------------------------------------------------------- #
def _hidden_token(token: str) -> str:
    return f'<input type="hidden" name="_token" value="{html.escape(token, quote=True)}">'


def _error_card(msg: str) -> str:
    return f'<section class="card"><p class="empty">{html.escape(msg)}</p></section>'


# Reasoning-effort levels exposed in Settings. "" = provider default (param omitted).
_REASONING_LEVELS = (("", "Default"), ("low", "Low"), ("medium", "Medium"),
                     ("high", "High"))


def _reasoning_select(current: Any) -> str:
    """A <select> for the LLM reasoning level. Honest about scope: it only affects
    models that support reasoning (e.g. gpt-oss / o-series) and is ignored otherwise,
    so no per-model capability detection is needed."""
    cur = str(current or "").strip().lower()
    opts = "".join(
        f'<option value="{val}"{" selected" if val == cur else ""}>{label}</option>'
        for val, label in _REASONING_LEVELS)
    return ('<span class="fld"><label for="reasoning_effort">Reasoning effort</label>'
            f'<select id="reasoning_effort" name="reasoning_effort">{opts}</select>'
            '<span class="hint">Only affects models that support thinking '
            '(gpt-oss, o-series, …); ignored otherwise.</span></span>')


def control_bar_html(token: str, *, has_capture: bool, paused: bool,
                     can_quit: bool = False, capture_elsewhere: bool = False,
                     synth_status: str = "", privacy_mode: bool | None = None) -> str:
    """The Overview action bar: Pause/Resume (only when capture is running here),
    Synthesize now (always), and Quit the app (only when ``tl up`` is the running
    process — the fool-proof stop when it was launched detached with no console).

    ``capture_elsewhere`` is True when a *different* ThroughLog process (the tray or a
    headless ``tl capture``) owns the live capture: this window can't Pause/Resume it,
    but capture IS running, so the footer must say that rather than the misleading
    "not running — start it with tl up" (which the user has, in effect, already done).

    ``synth_status`` is :func:`throughlog.synthrun.status_line`, rendered right next to
    the button that produces it. Synthesis is minutes of work in another process, so
    without this the button was a no-op as far as the page was concerned — press it,
    watch nothing change, conclude the pipeline is broken. Empty (a machine that has
    never synthesized) renders nothing rather than reassuring furniture.

    ``privacy_mode`` is the state of that switch; None leaves it out. It is one click, so
    the words beside the button have to say beforehand that switching it on deletes."""
    parts = ['<section class="card controls">']
    if has_capture:
        act = "/action/resume" if paused else "/action/pause"
        lbl = "Resume capture" if paused else "Pause capture"
        cls = "btn warn" if not paused else "btn primary"
        parts.append(f'<form method="post" action="{act}">{_hidden_token(token)}'
                     f'<button class="{cls}">{lbl}</button></form>')
    parts.append('<form method="post" action="/action/synthesize">'
                 f'{_hidden_token(token)}'
                 '<button class="btn">Synthesize now</button></form>')
    if synth_status:
        parts.append('<span class="empty" style="font-size:13px">'
                     f'{html.escape(synth_status)}</span>')
    if can_quit:
        parts.append(
            '<form method="post" action="/action/quit" style="margin-left:auto">'
            f'{_hidden_token(token)}'
            '<button class="btn warn" '
            'onclick="return confirm(\'Stop capturing and close the app?\')">'
            'Quit app</button></form>')
    if not has_capture:
        if capture_elsewhere:
            parts.append('<span class="empty" style="font-size:13px">capture is running '
                         'in the ThroughLog tray — pause or resume it from the tray '
                         'icon</span>')
        else:
            parts.append('<span class="empty" style="font-size:13px">capture not running '
                         '— start it with <code>tl up</code></span>')
    if privacy_mode is not None:
        label, words = (
            ("Turn off privacy mode",
             "Privacy mode is on: windows outside your projects are saved as app and time "
             "only, never with their title.")
            if privacy_mode else
            ("Turn on privacy mode",
             "Privacy mode is off. Turning it on deletes the window titles already saved "
             "outside your projects, and saves no new ones. This cannot be undone. App "
             "and time stay. Journals already written are not changed, so a title "
             "in them stays."))
        parts.append('<form method="post" action="/action/privacy" '
                     'style="flex-basis:100%;display:flex;gap:12px;align-items:center">'
                     f'{_hidden_token(token)}<input type="hidden" name="on" '
                     f'value="{0 if privacy_mode else 1}"><button class="btn">{label}</button>'
                     f'<span class="empty" style="font-size:13px">{words}</span></form>')
    parts.append('</section>')
    return "".join(parts)


def ask_box_html(token: str, *, question: str = "", answer_html: str = "") -> str:
    return (
        '<section class="card ask"><h2 class="sech" style="margin-top:0">Ask your '
        'journal</h2><form method="post" action="/ask">'
        f'{_hidden_token(token)}'
        '<input class="askin" type="text" name="q" autocomplete="off" '
        'placeholder="e.g. what did I ship on checkout this week?" '
        f'value="{html.escape(question, quote=True)}">'
        '<button class="btn primary">Ask</button></form>'
        f'{answer_html}</section>'
    )


def answer_html(ans: Any) -> str:
    """Render an :class:`throughlog.ask.Answer` (markdown body + sources + degrade note)."""
    body = md_to_html(getattr(ans, "text", "") or "")
    srcs = [s for s in (getattr(ans, "sources", None) or [])]
    src_html = (f'<p class="empty" style="font-size:12px">sources: '
                f'{html.escape(", ".join(dict.fromkeys(srcs)))}</p>') if srcs else ""
    note = ('<p class="note">model unavailable — showing the matching overview '
            'sections.</p>') if getattr(ans, "error", "") else ""
    if getattr(ans, "note", ""):
        note += f'<p class="note">{html.escape(ans.note)}</p>'
    return f'<div class="answer">{note}{body}{src_html}</div>'


# --------------------------------------------------------------------------- #
# Local model management (Settings): pure detection + a single-flight downloader
# --------------------------------------------------------------------------- #
_BUNDLED_ENDPOINT = "http://127.0.0.1:8080"   # where `tl local serve` binds by default
_pull_lock = threading.Lock()


def _pull_status_path(models_dir: Path) -> Path:
    return models_dir / ".pull_status.json"


def read_pull_status(models_dir: Path) -> dict[str, Any] | None:
    """The current/last background download's progress, or None. Written by the pull thread,
    read by the settings page so the browser can watch it. Never raises."""
    try:
        return json.loads(_pull_status_path(models_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_pull_status(models_dir: Path, data: dict[str, Any]) -> None:
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
        _pull_status_path(models_dir).write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def start_background_pull(ref: str, *, quant: str | None, models_dir: Path) -> bool:
    """Download a GGUF in a daemon thread, tracking progress in ``.pull_status.json`` so the
    synchronous dashboard stays responsive. Single-flight: returns False if one is already
    running. The thread never raises out (a failure is recorded as ``state=error``)."""
    from throughlog.llm import local as L
    if not _pull_lock.acquire(blocking=False):
        return False
    _write_pull_status(models_dir, {"ref": ref, "state": "downloading", "done": 0, "total": 0})

    def _run() -> None:
        try:
            def prog(done: int, total: int) -> None:
                _write_pull_status(models_dir, {"ref": ref, "state": "downloading",
                                                "done": done, "total": total})
            path = L.pull(ref, quant=quant, dest_dir=models_dir, progress=prog)
            _write_pull_status(models_dir, {"ref": ref, "state": "done",
                                            "file": str(path), "name": Path(path).name})
        except Exception as exc:                     # never crash the daemon thread
            _write_pull_status(models_dir, {"ref": ref, "state": "error", "error": str(exc)})
        finally:
            _pull_lock.release()

    threading.Thread(target=_run, daemon=True).start()
    return True


def local_model_choices(cfg: dict[str, Any], models_dir: Path, *,
                        opener: Any = None) -> list[dict[str, Any]]:
    """The local models the user can pick from — downloaded GGUFs (served via `tl local serve`)
    and any a running Ollama exposes. Pure over the filesystem + an injected opener, so it is
    unit-testable with no network. Each option's value encodes both the endpoint and the model
    id, so choosing it is unambiguous."""
    from throughlog.llm import local as L
    llm = cfg.get("llm") or {}
    is_local = str(llm.get("provider", "")).lower() == "local"
    cur_model = str(llm.get("local_model", ""))
    cur_endpoint = str(llm.get("local_endpoint", "")).rstrip("/")
    out: list[dict[str, Any]] = []
    for r in L.installed_models(models_dir):
        active = is_local and cur_model == L.DEFAULT_ALIAS and "8080" in cur_endpoint
        out.append({"value": f"bundled::{r['file']}", "kind": "bundled",
                    "endpoint": _BUNDLED_ENDPOINT, "model": L.DEFAULT_ALIAS, "file": r["file"],
                    "label": f"{r['name']} — {r['size_bytes'] / 1e9:.1f} GB (downloaded)",
                    "active": active})
    for r in L.ollama_models(opener=opener):
        active = is_local and cur_model == r["name"] and "11434" in cur_endpoint
        out.append({"value": f"ollama::{r['name']}", "kind": "ollama",
                    "endpoint": L.DEFAULT_OLLAMA, "model": r["name"],
                    "label": f"{r['name']} — Ollama", "active": active})
    return out


def local_settings_card(cfg: dict[str, Any], token: str, *,
                        models_dir: Path | None = None, opener: Any = None) -> str:
    """The "Local model" settings card: pick a detected model, download a new one (background,
    with progress), test the connection. Composes the pure detectors above + the shared form
    helpers; config writes go through the same guarded ``appconfig.update_llm`` chokepoint."""
    from throughlog.llm import local as L
    from throughlog.llm.client import _derive_mode
    md = models_dir or L.models_dir()
    llm = cfg.get("llm") or {}
    is_local = _derive_mode(llm.get("mode"), str(llm.get("provider", "") or "")) != "cloud"
    choices = local_model_choices(cfg, md, opener=opener)
    reg = L.load_registry()
    status = read_pull_status(md)
    srv = L.server_status()

    parts = ['<section class="card"><h2 class="sech" style="margin-top:0">Local model '
             '<span class="empty" style="font-weight:400">(no key — nothing leaves your '
             'machine)</span></h2>'
             '<p class="empty" style="font-size:13px">Run the model on this computer instead '
             'of the cloud. Easiest: install <b>Ollama</b> and its models appear below. Or '
             'download a small model here (served by <code>tl local serve</code>).</p>']

    cur = (f' → <code>{html.escape(str(llm.get("local_model", "")))}</code> at '
           f'<code>{html.escape(str(llm.get("local_endpoint", "")))}</code>' if is_local else "")
    parts.append(f'<p class="meta">Backend now: '
                 f'<code>{html.escape(str(llm.get("provider", "openrouter")))}</code>{cur}</p>')

    # Live server state. Without this the Serve button was fire-and-forget: a detached
    # process with no visible outcome, so the only way to know it had failed was that the
    # journal quietly came out deterministic.
    if srv["running"]:
        parts.append(
            f'<p class="ok">Model server running (pid {srv["pid"]}) at '
            f'<code>{html.escape(srv["endpoint"])}/v1</code> — context window '
            f'<b>{srv["n_ctx"]}</b> tokens.'
            '<form method="post" action="/settings/local/stop" style="display:inline">'
            + _hidden_token(token) +
            '<button class="btn" style="margin-left:8px">Stop server</button></form></p>')
    elif srv["foreign"]:
        parts.append(f'<p class="note">Something is already listening on port '
                     f'{srv["port"]} that we did not start — we will not touch it. '
                     f'If that is your own model server, point the endpoint at it above.</p>')

    if status and status.get("state") == "downloading":
        done, total = int(status.get("done", 0)), int(status.get("total", 0))
        pct = (done / total * 100) if total else 0
        parts.append(
            f'<p class="note">Downloading <code>{html.escape(str(status.get("ref", "")))}</code> — '
            f'{done / 1e9:.2f}/{(total / 1e9 if total else 0):.2f} GB ({pct:.0f}%)… '
            'this page refreshes automatically.'
            '<script>setTimeout(function(){location.href="/settings";},2500);</script></p>')
    elif status and status.get("state") == "error":
        parts.append(f'<p class="note">Last download failed: '
                     f'{html.escape(str(status.get("error", "")))}</p>')
    elif status and status.get("state") == "done":
        parts.append(f'<p class="ok">Downloaded <code>{html.escape(str(status.get("name", "")))}'
                     '</code> — select it below and click <b>Use</b>.</p>')

    if choices:
        opts = "".join(
            f'<option value="{html.escape(c["value"], quote=True)}"'
            f'{" selected" if c["active"] else ""}>'
            f'{html.escape(c["label"])}{"  ✓ active" if c["active"] else ""}</option>'
            for c in choices)
        parts.append(
            '<form method="post" action="/settings/local/use">' + _hidden_token(token) +
            '<span class="fld"><label for="choice">Detected models</label>'
            f'<select id="choice" name="choice">{opts}</select></span>'
            '<button class="btn primary">Use selected</button> '
            '<button class="btn" formaction="/settings/local/test">Test connection</button>'
            + ('' if srv["running"] else
               ' <button class="btn" formaction="/settings/local/serve">'
               'Start local server</button>') +
            '</form>')
    else:
        parts.append('<p class="empty" style="font-size:13px">No local models detected yet — '
                     'download one below, or install Ollama and pull a model.</p>')

    mopts = "".join(
        f'<option value="{html.escape(m["id"], quote=True)}">'
        f'{html.escape(m.get("name", m["id"]))} — ~{m.get("approx_gb", "?")} GB — '
        f'{html.escape(str(m.get("license", "")))}</option>'
        for m in reg.get("models", []))
    parts.append(
        '<hr><form method="post" action="/settings/local/pull">' + _hidden_token(token) +
        '<span class="fld"><label for="curated">Download a curated model</label>'
        f'<select id="curated" name="curated">{mopts}</select></span>'
        '<span class="fld"><label for="hf_ref">…or any Hugging Face GGUF (optional)</label>'
        '<input type="text" id="hf_ref" name="hf_ref" autocomplete="off" '
        'placeholder="hf.co/&lt;org&gt;/&lt;repo&gt;[:Q4_K_M]"></span>'
        '<button class="btn">Download</button>'
        '<span class="hint">Saves to ~/.throughlog/models and downloads in the background.</span>'
        '</form>'
        '<p class="empty" style="font-size:12px">Serving a downloaded model needs '
        '<code>pip install "throughlog[local]"</code>; Ollama models need no serve step.</p>'
        '</section>')
    return "".join(parts)


def _disk_notice(state: str) -> str:
    """Whether the drive holding the journal is encrypted, and what to do if it is not."""
    if not state:
        return ""
    if state == diskcrypt.UNKNOWN:
        return f'<p class="empty" style="font-size:13px">{diskcrypt.ADVICE[state]}</p>'
    css = "note" if state == diskcrypt.OFF else "ok"
    return (f'<p class="{css}" style="font-size:13px">Disk encryption is {state}. '
            f'{html.escape(diskcrypt.ADVICE[state])}</p>')


def _mode_notice(mode: str, llm: dict[str, Any]) -> str:
    """The one-line consequence of the selected egress mode, in plain language.

    Hybrid is the mode that can surprise someone — it is the only one where prompts leave the
    machine without the user picking "cloud" — so it names the host they will go to rather
    than saying something vague about "a fallback"."""
    if mode == "local":
        endpoint = str(llm.get("local_endpoint", "") or "")
        return ('<p class="ok" style="font-size:13px">No prompt leaves this machine. The cloud '
                f'fallback is disabled while this is selected. Model server: '
                f'<code>{html.escape(endpoint or "not set")}</code></p>')
    if mode == "hybrid":
        from throughlog.llm.client import _host_of
        host = _host_of(str(llm.get("base_url", "") or "")) or "the configured base URL"
        fb = str(llm.get("model_fallback", "") or "(no fallback model set)")
        return ('<p class="note" style="font-size:13px">Prompts <b>can leave this machine</b>: '
                f'when the local model fails or is not running, they are sent to '
                f'<code>{html.escape(host)}</code> as <code>{html.escape(fb)}</code>. '
                'Choose <b>Local only</b> if that is not what you want.</p>')
    return ""


def untracked_card_html(suggestions: list[Any], token: str) -> str:
    """Work already in the log that belongs to no project, with a one-click adopt.

    Rendered inside the Projects card. The two kinds stay apart for the same reason
    the CLI keeps them apart: a resolved folder is a real path the button can submit
    verbatim, while an unresolved editor-workspace name is real evidence with an
    unknown location — so it is reported, not offered.

    The button posts to the same ``/settings/project`` endpoint as the manual adder,
    so adopting from here still goes through the confirm-before-widening
    interstitial. Discovery must not become a shortcut around consent."""
    if not suggestions:
        return ""
    from throughlog.adopt import _span

    rows = []
    for s in suggestions:
        meta = (f"{_span(s.seconds)} over {len(s.days)} day(s), "
                f"{s.sessions} session(s)")
        if getattr(s, "resolved", True):
            root_q = html.escape(s.root, quote=True)
            action = (
                '<form method="post" action="/settings/project" style="margin:0">'
                + _hidden_token(token) +
                f'<input type="hidden" name="folder" value="{root_q}">'
                '<button class="btn">Track &amp; recover</button></form>')
        else:
            meta += " — location unknown"
            action = '<span class="meta">add it by folder below</span>'
        rows.append(f'<div class="proj"><div><b>{html.escape(s.root)}</b>'
                    f'<div class="meta">{html.escape(meta)}</div></div>{action}</div>')
    return (
        '<h3 class="sech" style="font-size:14px">Worked on, but not tracked</h3>'
        '<p class="empty" style="font-size:13px">Focus time already on disk that '
        'belongs to no project. Tracking one registers the folder, replays its git '
        'commits from the last 90 days, and re-attributes those days on the next '
        'synthesis. Working-tree file changes from before adoption were never '
        'observed and do not come back.</p>' + "".join(rows))


def settings_html(cfg: dict[str, Any], projects: list[dict[str, Any]], *,
                  token: str, key_source: str = "", disk_encryption: str = "",
                  automation: dict[str, Any] | None = None, saved: str = "",
                  added: str = "", error: str = "", note: str = "",
                  untracked: list[Any] | None = None, recovered: int = 0,
                  inventory: Any | None = None, new_defaults_html: str = "") -> str:
    """The settings screen: LLM, privacy toggles, automation (autostart + nightly
    synthesis), and a merge-only project adder. The API key is write-only — never
    rendered back, only a "set" hint.

    ``inventory`` is an optional :class:`throughlog.privacy.inventory.Inventory` — passed in
    rather than read here so this stays a pure builder, the same arrangement as
    ``untracked``."""
    llm = cfg.get("llm") or {}
    priv = cfg.get("privacy") or {}
    syn = cfg.get("synthesis") or {}
    ini = cfg.get("init") or {}
    ret = cfg.get("retention") or {}
    # For a missing key a form has to show what the code does without it
    # (appconfig.WITHOUT_KEY), or saving would change a setting the user never touched.

    def _t(v: Any) -> str:
        return html.escape("" if v is None else str(v), quote=True)

    def _checkbox(name: str, label: str, on: bool) -> str:
        ck = " checked" if on else ""
        return (f'<span class="fld row"><input type="checkbox" id="{name}" '
                f'name="{name}" value="1"{ck}><label for="{name}">{label}</label></span>')

    def _select(name: str, label: str, current: str,
                options: list[tuple[str, str]]) -> str:
        opts = "".join(
            f'<option value="{v}"{" selected" if v == current else ""}>{html.escape(lbl)}</option>'
            for v, lbl in options)
        return (f'<span class="fld"><label for="{name}">{label}</label>'
                f'<select id="{name}" name="{name}">{opts}</select></span>')

    banner = ""
    if error:
        banner = f'<p class="note">{html.escape(error)}</p>'
    elif note:
        banner = f'<p class="ok">{html.escape(note)}</p>'
    elif saved:
        banner = f'<p class="ok">Saved {html.escape(saved)} settings.</p>'
    elif added:
        # The recovery count is the whole point of adopting late, so it is stated
        # here rather than left for the user to discover in the journal.
        extra = (f" Replayed {recovered} past commit(s) from git — they appear in the "
                 f"journal after the next synthesis." if recovered else "")
        banner = (f'<p class="ok">Added project '
                  f'<code>{html.escape(added)}</code> — now being observed.'
                  f'{html.escape(extra)}</p>')

    key_hint = ("•••• key is set (leave blank to keep it)"
                if key_source else "paste your OpenRouter / OpenAI-compatible key")
    key_note = f"The key in use comes from {key_source}." if key_source else ""
    if key_source == keystore.CONFIG_FILE and sys.platform == "win32":
        key_note += (f" It is plain text there. Run `tl key move`, or save the key again, "
                     f"to keep it in {keystore.CREDENTIALS}.")

    parts = ["<h1>Settings</h1>", banner, new_defaults_html]

    # -- LLM (cloud / advanced) --
    from throughlog.llm.client import _derive_mode
    mode_cur = _derive_mode(llm.get("mode"), str(llm.get("provider", "") or ""))
    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">Language model'
        '</h2>'
        '<p class="empty" style="font-size:13px">Where your prompts are allowed to go. '
        '<b>Local</b> is enforced, not just preferred: with it selected, a prompt addressed '
        'anywhere but this machine is refused before it is sent — even if a key and a '
        'fallback model are configured below.</p>'
        + _mode_notice(mode_cur, llm) +
        '<form method="post" action="/settings/llm">' + _hidden_token(token) +
        _select("mode", "Where prompts may go", mode_cur,
                [("cloud", "Cloud — a hosted model (needs a key)"),
                 ("local", "Local only — this machine, nothing leaves it"),
                 ("hybrid", "Hybrid — local first, cloud when local fails")]) +
        f'<span class="fld"><label for="api_key">API key '
        f'<span class="empty" style="font-weight:400">(cloud / fallback only)</span></label>'
        f'<input type="password" id="api_key" name="api_key" autocomplete="off" '
        f'placeholder="{html.escape(key_hint, quote=True)}"></span>'
        + (f'<p class="empty" style="font-size:13px">{html.escape(key_note)}</p>'
           if key_note else "") +
        f'<span class="fld"><label for="model">Model</label>'
        f'<input type="text" id="model" name="model" value="{_t(llm.get("model"))}"></span>'
        f'<span class="fld"><label for="base_url">Base URL</label>'
        f'<input type="text" id="base_url" name="base_url" '
        f'value="{_t(llm.get("base_url"))}"></span>'
        f'<span class="fld"><label for="model_fallback">Cloud fallback model '
        f'<span class="empty" style="font-weight:400">(optional; enables hybrid when local is '
        f'primary)</span></label>'
        f'<input type="text" id="model_fallback" name="model_fallback" '
        f'value="{_t(llm.get("model_fallback"))}"></span>'
        f'<span class="fld"><label for="max_requests_per_min">Max requests / min '
        f'<span class="empty" style="font-weight:400">(0 = no limit; paces calls to '
        f'stay under a free-tier rate — never drops one; ignored for local)</span></label>'
        f'<input type="number" min="0" id="max_requests_per_min" '
        f'name="max_requests_per_min" '
        f'value="{_t(llm.get("max_requests_per_min", 0))}"></span>'
        + _reasoning_select(llm.get("reasoning_effort")) +
        '<button class="btn primary">Save model settings</button></form></section>'
    )

    # -- Local model (download / pick / test) --
    parts.append(local_settings_card(cfg, token))

    # -- Privacy --
    # The denylist is rendered as free text, one term per line, because that is the
    # shape of the config key and a term is not always a valid identifier. The `-term`
    # negation is spelled out here rather than buried in the docs: someone whose real
    # work happens in Coinbase needs to find that escape at the moment they notice the
    # journal has gone quiet, not a week later.
    deny_text = "\n".join(str(x) for x in (priv.get("app_denylist") or []))
    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">Privacy</h2>'
        '<p class="empty" style="font-size:13px">The sensitive-app denylist is <b>on</b> '
        'by default, and so is the change summary — it is derived <i>after</i> '
        'scrubbing, so it can only ever describe text that already survived the '
        'secret filters. The text of a change is never stored. '
        'Everything here is scrubbed and size-capped, and none of it leaves your '
        'machine.</p>' + _disk_notice(disk_encryption) +
        '<form method="post" action="/settings/privacy">' + _hidden_token(token) +
        _checkbox("deny_sensitive_apps",
                  "Record banking, messaging and password apps as an anonymous time "
                  "block (duration only — no window title, no app name)",
                  bool(priv.get("deny_sensitive_apps", True))) +
        '<span class="fld"><label for="app_denylist">Also hide these '
        '<span class="empty" style="font-weight:400">(one per line; a line starting '
        'with <code>-</code> un-hides one of the built-ins, e.g. '
        '<code>-coinbase</code> if that is your job)</span></label>'
        f'<textarea id="app_denylist" name="app_denylist" rows="3" '
        f'placeholder="pokerstars&#10;-paypal">{html.escape(deny_text)}</textarea>'
        '<span class="hint">A denylist can never be complete — an app nobody listed '
        'is recorded normally. <code>tl forget --app &lt;name&gt;</code> is how you '
        'remove what it missed, after the fact.</span></span>'
        + _checkbox("diff_digest",
                    "Record what changed in each commit: +/- line counts and the names "
                    "of the functions touched (never a line of code)",
                    bool(priv.get("diff_digest", False))) +
        _checkbox("commit_body", "Keep the body of commit messages",
                  bool(priv.get("commit_body", False))) +
        f'<span class="fld"><label for="diff_max_lines">Max diff lines</label>'
        f'<input type="number" id="diff_max_lines" name="diff_max_lines" '
        f'value="{_t(priv.get("diff_max_lines", 400))}"></span>'
        f'<span class="fld"><label for="diff_max_bytes">Max diff bytes</label>'
        f'<input type="number" id="diff_max_bytes" name="diff_max_bytes" '
        f'value="{_t(priv.get("diff_max_bytes", 65536))}"></span>'
        '<button class="btn primary">Save privacy settings</button></form></section>'
    )

    # -- Retention --
    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">Retention</h2>'
        '<p class="empty" style="font-size:13px">The raw capture store '
        '(<code>data/</code>) is the most sensitive thing here and the least valuable '
        'to keep — everything durable was already distilled into the journal. So it '
        'ages out and <b>the journal never does</b>. Until you agree below, nothing is '
        'deleted automatically: synthesis only tells you what is due, and '
        '<code>tl retention --purge --yes</code> removes it. A day is kept until every '
        'project with work in it has that day in its journal.</p>'
        '<form method="post" action="/settings/retention">' + _hidden_token(token) +
        _checkbox("enabled", "Age out the raw store",
                  bool(ret.get("enabled", True))) +
        f'<span class="fld"><label for="raw_days">Keep raw events for (days) '
        f'<span class="empty" style="font-weight:400">(0 = keep forever)</span></label>'
        f'<input type="number" min="0" id="raw_days" name="raw_days" '
        f'value="{_t(ret.get("raw_days", 90))}"></span>'
        f'<span class="fld"><label for="sidecar_days">Keep diff sidecars for (days)'
        f'</label>'
        f'<input type="number" min="0" id="sidecar_days" name="sidecar_days" '
        f'value="{_t(ret.get("sidecar_days", 90))}"></span>' +
        _checkbox("auto_delete", "Delete old days automatically once they are safely in "
                  "the journal. They cannot be brought back.",
                  bool(retention.policy_from(cfg).agreed)) +
        '<button class="btn primary">Save retention settings</button></form></section>'
    )

    # -- What's being captured (measured, not claimed) --
    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">What\'s being '
        'captured</h2>' + capture_inventory_html(inventory) + '</section>'
    )

    # -- Journal & summaries --
    budget_presets = [("auto", "Auto — match my model (recommended)"),
                      ("6000", "Balanced — ~6k tokens (free models)"),
                      ("16000", "Large — ~16k tokens (capable models)"),
                      ("200000", "Maximum — feed everything raw (big-context models)"),
                      ("0", "Legacy — condense very large days")]
    budget_cur = str(syn.get("max_input_tokens", 0)).strip().lower()
    if budget_cur not in {v for v, _ in budget_presets}:
        budget_cur = "auto"
    # Every preset above "auto" is larger than a typical local window, and picking one that
    # the server cannot accept doesn't produce a bigger prompt — it produces a 400 and a day
    # of raw archive. The budget is capped for you; this is where you find that out.
    budget_note = ""
    if mode_cur != "cloud":
        from throughlog.config import local_input_budget
        budget_note = (
            f' Your local model takes about <b>{local_input_budget(cfg)}</b> tokens of input '
            f'per call — a larger choice below is capped to that, because a prompt over the '
            f'window is rejected outright rather than trimmed.')
    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">Journal &amp; '
        'summaries</h2>'
        '<p class="empty" style="font-size:13px">The detailed entries keep the specifics '
        '(values tried, results, decisions); the living overview stays high-level. A period '
        'summary distils a week or month across all projects (needs an LLM key).'
        + budget_note + '</p>'
        '<form method="post" action="/settings/synthesis">' + _hidden_token(token) +
        _checkbox("write_entries", "Write the detailed entries",
                  bool(syn.get("write_entries", True))) +
        _select("entry_batch", "How often to call the LLM for entries",
                str(syn.get("entry_batch", "day")).lower(),
                [("adaptive", "Smart — batch quiet days, split busy ones (recommended)"),
                 ("week", "Once a week per project (fewest calls)"),
                 ("day", "Every day (most calls)")]) +
        _select("max_input_tokens", "Detail packed into each LLM call", budget_cur,
                budget_presets) +
        f'<span class="fld"><label for="max_batch_days">Never wait longer than (days) '
        f'<span class="empty" style="font-weight:400">(caps how long smart/weekly '
        f'batching may hold a day before it is summarized)</span></label>'
        f'<input type="number" min="1" id="max_batch_days" name="max_batch_days" '
        f'value="{_t(syn.get("max_batch_days", 7))}"></span>'
        + _select("entry_period", "Journal file grouping",
                  str(syn.get("entry_period", "month")).lower(),
                  [("month", "Monthly  (entries/YYYY-MM.md)"),
                   ("week", "Weekly  (entries/YYYY-Www.md)")]) +
        _select("summary_cadence", "Period summary",
                str(syn.get("summary_cadence", "off")).lower(),
                [("off", "Off"), ("weekly", "Weekly"), ("monthly", "Monthly")]) +
        _checkbox("skip_unchanged", "Skip re-synthesizing unchanged projects "
                  "(saves LLM calls on re-runs)", bool(syn.get("skip_unchanged", True))) +
        '<button class="btn primary">Save journal settings</button></form></section>'
    )

    # -- Automation (no-admin autostart + in-app nightly synthesis) --
    auto = automation or {}
    cap_on = bool(auto.get("capture"))
    syn_on = bool(auto.get("synthesis"))
    syn_time = str(auto.get("synthesis_time") or "22:30")
    tok = _hidden_token(token)

    def _pill(on: bool, label_on: str) -> str:
        return (f'<span class="ok" style="font-size:13px">{label_on}</span>'
                if on else '<span class="meta">Off</span>')

    if cap_on:
        cap_ctl = (f'<form method="post" action="/settings/autostart">{tok}'
                   '<input type="hidden" name="action" value="disable">'
                   '<button class="btn warn">Turn off</button></form>')
    else:
        cap_ctl = (f'<form method="post" action="/settings/autostart">{tok}'
                   '<input type="hidden" name="action" value="enable">'
                   + _checkbox("tray", "Show a tray icon (otherwise it runs hidden)",
                               False) +
                   '<button class="btn primary">Turn on</button></form>')

    syn_off = (f'<form method="post" action="/settings/schedule">{tok}'
               '<input type="hidden" name="action" value="disable">'
               '<button class="btn warn">Turn off</button></form>') if syn_on else ""
    syn_ctl = (
        f'<form method="post" action="/settings/schedule">{tok}'
        '<input type="hidden" name="action" value="enable">'
        '<span class="fld"><label for="time">Time (HH:MM)</label>'
        f'<input type="text" id="time" name="time" value="{_t(syn_time)}" '
        'placeholder="22:30" style="max-width:7em"></span>'
        f'<button class="btn primary">{"Update time" if syn_on else "Turn on"}'
        '</button></form>')

    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">Automation</h2>'
        '<p class="empty" style="font-size:13px">Set it and forget it — no admin '
        'rights needed, no terminal stays open. <b>Start at logon</b> drops a shortcut '
        'in your Startup folder that launches the app hidden in the background. '
        '<b>Nightly synthesis</b> runs inside that always-on app at the time you pick '
        '(so it needs the app to be running — which it is, once start-at-logon is on).'
        '</p>'
        f'<div class="proj"><div><b>Start capturing at logon</b>'
        f'<div class="meta">{_pill(cap_on, "On — runs hidden in the background")}</div>'
        f'</div>{cap_ctl}</div>'
        f'<div class="proj"><div><b>Synthesize the journal every night</b>'
        f'<div class="meta">{_pill(syn_on, "On — runs nightly at " + html.escape(syn_time))}'
        f'</div></div>{syn_off}</div>{syn_ctl}</section>'
    )

    # -- Projects --
    _dow = [("daily", "Every day"), ("mon", "Mon"), ("tue", "Tue"), ("wed", "Wed"),
            ("thu", "Thu"), ("fri", "Fri"), ("sat", "Sat"), ("sun", "Sun")]

    def _day_picker(pid: str, cur: str) -> str:
        cur = cur if cur in {v for v, _ in _dow} else "daily"
        opts = "".join(f'<option value="{v}"{" selected" if v == cur else ""}>{lbl}</option>'
                       for v, lbl in _dow)
        pid_q = html.escape(pid, quote=True)
        return (f'<form method="post" action="/settings/project-synthesis" '
                f'style="display:flex;gap:6px;align-items:center;margin:0">'
                + _hidden_token(token) +
                f'<input type="hidden" name="project_id" value="{pid_q}">'
                f'<label for="day_{pid_q}" class="meta">Synthesize on</label>'
                f'<select id="day_{pid_q}" name="day">{opts}</select>'
                f'<button class="btn">Save</button></form>')

    rows = []
    for p in projects:
        sigs = p.get("signals", {}) or {}
        path0 = (sigs.get("paths") or [""])[0]
        cur_day = str((p.get("synthesis") or {}).get("day", "daily")).strip().lower()
        rows.append(
            f'<div class="proj"><div><b>{html.escape(p.get("name", p.get("id", "")))}</b>'
            f'<div class="meta">{html.escape(path0)}</div></div>'
            f'{_day_picker(p.get("id", ""), cur_day)}</div>')
    proj_list = "".join(rows) or '<p class="empty">No projects yet.</p>'
    parts.append(
        '<section class="card"><h2 class="sech" style="margin-top:0">Projects</h2>'
        '<p class="empty" style="font-size:13px">A project\'s folder is what makes it '
        'observable. Adding one widens the privacy allowlist — you\'ll confirm first. '
        '"Synthesize on" spreads projects\' LLM calls across the week — the deterministic '
        'archive still updates every night.</p>' + proj_list +
        untracked_card_html(untracked or [], token) +
        '<form method="post" action="/settings/init" style="margin-top:14px">'
        + _hidden_token(token) +
        _checkbox("llm_enrich", "Use the LLM to fill in keywords &amp; description for new "
                  "projects — sends folder structure + README only, never file contents",
                  bool(ini.get("llm_enrich"))) +
        '<button class="btn">Save enrichment setting</button></form>'
        '<form method="post" action="/settings/project" style="margin-top:14px">'
        + _hidden_token(token) +
        '<span class="fld"><label for="folder">Add a project folder (a git repo)'
        '</label><input type="text" id="folder" name="folder" '
        'placeholder="C:\\Users\\you\\projects\\my-repo"></span>'
        '<button class="btn primary">Add project</button></form>'
        '<hr><p class="empty" style="font-size:13px">Or point at a folder that '
        '<i>contains</i> several repos and add them all at once (you\'ll confirm '
        'before anything is observed).</p>'
        '<form method="post" action="/settings/scan">'
        + _hidden_token(token) +
        '<span class="fld"><label for="root">Scan a folder for git repos</label>'
        '<input type="text" id="root" name="root" '
        'placeholder="C:\\Users\\you\\projects"></span>'
        '<button class="btn">Scan for projects</button></form></section>'
    )
    return "".join(parts)


def confirm_scan_html(root: str, entries: list[dict[str, Any]], token: str) -> str:
    """Confirmation interstitial before a folder scan adds several projects at once."""
    if not entries:
        return ('<h1>Scan</h1><section class="card"><p class="empty">No new git repos '
                f'found under <code>{html.escape(root)}</code> (already-tracked repos '
                'are skipped).</p><p><a class="btn" href="/settings">Back</a></p>'
                '</section>')
    items = "".join(
        f'<li><b>{html.escape(e.get("name", e.get("id", "")))}</b> — '
        f'<code>{html.escape((e.get("signals", {}) or {}).get("paths", [""])[0])}</code>'
        '</li>' for e in entries)
    return (
        '<h1>Confirm — add these projects?</h1>'
        f'<section class="card"><p>Scanning <code>{html.escape(root)}</code> found '
        f'{len(entries)} new repo(s). Adding them makes their folders observable by '
        'capture (subject to the privacy gate):</p>'
        f'<ul>{items}</ul>'
        '<form method="post" action="/settings/scan">'
        f'{_hidden_token(token)}'
        f'<input type="hidden" name="root" value="{html.escape(root, quote=True)}">'
        '<input type="hidden" name="confirm" value="1">'
        '<button class="btn primary">Yes, add them</button> '
        '<a class="btn" href="/settings">Cancel</a></form></section>'
    )


def confirm_widen_html(folder: str, delta: list[str], token: str) -> str:
    """Confirmation interstitial shown before a project add widens the allowlist."""
    items = "".join(f"<li><code>{html.escape(d)}</code></li>" for d in delta)
    return (
        '<h1>Confirm — this widens what is observed</h1>'
        '<section class="card"><p>Adding this project will make the following '
        'directory observable by capture (files there can be recorded, subject to '
        'the privacy gate):</p>'
        f'<ul>{items}</ul>'
        '<form method="post" action="/settings/project">'
        f'{_hidden_token(token)}'
        f'<input type="hidden" name="folder" value="{html.escape(folder, quote=True)}">'
        '<input type="hidden" name="confirm" value="1">'
        '<button class="btn primary">Yes, add it</button> '
        '<a class="btn" href="/settings">Cancel</a></form></section>'
    )


# --------------------------------------------------------------------------- #
# Controller + request guards (used by the thin HTTP driver)
# --------------------------------------------------------------------------- #
class Controller:
    """Optional live-capture handle the dashboard acts through. ``tl up`` passes one
    bound to the running supervisor; plain ``tl serve`` gets a capture-less default
    (Pause/Resume hidden, but Synthesize still works via a subprocess)."""

    def __init__(self, *, supervisor: Any = None,
                 on_synthesize: Any = None) -> None:
        self._sup = supervisor
        self._on_synthesize = on_synthesize
        self._httpd: Any = None

    def bind_server(self, httpd: Any) -> None:
        """``serve`` hands the live HTTPServer here so the dashboard can shut the app
        down from a request (the fool-proof Quit when there's no console/tray)."""
        self._httpd = httpd

    @property
    def has_capture(self) -> bool:
        return self._sup is not None

    @property
    def can_quit(self) -> bool:
        return self._httpd is not None

    def quit(self) -> None:
        """Stop capture and shut the server down. The actual shutdown runs on a side
        thread because ``HTTPServer.shutdown`` blocks until ``serve_forever`` returns —
        which can't happen from inside the request thread that's calling us."""
        sup, httpd = self._sup, self._httpd

        def _shutdown() -> None:
            try:
                if sup is not None:
                    sup.stop()
            except Exception:
                pass
            try:
                if httpd is not None:
                    httpd.shutdown()
            except Exception:
                pass

        import threading
        threading.Thread(target=_shutdown, name="tl-quit", daemon=True).start()

    def paused(self) -> bool:
        return bool(self._sup and self._sup.paused.is_set())

    def toggle_pause(self) -> None:
        if not self._sup:
            return
        self._sup.toggle_pause()
        try:
            self._sup.write_status()       # update the badge immediately
        except Exception:
            pass

    def synthesize(self) -> str:
        """Launch a run and return the one line the page should say about it.

        Detached (never blocks the HTTP request) and routed through
        :mod:`throughlog.synthrun`, so the button is bounded to the configured
        window, logged, and single-flight. The message is *returned* rather than
        printed because this is the one trigger with a human watching: pressing
        Synthesize and getting a page back that says nothing is what made the whole
        pipeline look broken."""
        if self._on_synthesize is not None:
            self._on_synthesize()
            return "synthesis started"
        from throughlog import config as cfgmod, synthrun

        data = cfgmod.data_dir()
        _started, msg = synthrun.spawn(BASE_DIR, data)
        synthrun.append_log(data, f"dashboard: {msg}")
        return msg


def csrf_ok(headers: Any, form: dict[str, list[str]], token: str) -> bool:
    """Reject forged cross-site POSTs to our localhost server. Two independent
    checks: (1) if an ``Origin`` is present it must match our own host:port; and
    (2) the form must carry our per-process secret token (a cross-site page can't
    read our same-origin HTML, so it can't learn it)."""
    origin = headers.get("Origin")
    if origin:
        host = headers.get("Host", "")
        if origin != f"http://{host}":
            return False
    submitted = (form.get("_token", [""]) or [""])[0]
    return bool(token) and secrets.compare_digest(submitted, token)


def damaged_settings() -> list[str]:
    """A message for each settings file that exists but cannot be read."""
    out: list[str] = []
    for load in (load_config, load_projects):
        try:
            load()
        except UnreadableFile as exc:
            out.append(str(exc))
        except OSError:
            pass                       # missing is a normal first run
    return out


def _safe_load_projects() -> list[dict[str, Any]]:
    try:
        return load_projects()
    except Exception:
        return []


def _llm_client(cfg: dict[str, Any]) -> Any:
    """Build an LLM client for the read-only `ask` path, or None when no key
    resolves. Egress is still re-scrubbed inside ``client.chat``."""
    try:
        from throughlog.llm.client import LLMConfig, LLMClient
        c = LLMConfig.from_config(cfg)
        if c.resolve_key() or c.is_local:     # a local endpoint needs no key
            return LLMClient(c, send_log=store.SendLog(data_dir(cfg) / store.DB_NAME))
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
# Automation — OS-level "set it and forget it" tasks (capture at logon, nightly
# synthesis). Thin wrappers over ``throughlog.deploy`` so the settings page can toggle
# them and tests can patch them without touching the real scheduler.
# --------------------------------------------------------------------------- #
_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")   # 24h HH:MM, leading 0 optional


def automation_state() -> dict[str, Any]:
    """Current automation settings for the settings page. Read-only and fully guarded
    — any error degrades to 'off' so the page always renders.

    ``capture`` is whether the no-admin at-logon launcher is installed (a Startup-folder
    shortcut on Windows; launchd/cron elsewhere). ``synthesis``/``synthesis_time`` is
    the in-app nightly time from config (``schedule.synthesize_at``) — also no-admin,
    honored by the always-on ``tl up`` process."""
    from throughlog import deploy, appconfig
    state: dict[str, Any] = {"capture": False, "synthesis": False,
                             "synthesis_time": "22:30"}
    try:
        state["capture"] = deploy.task_status(deploy.CAPTURE_TASK)[0]
    except Exception:
        pass
    try:
        t = appconfig.nightly_time()
        if t:
            state["synthesis"] = True
            state["synthesis_time"] = t
    except Exception:
        pass
    return state


def _set_autostart(enable: bool, *, tray: bool = False) -> tuple[bool, str]:
    """Enable/disable capture-at-logon (no admin — Startup folder on Windows).
    Returns ``(ok, message)``."""
    from throughlog import deploy
    return (deploy.enable_autostart(tray=tray) if enable
            else deploy.disable_autostart())


def _set_nightly(enable: bool, *, time_hhmm: str = "22:30") -> tuple[bool, str]:
    """Set/clear the in-app nightly-synthesis time in config (no admin; runs while the
    app is open). Returns ``(ok, message)``."""
    from throughlog import appconfig
    try:
        appconfig.update_schedule(time_hhmm if enable else None)
        return True, ""
    except Exception as exc:
        return False, str(exc)


# --------------------------------------------------------------------------- #
# HTTP driver (thin)
# --------------------------------------------------------------------------- #
def build_handler(journal_dir: Path, data_dir_path: Path, registry: dict[str, str],
                  *, projects: list[dict[str, Any]] | None = None,
                  controller: Controller | None = None,
                  csrf_token: str | None = None):
    from http.server import BaseHTTPRequestHandler

    ctrl = controller or Controller()
    token = csrf_token or secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        # -- low-level senders ---------------------------------------------- #
        def _send(self, body: str, *, code: int = 200,
                  ctype: str = "text/html; charset=utf-8") -> None:
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_font(self) -> None:
            # Self-host the bundled Space Grotesk (OFL) — no external CDN, so the
            # dashboard renders its wordmark/headings offline and never phones home.
            # Missing file (e.g. a non-editable install without assets/) => 404, and
            # the CSS font stack falls back to system fonts; the page still works.
            font_path = BASE_DIR / "assets" / "fonts" / "SpaceGrotesk-Variable.ttf"
            try:
                data = font_path.read_bytes()
            except OSError:
                self._send("not found", code=404, ctype="text/plain; charset=utf-8")
                return
            self.send_response(200)
            self.send_header("Content-Type", "font/ttf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)

        def _page(self, title: str, body: str, *, active: str = "",
                  code: int = 200) -> None:
            projects_nav = discover_projects(journal_dir, registry)
            status = read_status(data_dir_path)
            self._send(render_page(title, body, projects=projects_nav, active=active,
                                   status=status, privacy_mode=titles.mode_on(),
                                   titles_problem=titles.problem_line(data_dir_path)),
                       code=code)

        def _redirect(self, location: str) -> None:
            self.send_response(303)            # POST -> GET, so reloads don't re-POST
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # -- shared builders ------------------------------------------------ #
        def _cfg(self) -> dict[str, Any]:
            try:
                return load_config()
            except (ValueError, OSError):
                return {}

        def _chart_svg(self) -> str:
            try:
                date_key = datetime.now().strftime("%Y%m%d")
                events = timeline_events(data_dir_path, date_key)
                plist = projects if projects is not None else _safe_load_projects()
                return project_time_svg(project_durations(events, plist))
            except Exception:
                return ""

        def _privacy_mode(self) -> bool | None:
            """None where the switch would be about other data than the page shows, as in
            the demo."""
            try:
                own = cfgmod.data_dir().resolve() == Path(data_dir_path).resolve()
            except (ValueError, OSError):
                return None
            return titles.mode_on() if own else None

        def _synth_status(self) -> str:
            """What the last/current synthesis run did — read fresh per request, since
            the run happens in a *different* process and shares nothing but this file.
            Unreadable is silent: a status we cannot render must never fail a page."""
            try:
                from throughlog import synthrun
                return synthrun.status_line(synthrun.read_status(data_dir_path))
            except Exception:
                return ""

        def _new_defaults(self, build: Any) -> str:
            """The notice about new defaults. It never fails the page it is on."""
            try:
                return build(upgrade.current())
            except Exception:
                return ""

        def _render_overview(self, *, question: str = "", ans_html: str = "") -> None:
            projects_nav = discover_projects(journal_dir, registry)
            controls = control_bar_html(
                token, has_capture=ctrl.has_capture, paused=ctrl.paused(),
                can_quit=ctrl.can_quit,
                capture_elsewhere=(not ctrl.has_capture
                                   and capture_is_live(data_dir_path)),
                synth_status=self._synth_status(), privacy_mode=self._privacy_mode())
            ask = ask_box_html(token, question=question, answer_html=ans_html)
            body = overview_html(journal_dir, projects_nav,
                                 controls_html=self._new_defaults(upgrade.banner_html)
                                 + controls,
                                 chart_svg=self._chart_svg(), ask_html=ask,
                                 data_dir_path=data_dir_path)
            self._page("Overview", body, active="overview")

        def _render_settings(self, *, saved: str = "", added: str = "",
                             error: str = "", note: str = "", recovered: int = 0,
                             code: int = 200) -> None:
            from throughlog import appconfig
            damaged = damaged_settings()
            if damaged:            # a form showing defaults would invite saving them
                self._page("Settings", "".join(_error_card(m) for m in damaged),
                           active="settings", code=code)
                return
            cfg = appconfig.settings_to_show()
            plist = _safe_load_projects()
            self._page("Settings",
                       settings_html(cfg, plist, token=token,
                                     key_source=appconfig.key_source(cfg),
                                     disk_encryption=diskcrypt.protection(data_dir_path),
                                     automation=automation_state(),
                                     saved=saved, added=added, error=error, note=note,
                                     untracked=untracked_work(data_dir_path, cfg, plist),
                                     recovered=recovered,
                                     inventory=capture_inventory(data_dir_path),
                                     new_defaults_html=self._new_defaults(
                                         lambda n: upgrade.card_html(
                                             n, cfg, _hidden_token(token)))),
                       active="settings", code=code)

        # -- GET ------------------------------------------------------------ #
        def do_GET(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            path = u.path
            try:
                if path == "/":
                    self._render_overview()
                elif path == "/timeline":
                    qs = parse_qs(u.query)
                    days = all_days(data_dir_path, journal_dir)
                    date_key = resolve_day(days, qs.get("date", [""])[0]
                                           or datetime.now().strftime("%Y%m%d"))
                    plist = projects if projects is not None else _safe_load_projects()
                    if qs.get("raw", [""])[0] in ("1", "true", "yes"):
                        body = timeline_html(
                            day_events(data_dir_path, date_key, plist))
                    else:
                        body = day_shape_html(data_dir_path, date_key, days,
                                              projects=plist, expand=_expand(u),
                                              journal_dir_path=journal_dir)
                    self._page("Timeline", body, active="timeline")
                elif path == "/settings":
                    qs = parse_qs(u.query)
                    try:                       # query strings are user-editable
                        rec = max(0, int(qs.get("recovered", ["0"])[0]))
                    except ValueError:
                        rec = 0
                    self._render_settings(saved=qs.get("saved", [""])[0],
                                          added=qs.get("added", [""])[0],
                                          recovered=rec)
                elif path.startswith("/project/"):
                    pid = unquote(path[len("/project/"):])
                    name = registry.get(pid, pid)
                    self._page(name, project_html(journal_dir, pid), active=pid)
                elif path.startswith("/archive/"):
                    pid = unquote(path[len("/archive/"):])
                    self._page("Archive",
                               archive_html(journal_dir, pid, expand=_expand(u)),
                               active=pid)
                elif path.startswith("/entries/"):
                    parts = [unquote(p) for p in path[len("/entries/"):].split("/") if p]
                    pid = parts[0] if parts else ""
                    month = parts[1] if len(parts) > 1 else None
                    self._page(registry.get(pid, pid),
                               entries_html(journal_dir, pid, month,
                                            expand=_expand(u)),
                               active=pid)
                elif path == "/summaries":
                    self._page("Summaries",
                               summary_html(journal_dir, expand=_expand(u)),
                               active="summaries")
                elif path.startswith("/summary/"):
                    period = unquote(path[len("/summary/"):].strip("/").split("/")[0])
                    self._page("Summaries",
                               summary_html(journal_dir, period, expand=_expand(u)),
                               active="summaries")
                elif path == "/api/status":
                    self._send(json.dumps(read_status(data_dir_path) or {}),
                               ctype="application/json")
                elif path == "/healthz":
                    self._send("ok", ctype="text/plain; charset=utf-8")
                elif path == "/static/space-grotesk.ttf":
                    self._send_font()
                else:
                    self._page("Not found", _error_card("404 — no such page."),
                               code=404)
            except Exception as exc:  # never 500 with a stack trace to the browser
                self._page("Error", _error_card(str(exc)), code=500)

        # -- POST (all mutating routes; CSRF-guarded) ----------------------- #
        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
            form = parse_qs(raw)

            if not csrf_ok(self.headers, form, token):
                self._page("Forbidden",
                           _error_card("Bad or missing form token — reload the page "
                                       "and try again."), code=403)
                return

            def field(key: str, default: str = "") -> str:
                return (form.get(key, [default]) or [default])[0]

            try:
                from throughlog import appconfig
                if path == "/ask":
                    self._handle_ask(field("q").strip())
                elif path in ("/action/pause", "/action/resume"):
                    ctrl.toggle_pause()
                    self._redirect("/")
                elif path == "/action/privacy" and self._privacy_mode() is not None \
                        and field("on") in ("0", "1"):
                    titles.switch(field("on") == "1", data_dir_path, journal_dir)
                    self._redirect("/")
                elif path == "/action/synthesize":
                    ctrl.synthesize()
                    self._redirect("/")
                elif path == "/action/quit":
                    if ctrl.can_quit:
                        self._page("Stopped", _error_card(
                            "The app is shutting down — capture stopped. You can "
                            "close this tab."))
                        ctrl.quit()
                    else:
                        self._redirect("/")
                elif path == "/settings/llm":
                    patch: dict[str, Any] = {
                        "model": field("model").strip() or None,
                        "base_url": field("base_url").strip() or None,
                        "model_fallback": field("model_fallback").strip(),
                    }
                    mode = field("mode").strip().lower()
                    if mode in ("local", "hybrid", "cloud"):
                        patch["mode"] = mode
                        # `provider` still names the wire dialect; keep the two consistent so
                        # a config written here reads the same to an older/other caller.
                        if mode == "cloud":        # leave a non-openrouter cloud provider intact
                            cur = str((self._cfg().get("llm") or {}).get("provider", "")).lower()
                            patch["provider"] = "openrouter" if cur in ("", "local") else cur
                        else:
                            patch["provider"] = "local"
                    effort = field("reasoning_effort").strip().lower()
                    if effort in ("", "low", "medium", "high"):
                        patch["reasoning_effort"] = effort     # "" clears -> default
                    rpm = field("max_requests_per_min").strip()
                    if rpm.isdigit():                          # 0 = no limit
                        patch["max_requests_per_min"] = int(rpm)
                    key = field("api_key").strip()
                    appconfig.update_llm(patch)
                    old_copy = bool(key) and appconfig.has_key_in_file()
                    # Blank keeps the existing key.
                    problem = appconfig.save_key(key) if key else ""
                    if problem:
                        self._render_settings(note="Saved model settings. The key is plain "
                                                   f"text in config.json: {problem}.")
                    elif old_copy:
                        self._render_settings(note="Saved model settings. "
                                                   + appconfig.OLD_KEY_ERASED)
                    else:
                        self._redirect("/settings?saved=model")
                elif path == "/settings/defaults":
                    if field("action") == "apply":
                        chosen = upgrade.apply(form.get("use", []))
                        self._render_settings(note=upgrade.applied_message(chosen))
                    elif field("action") == "dismiss":
                        upgrade.dismiss()
                        self._render_settings(note=upgrade.DISMISSED)
                    else:
                        raise ValueError("Nothing was changed. Use one of the buttons.")
                elif path == "/settings/local/use":
                    self._handle_local_use(field("choice").strip())
                elif path == "/settings/local/pull":
                    ref = field("hf_ref").strip() or field("curated").strip()
                    self._handle_local_pull(ref, field("quant").strip() or None)
                elif path == "/settings/local/test":
                    self._handle_local_test()
                elif path == "/settings/local/serve":
                    self._handle_local_serve()
                elif path == "/settings/local/stop":
                    self._handle_local_stop()
                elif path == "/settings/privacy":
                    patch = {
                        "diff_digest": "diff_digest" in form,
                        "commit_body": "commit_body" in form,
                        "deny_sensitive_apps": "deny_sensitive_apps" in form,
                        # One term per line. Blank lines are dropped and the box is
                        # allowed to be empty — clearing it must mean "just the shipped
                        # defaults", which is a real thing to want, so an empty textarea
                        # cannot be treated as "leave unchanged" the way a blank API key
                        # is (update_config_section skips None, not []).
                        "app_denylist": [ln.strip() for ln in
                                         field("app_denylist").splitlines() if ln.strip()],
                    }
                    for k in ("diff_max_lines", "diff_max_bytes"):
                        v = field(k).strip()
                        if v.isdigit():
                            patch[k] = int(v)
                    appconfig.update_privacy(patch)
                    self._redirect("/settings?saved=privacy")
                elif path == "/settings/retention":
                    patch = {"enabled": "enabled" in form,
                             "auto_delete": "auto_delete" in form}
                    for k in ("raw_days", "sidecar_days"):
                        v = field(k).strip()
                        if v:
                            patch[k] = v      # validated in appconfig.update_retention
                    appconfig.update_retention(patch)
                    self._redirect("/settings?saved=retention")
                elif path == "/settings/synthesis":
                    period = field("entry_period").strip().lower()
                    cadence = field("summary_cadence").strip().lower()
                    batch = field("entry_batch").strip().lower()
                    budget = field("max_input_tokens").strip().lower()
                    days = field("max_batch_days").strip()
                    patch = {"write_entries": "write_entries" in form,
                             "skip_unchanged": "skip_unchanged" in form}
                    if period in ("month", "week"):
                        patch["entry_period"] = period
                    if cadence in ("off", "weekly", "monthly"):
                        patch["summary_cadence"] = cadence
                    if batch in ("day", "week", "adaptive"):
                        patch["entry_batch"] = batch
                    if budget == "auto":
                        patch["max_input_tokens"] = "auto"
                    elif budget.isdigit():
                        patch["max_input_tokens"] = int(budget)
                    if days.isdigit() and int(days) >= 1:
                        patch["max_batch_days"] = int(days)
                    appconfig.update_synthesis(patch)
                    self._redirect("/settings?saved=journal")
                elif path == "/settings/project-synthesis":
                    appconfig.update_project_synthesis(
                        field("project_id").strip(), field("day").strip().lower())
                    self._redirect("/settings?saved=schedule")
                elif path == "/settings/init":
                    appconfig.update_init({"llm_enrich": "llm_enrich" in form})
                    self._redirect("/settings?saved=enrichment")
                elif path == "/settings/autostart":
                    enable = field("action") == "enable"
                    ok, msg = _set_autostart(enable, tray=("tray" in form))
                    if ok:
                        self._redirect("/settings?saved=automation")
                    else:
                        self._render_settings(
                            error=msg or "Could not update autostart.", code=400)
                elif path == "/settings/schedule":
                    if field("action") == "disable":
                        ok, msg = _set_nightly(False)
                    else:
                        t = field("time").strip() or "22:30"
                        if not _HHMM.match(t):
                            self._render_settings(
                                error=f"Invalid time: {t!r} — use HH:MM (e.g. 22:30).",
                                code=400)
                            return
                        ok, msg = _set_nightly(True, time_hhmm=t)
                    if ok:
                        self._redirect("/settings?saved=automation")
                    else:
                        self._render_settings(
                            error=msg or "Could not update the schedule.", code=400)
                elif path == "/settings/project":
                    self._handle_add_project(field("folder").strip(),
                                             confirmed=field("confirm") == "1")
                elif path == "/settings/scan":
                    self._handle_scan(field("root").strip(),
                                      confirmed=field("confirm") == "1")
                else:
                    self._page("Not found", _error_card("404 — no such action."),
                               code=404)
            except ValueError as exc:             # validation -> show on settings
                self._render_settings(error=str(exc), code=400)
            except Exception as exc:
                self._page("Error", _error_card(str(exc)), code=500)

        # -- POST helpers (local model) ------------------------------------- #
        def _handle_local_use(self, choice: str) -> None:
            """Point config at a detected model. ``choice`` is ``kind::ref`` from the picker;
            we translate it to provider=local + endpoint + model via the guarded chokepoint."""
            from throughlog.llm import local as L
            kind, _, ref = choice.partition("::")
            if kind == "ollama" and ref:
                L.configure(endpoint=L.DEFAULT_OLLAMA, model=ref)
            elif kind == "bundled" and ref:
                L.configure(endpoint=_BUNDLED_ENDPOINT, model=L.DEFAULT_ALIAS)
            else:
                self._render_settings(error="Pick a model to use.", code=400)
                return
            self._redirect("/settings?saved=model")

        def _handle_local_pull(self, ref: str, quant: str | None) -> None:
            if not ref:
                self._render_settings(error="Choose a curated model or enter a "
                                            "Hugging Face reference.", code=400)
                return
            from throughlog.llm import local as L
            started = start_background_pull(ref, quant=quant, models_dir=L.models_dir())
            if not started:
                self._render_settings(error="A download is already running — let it finish.",
                                      code=409)
                return
            self._redirect("/settings")

        def _handle_local_test(self) -> None:
            from throughlog.llm.client import (LLMConfig, LLMClient, LLMError,
                                               _classify_error)
            cfg = self._cfg()
            c = LLMConfig.from_config(cfg)
            client = LLMClient(c, send_log=store.SendLog(data_dir(cfg) / store.DB_NAME))
            targets = client._targets()
            if not targets:
                self._render_settings(error="No model configured to test.", code=400)
                return
            try:
                out = client.probe(targets[0])
                self._render_settings(
                    note=f"Local model reachable ✓ — replied {out.strip()[:40]!r}")
            except LLMError as exc:
                verdict, _ = _classify_error(str(exc))
                self._render_settings(error=f"Test failed — {verdict}", code=200)

        def _handle_local_serve(self) -> None:
            """Launch the bundled server over the first downloaded model, so a non-technical
            user can close the loop without a terminal.

            ``L.serve`` refuses when the port is already taken — without that guard a second
            click silently started another process that loaded ~2.6 GB and then failed to
            bind, invisibly, because it is detached and its stderr goes nowhere."""
            from throughlog.llm import local as L
            srv = L.server_status()
            if srv["running"]:
                self._render_settings(
                    note=f"A local server is already running (pid {srv['pid']}) at "
                         f"{srv['endpoint']}/v1 with n_ctx={srv['n_ctx']}.")
                return
            inst = L.installed_models()
            if not inst:
                self._render_settings(error="No downloaded model to serve — download one first "
                                            "(Ollama models need no serve step).", code=400)
                return
            try:
                L.serve(inst[0]["file"], detach=True, n_ctx=L.DEFAULT_N_CTX)
                L.configure(endpoint=_BUNDLED_ENDPOINT, model=L.DEFAULT_ALIAS)
                self._render_settings(
                    note=f"Starting local server for {Path(inst[0]['file']).name} at "
                         f"{_BUNDLED_ENDPOINT}/v1 (n_ctx={L.DEFAULT_N_CTX}) — give it a moment "
                         f"to load, then Test connection.")
            except L.LocalError as exc:
                self._render_settings(error=str(exc), code=400)

        def _handle_local_stop(self) -> None:
            """Stop a server we started. Only ever signals a pid we recorded ourselves, so a
            model server the user runs in their own terminal is never killed from here."""
            from throughlog.llm import local as L
            if L.stop_server():
                self._render_settings(note="Local model server stopped.")
            else:
                self._render_settings(error="No local server of ours is running.", code=400)

        # -- POST helpers --------------------------------------------------- #
        def _handle_ask(self, question: str) -> None:
            ans_html = ""
            if question:
                from throughlog import ask as askmod
                corpus = askmod.load_corpus(journal_dir)
                client = _llm_client(self._cfg())
                ans = askmod.answer(question, corpus, client,
                                    projects=cfgmod.registered_projects())
                ans_html = answer_html(ans)
            self._render_overview(question=question, ans_html=ans_html)

        def _handle_add_project(self, folder: str, *, confirmed: bool) -> None:
            from throughlog import appconfig
            if not folder:
                self._render_settings(error="Enter a folder path to add.", code=400)
                return
            if not Path(folder).expanduser().is_dir():
                self._render_settings(error=f"Not a folder: {folder}", code=400)
                return
            if not confirmed:
                delta = appconfig.allowlist_delta(folder)
                if delta:                          # widens the allowlist -> confirm
                    self._page("Confirm", confirm_widen_html(folder, delta, token),
                               active="settings")
                    return
            # Opt-in, metadata-only LLM enrichment — only when the setting is on AND a key
            # resolves. The model never sets paths, so the allowlist stays deterministic.
            cfg = self._cfg()
            client = _llm_client(cfg) if appconfig.init_enrich_enabled(cfg) else None
            try:
                entry = appconfig.add_project(folder, client=client)
            except ValueError as exc:
                if not str(exc).startswith("Already tracked"):
                    raise                      # do_POST renders validation errors
                # Re-adding a tracked folder is how you ask for its history again, so
                # it reclaims rather than errors — the same thing `tl adopt` does.
                entry = _project_for_folder(folder, _safe_load_projects())
            # Reload the registry *before* backfilling: the allowlist is derived from
            # it, and the replayed commits are gated like any other event.
            recovered = backfill_project(entry, cfg, _safe_load_projects(),
                                         data_dir_path, journal_dir) if entry else 0
            self._redirect(f"/settings?added={quote(str(entry.get('id', folder)))}"
                           f"&recovered={recovered}")

        def _handle_scan(self, root: str, *, confirmed: bool) -> None:
            from throughlog import appconfig
            if not root:
                self._render_settings(error="Enter a folder to scan.", code=400)
                return
            if not Path(root).expanduser().is_dir():
                self._render_settings(error=f"Not a folder: {root}", code=400)
                return
            if not confirmed:                      # preview, then confirm-before-widening
                entries = appconfig.scan_projects(root)
                self._page("Scan", confirm_scan_html(root, entries, token),
                           active="settings")
                return
            added = appconfig.add_scanned_projects(root)
            self._redirect(f"/settings?saved=scan%20({len(added)}%20added)")

        def log_message(self, *args) -> None:   # silence default stderr logging
            pass

    return Handler


def make_server(host: str, port: int, *, journal_dir: Path, data_dir_path: Path,
                registry: dict[str, str],
                projects: list[dict[str, Any]] | None = None,
                controller: Controller | None = None,
                csrf_token: str | None = None):
    """Construct (but do not start) the HTTPServer. Pass port 0 for an ephemeral
    port (used by tests)."""
    import os
    import socket
    from http.server import HTTPServer

    class _OneServer(HTTPServer):
        """On Windows the address reuse HTTPServer asks for lets a second dashboard
        bind the same port, and requests then reach either one."""
        allow_reuse_address = os.name != "nt"

        def server_bind(self) -> None:
            if os.name == "nt":
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    return _OneServer((host, port),
                      build_handler(journal_dir, data_dir_path, registry,
                                    projects=projects, controller=controller,
                                    csrf_token=csrf_token))


def serve(*, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
          journal_dir: str | Path | None = None,
          data_dir_path: str | Path | None = None,
          registry: dict[str, str] | None = None,
          projects: list[dict[str, Any]] | None = None,
          controller: Controller | None = None,
          open_browser: bool = True) -> None:
    """Run the dashboard until Ctrl+C, resolving journal/data dirs from config.

    `registry` (project id -> display name) and `projects` (full registry entries,
    needed for the time-per-project chart) may be supplied to override what is
    derived from projects.json — used by `tl demo` to label the built-in day.
    `controller` wires the live-capture supervisor in (passed by `tl up`)."""
    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    ddir = Path(journal_dir) if journal_dir else \
        BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    datadir = Path(data_dir_path) if data_dir_path else data_dir(cfg)
    if projects is None:
        try:
            projects = load_projects()
        except FileNotFoundError:
            projects = []
    if registry is None:
        registry = {p["id"]: p.get("name", p["id"]) for p in projects}

    httpd = make_server(host, port, journal_dir=ddir, data_dir_path=datadir,
                        registry=registry, projects=projects, controller=controller)
    if controller is not None:
        controller.bind_server(httpd)   # enables the dashboard Quit button
    url = f"http://{host}:{httpd.server_address[1]}/"
    print(f"[tl] dashboard at {url}  (journal: {ddir})  —  Ctrl+C to stop")
    if open_browser:
        import threading
        import webbrowser
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[tl] dashboard stopped.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    serve()
