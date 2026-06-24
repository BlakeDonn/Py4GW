"""Run a single modular JSON recipe through the BT-native compiler."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import PyImGui

from Py4GWCoreLib import ActionQueueManager
from Py4GWCoreLib import Agent
from Py4GWCoreLib import AgentArray
from Py4GWCoreLib import Console
from Py4GWCoreLib import ConsoleLog
from Py4GWCoreLib import GLOBAL_CACHE
from Py4GWCoreLib import Inventory
from Py4GWCoreLib import Item
from Py4GWCoreLib import ItemArray
from Py4GWCoreLib import LootConfig
from Py4GWCoreLib import Map
from Py4GWCoreLib import Party
from Py4GWCoreLib import Player
from Py4GWCoreLib import Range
from Py4GWCoreLib import SPIRIT_BUFF_MAP
from Py4GWCoreLib import SpiritModelID
from Py4GWCoreLib import Utils
from Py4GWCoreLib.botting_tree_src.ui import BottingTreeUIMovePathMixin
from Py4GWCoreLib.modular import BTRecipeRunner
from Py4GWCoreLib.modular import RecipeSpec
from Py4GWCoreLib.modular.paths import modular_data_root
from Py4GWCoreLib.modular.paths import modular_logs_root
from Py4GWCoreLib.modular.widget_runtime import guarded_widget_main


MODULE_NAME = "Modular Tester"
MODULE_ICON = "Textures/Module_Icons/Route Planner.png"
MODULE_TAGS = ["Automation", "modular_bot"]

ACCENT = (0.30, 0.78, 0.86, 1.0)
GOOD = (0.42, 0.88, 0.55, 1.0)
WARN = (1.00, 0.78, 0.32, 1.0)
BAD = (1.00, 0.38, 0.38, 1.0)
MUTED = (0.62, 0.66, 0.70, 1.0)
TEXT = (0.92, 0.94, 0.96, 1.0)
WINDOW_BG = (0.055, 0.070, 0.085, 0.985)
PANEL_BG = (0.080, 0.100, 0.120, 0.965)
PANEL_ALT_BG = (0.105, 0.125, 0.145, 0.965)
BORDER = (0.18, 0.27, 0.31, 0.78)
HEADER_BG = (0.10, 0.34, 0.40, 0.82)
HEADER_HOVER = (0.12, 0.43, 0.50, 0.92)
HEADER_ACTIVE = (0.08, 0.28, 0.34, 0.94)


@dataclass(frozen=True)
class RecipeSummary:
    title: str
    kind: str
    steps: int
    anchors: int
    first_step: str


_recipe_files: list[str] = []
_recipe_tree: dict[str, object] = {"dirs": {}, "files": []}
_recipe_titles: dict[str, str] = {}
_recipe_summaries: dict[str, RecipeSummary] = {}
_selected_recipe = ""
_browser_path: list[str] = []
_filter_text = ""
_runner: BTRecipeRunner | None = None
_status = ""
_last_recipe = ""
_loop = False
_debug_logging = True
_preview_step_index = 0
_start_step_index = 0
_draw_move_path = True
_draw_move_path_labels = False
_draw_move_path_thickness = 4.0
_draw_move_waypoint_radius = 15.0
_draw_move_current_waypoint_radius = 20.0

# --- live state logger (added for run observability: map / XY / HP / dead) ---
_state_log_fh = None
_state_log_last = 0.0
_state_log_interval = 0.5
_state_log_prev_running = False
_state_log_prev_heroes = None
_state_log_prev_dead = False
_dialog_log_prev = None
_dialog_log_last = 0.0
_pos_log_prev = None
_pos_log_last = 0.0

# Cached account email (Player.GetAccountEmail() is empty on the login screen / early
# frames). Once non-empty it's stable for the session, so cache it the first time it reads
# — the per-account log demuxing (position dump / console tee / state log) depends on it.
_account_email_cache: str = ""

# --- inventory-pressure sampler (Track A; always-on like position_dump) ------
_INVENTORY_LOG_ENABLED = True
_inv_log_last = 0.0
_inv_prev_free = None   # None = unseeded (first ready frame emits trigger "start")
_inv_prev_map = None

# --- loot-miss ground snapshot (Track C; always-on, sibling of the inv sampler)
# On each map transition the leaving instance (and its un-looted floor) vanishes,
# so we hold a rolling in-instance ground snapshot and flush the LAST one as a
# `left_area` event when the map id changes. Pure attribution + report live in
# scripts/ecto_bot/loot_misses.py (python -m ecto_bot.loot_misses).
_LOOT_LOG_ENABLED = True
_loot_log_last = 0.0
_loot_prev_map = None
_loot_prev_snapshot = None   # last good in-instance ground snapshot (dict) or None
_loot_seen_ids: set = set()  # distinct item agent ids seen in the CURRENT area

# --- party-performance sampler (Party Analyzer; always-on sibling) -----------
# Per ~1s tick, snapshot every party member THIS client controls (self + its own
# heroes + henchmen): hp%/energy%/alive + which watched effects are present, plus
# the party-owned spirits alive in the instance. Uptime = present/watched samples,
# computed offline by scripts/ecto_bot/party_perf.py (python -m ecto_bot.party_perf).
# Each multiboxed client self-reports its own members; the shared account-stamped
# file aggregates the whole party. Watch-list defaults to Heroic Refrain and is
# extensible via party_perf_watch.json ({"skills": ["Name", id, ...]}) in the log dir.
_PARTY_PERF_LOG_ENABLED = True
_pp_log_last = 0.0
_pp_interval = 1.0           # seconds between samples (uptime fidelity vs file size)
_pp_watch_names = ("Heroic_Refrain",)  # default effect watch-list (resolved by name)
_pp_watch_ids = None         # resolved skill-id watch-list (lazy; None/[] = retry)

# --- rich run telemetry (ADDITIVE; coexists with the state logger above) -----
# Pure recorder lives in scripts/ecto_bot; this is the thin runtime adapter.
# Guarded so a missing package or any fault just no-ops telemetry without
# touching the existing logger or the bot run.
_telemetry = None          # RunTelemetry instance while a run is active
_telemetry_fh = None       # the <ts>_telemetry.jsonl file handle
_telemetry_frame = 0
_RunTelemetry = None
_collect_snapshot = None
try:
    _scripts_dir = os.path.normpath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "scripts")
    )
    if not os.path.isdir(_scripts_dir):
        # fall back to the known repo layout (fresh/ is a sibling of scripts/)
        _scripts_dir = r"C:\Users\17274\code\py4gw\scripts"
    if os.path.isdir(_scripts_dir) and _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    from ecto_bot.telemetry import RunTelemetry as _RunTelemetry
    from ecto_bot.telemetry_collect import collect_snapshot as _collect_snapshot
except Exception:
    _RunTelemetry = None
    _collect_snapshot = None

# Victim-centered enemy snapshot at confirmed deaths (Track A). Guarded
# separately so an older scripts checkout without it degrades to plain death
# evts instead of disabling telemetry entirely.
_collect_death_context = None
try:
    from ecto_bot.telemetry_collect import collect_death_context as _collect_death_context
except Exception:
    _collect_death_context = None

# --- live per-area split timer (ADDITIVE; pure logic in scripts/ecto_bot) -----
# SplitTimer accumulates time per dungeon level (map id -> friendly label) from a
# per-frame area feed. Guarded so a missing package just no-ops the panel. The
# scripts/ dir was already put on sys.path by the telemetry block above.
_split_timer = None        # SplitTimer instance while a run is active
_SplitTimer = None
_area_label = None
_fmt_clock = None
_fmt_dur_ms = None
try:
    from ecto_bot.splits import SplitTimer as _SplitTimer
    from ecto_bot.splits import area_label as _area_label
    from ecto_bot.splits import fmt_clock as _fmt_clock
    from ecto_bot.splits import fmt_dur_ms as _fmt_dur_ms
except Exception:
    _SplitTimer = None
    _area_label = None
    _fmt_clock = None
    _fmt_dur_ms = None

# --- run timestamp (shared between telemetry, state log, and poststop) --------
_run_ts: str = ""   # set in _start_recipe; used for matching filenames

# --- watchdog resume hook (companion to scripts/frostmaw_watchdog) ------------
# Must match frostmaw_watchdog.config.WATCHDOG_DIR (umbrella repo, gitignored).
WATCHDOG_DIR = r"C:\Users\17274\code\py4gw\notes\ecto-bot\watchdog"
RESUME_PATH = os.path.join(WATCHDOG_DIR, "resume.json")
STARTED_PATH = os.path.join(WATCHDOG_DIR, "started.json")

_resume_last_run_id: str = ""  # idempotence: a given run_id starts exactly once

# --- post-stop trace (ADDITIVE; ~15s observation window after bot stops) -------
# Pure recorder lives in scripts/ecto_bot/poststop.py; this is the thin adapter.
# Mirrors the telemetry block above. A missing package or any fault is a no-op.
_poststop = None         # PostStopTrace instance while the window is open
_poststop_fh = None      # the <ts>_poststop.jsonl file handle
_poststop_active = False # True while the 15s window is open
_PostStopTrace = None
try:
    from ecto_bot.poststop import PostStopTrace as _PostStopTrace
except Exception:
    _PostStopTrace = None


def _telemetry_open(recipe: str) -> None:
    """Open the telemetry JSONL and construct the pure recorder. Never raises."""
    global _telemetry, _telemetry_fh, _telemetry_frame
    _telemetry_close()
    _telemetry_frame = 0
    if _RunTelemetry is None or _collect_snapshot is None:
        return
    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        ts = _run_ts if _run_ts else time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(root, ts + "_telemetry.jsonl")
        _telemetry_fh = open(path, "a", encoding="utf-8")

        def _write_line(line: str) -> None:
            fh = _telemetry_fh
            if fh is None:
                return
            try:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            except Exception:
                pass

        try:
            _telemetry = _RunTelemetry(
                write_line=_write_line,
                clock=time.time,
                death_context=_collect_death_context,
            )
        except TypeError:
            # older ecto_bot.telemetry without the death_context kwarg
            _telemetry = _RunTelemetry(write_line=_write_line, clock=time.time)
    except Exception:
        _telemetry = None
        try:
            if _telemetry_fh is not None:
                _telemetry_fh.close()
        except Exception:
            pass
        _telemetry_fh = None


def _telemetry_sample() -> None:
    """Collect a live snapshot and feed the recorder. Never raises."""
    global _telemetry_frame
    if _telemetry is None or _collect_snapshot is None:
        return
    try:
        _telemetry_frame += 1
        snap = _collect_snapshot(_runner, _telemetry_frame)
        _telemetry.record(snap)
    except Exception:
        pass


def _telemetry_close(reason: str = "", fail_step=None) -> None:
    """Emit the closing summary + close the file. Never raises."""
    global _telemetry, _telemetry_fh
    if _telemetry is not None:
        try:
            _telemetry.close(reason or "closed", fail_step=fail_step)
        except Exception:
            pass
    _telemetry = None
    if _telemetry_fh is not None:
        try:
            _telemetry_fh.close()
        except Exception:
            pass
    _telemetry_fh = None


def _splits_open() -> None:
    """Fresh split timer for a new run. Never raises."""
    global _split_timer
    _split_timer = None
    if _SplitTimer is None:
        return
    try:
        _split_timer = _SplitTimer(clock=time.time)
    except Exception:
        _split_timer = None


def _splits_sample() -> None:
    """Feed the current dungeon level (area) to the timer. Never raises."""
    if _split_timer is None or _area_label is None:
        return
    try:
        mid = int(Map.GetMapID() or 0)
    except Exception:
        mid = 0
    name = ""
    try:
        name = str(Map.GetMapName() or "")
    except Exception:
        name = ""
    try:
        _split_timer.update(_area_label(mid, name))
    except Exception:
        pass


def _splits_close(reason: str = "", fail_step=None) -> None:
    """Finalize the running split and dump the final splits to the state log.

    Must be called BEFORE _state_log_close so the 'splits' event lands in the
    still-open per-run state file. Never raises.
    """
    if _split_timer is None:
        return
    try:
        _split_timer.finalize()
    except Exception:
        pass
    try:
        rows = [
            {"label": s.get("label"),
             "ms": int(round(float(s.get("duration", 0.0)) * 1000.0))}
            for s in _split_timer.completed()
        ]
        total_ms = int(round(float(_split_timer.total()) * 1000.0))
        extra: dict = {}
        if fail_step is not None:
            extra["fail_step"] = str(fail_step)
        _state_log_event("splits", reason=reason or "closed", total_ms=total_ms, splits=rows, **extra)
    except Exception:
        pass


# --- post-stop trace functions (thin adapter; all logic in poststop.py) -------

def _poststop_snap() -> dict:
    """Build a snap dict for PostStopTrace. All sub-gathers are guarded. Never raises."""
    snap: dict = {}
    try:
        if _collect_snapshot is not None:
            raw = _collect_snapshot(_runner, 0)
            # map / step / player / enemies from the shared collector
            snap["map"]       = raw.get("map", 0)
            snap["step"]      = raw.get("step", "")
            snap["player"]    = raw.get("player", {})
            snap["enemies_n"] = int((raw.get("enemies") or {}).get("n", 0))
            flags             = raw.get("flags") or {}
            snap["combat"]    = bool(flags.get("combat", False))
            snap["pause_move"]= bool(flags.get("pause_move", False))
        else:
            snap.setdefault("map", 0)
            snap.setdefault("step", "")
            snap.setdefault("player", {})
            snap.setdefault("enemies_n", 0)
            snap.setdefault("combat", False)
            snap.setdefault("pause_move", False)
    except Exception:
        snap.setdefault("map", 0)
        snap.setdefault("step", "")
        snap.setdefault("player", {})
        snap.setdefault("enemies_n", 0)
        snap.setdefault("combat", False)
        snap.setdefault("pause_move", False)

    # moving — Agent.IsMoving(player_agent_id), guard
    try:
        aid = int(Player.GetAgentID() or 0)
        snap["moving"] = bool(Agent.IsMoving(aid)) if aid > 0 else False
    except Exception:
        snap["moving"] = False

    # target — Player.GetTargetID(); 0/None means no target
    try:
        tid = int(Player.GetTargetID() or 0)
        snap["target"] = tid if tid > 0 else None
    except Exception:
        snap["target"] = None

    # target_name — resolve target id to a human-readable name
    try:
        tid = snap.get("target")
        if tid and tid > 0:
            snap["target_name"] = Agent.GetNameByID(int(tid)) or None
        else:
            snap["target_name"] = None
    except Exception:
        snap["target_name"] = None

    # FIX 1a: action_queue_depth — total pending actions across all ActionQueueManager queues
    try:
        snap["action_queue_depth"] = sum(
            len(q.GetAllActionNames()) for q in ActionQueueManager().queues.values()
        )
    except Exception:
        snap["action_queue_depth"] = 0

    # heroai_widget_enabled — query the BottingTree mixin on the runner's tree
    try:
        tree = getattr(_runner, "_botting_tree", None) if _runner is not None else None
        if tree is not None and hasattr(tree, "_is_heroai_widget_enabled"):
            snap["heroai_widget_enabled"] = bool(tree._is_heroai_widget_enabled())
        else:
            snap["heroai_widget_enabled"] = False
    except Exception:
        snap["heroai_widget_enabled"] = False

    # services_ticking — True if any BT *recovery-service* log was written in the
    # last 2s (proxy for "a service is still acting after Stop"). Only the named
    # service logs count — NOT console_log/position_dump/_poststop, which are
    # always-on every frame and would make this trivially True.
    try:
        root = modular_logs_root()
        now = time.time()
        ticking = False
        for fname in ("death_resync.jsonl", "stuck_retreat.jsonl",
                      "res_wait.jsonl", "dead_target_clear.jsonl",
                      "chest_service.jsonl"):
            try:
                mtime = os.path.getmtime(os.path.join(root, fname))
                if now - mtime < 2.0:
                    ticking = True
                    break
            except Exception:
                pass
        snap["services_ticking"] = ticking
    except Exception:
        snap["services_ticking"] = False

    return snap


def _poststop_open(reason: str) -> None:
    """Open <ts>_poststop.jsonl and start the PostStopTrace window. Never raises."""
    global _poststop, _poststop_fh, _poststop_active
    _poststop_close("reopen")
    if _PostStopTrace is None:
        return
    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        ts = _run_ts if _run_ts else time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(root, ts + "_poststop.jsonl")
        _poststop_fh = open(path, "a", encoding="utf-8")

        def _write_line(line: str) -> None:
            fh = _poststop_fh
            if fh is None:
                return
            try:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            except Exception:
                pass

        _poststop = _PostStopTrace(write_line=_write_line, clock=time.time)
        _poststop.start(reason, _poststop_snap())
        _poststop_active = True
    except Exception:
        _poststop = None
        _poststop_active = False
        try:
            if _poststop_fh is not None:
                _poststop_fh.close()
        except Exception:
            pass
        _poststop_fh = None


def _poststop_sample() -> None:
    """Feed one frame to the post-stop trace; self-terminates when the window closes. Never raises."""
    global _poststop_active, _poststop, _poststop_fh
    if _poststop is None or not _poststop_active:
        return
    try:
        still_open = _poststop.sample(_poststop_snap())
        if not still_open:
            _poststop_active = False
            try:
                if _poststop_fh is not None:
                    _poststop_fh.close()
            except Exception:
                pass
            _poststop_fh = None
    except Exception:
        _poststop_active = False


def _poststop_close(reason: str = "") -> None:
    """Finalize and close the post-stop trace file. Idempotent. Never raises."""
    global _poststop, _poststop_fh, _poststop_active
    if _poststop is not None:
        try:
            _poststop.close(reason or "closed")
        except Exception:
            pass
    _poststop = None
    _poststop_active = False
    if _poststop_fh is not None:
        try:
            _poststop_fh.close()
        except Exception:
            pass
    _poststop_fh = None


# --- in-game Console mirror (tee every Console.Log to a JSONL file) -----------
# The in-game Console/chatbox messages ("[Move] Movement failed: ...",
# "BottingTree Planner tree failed." etc.) all funnel through the native
# Py4GW.Console.Log(sender, message, message_type). The Python wrapper
# ConsoleLog (used by movement's _log/_fail_log) and the direct
# Py4GW.Console.Log(...) calls (the planner-tree result in
# botting_tree_src/ticks.py) BOTH resolve `.Log` on the live Console object at
# call time, so replacing that one attribute tees every message offline while
# still forwarding to the real Console. No caller caches `.Log` as a bare local,
# so the monkeypatch is universal.
_console_tee_installed = False
_CONSOLE_TEE_SENTINEL = "_py4gw_console_tee_original"

# Readable names for the native Console.MessageType members (matches the
# int->name mapping in py4gwcorelib_src/Console.py). Used when a logged type has
# no usable .name attribute.
_CONSOLE_TYPE_NAMES = {
    0: "Info",
    1: "Warning",
    2: "Error",
    3: "Debug",
    4: "Success",
    5: "Performance",
    6: "Notice",
}


def _account_email() -> str:
    """Cached account email, '' until login resolves it. Never raises.

    Player.GetAccountEmail() is empty on the login screen / early frames; once it reads
    non-empty it is cached for the session (the email is stable per client). Used to
    demux the shared logs by account so a second client can't poison this client's
    crash-recovery watchdog.

    NEVER cache the '<hwnd>@Py4GW' fallback identity: Player.GetAccountEmail() returns it
    on a single transient char-ctx fault, and pinning it for the session would silently
    route the position dump / state-log stamp / console acct to a name the watchdog
    never matches — re-opening the blind-settle resume crash this exists to close.
    """
    global _account_email_cache
    if _account_email_cache:
        return _account_email_cache
    try:
        email = str(Player.GetAccountEmail() or "").strip()
    except Exception:
        return ""
    if email and not email.endswith("@Py4GW"):
        _account_email_cache = email
        return _account_email_cache
    return ""


def _account_slug(email: str) -> str:
    """email -> filesystem slug: lowercased, every char not in [a-z0-9] -> '_'.

    KEEP IN SYNC with scripts/frostmaw_watchdog/logsource.py `account_slug` (the watchdog
    derives the same per-account position_dump filename). The two live in different repos,
    so the 3-line logic is duplicated deliberately.
    """
    return "".join(c if c.isalnum() else "_" for c in (email or "").lower())


def _console_log_path() -> str:
    return os.path.join(modular_logs_root(), "console_log.jsonl")


def _console_type_name(message_type: object) -> object:
    """Best-effort readable name for a Console.MessageType value; never raises."""
    try:
        name = getattr(message_type, "name", None)
        if isinstance(name, str) and name:
            return name
    except Exception:
        pass
    try:
        as_int = int(message_type)  # type: ignore[arg-type]
        return _CONSOLE_TYPE_NAMES.get(as_int, as_int)
    except Exception:
        pass
    try:
        return str(message_type)
    except Exception:
        return None


def _console_tee_write(sender: object, message: object, message_type: object) -> None:
    """Append one JSON line for a Console message. Never raises."""
    try:
        record = {
            "t": time.strftime("%H:%M:%S"),
            "sender": str(sender),
            "message": str(message),
            "type": _console_type_name(message_type),
            # acct demuxes the SHARED console_log.jsonl: every client tees here, so the
            # watchdog filters "Planner tree failed." to its configured account. "" when
            # not yet logged in (kept, not dropped — pre-login lines stay backward-compat).
            "acct": _account_email(),
        }
        path = _console_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except Exception:
                pass
    except Exception:
        pass


def _install_console_tee() -> None:
    """Wrap Console.Log once so every message is mirrored to console_log.jsonl.

    Guarded by a module-level sentinel AND an attribute marker on Console so a
    widget hot-reload (which re-runs this module but keeps the same native
    Console object) can never stack the patch. Wholly wrapped in try/except so a
    failure here can never break the game or the in-game Console.
    """
    global _console_tee_installed
    if _console_tee_installed:
        return
    try:
        original = getattr(Console, "Log", None)
        if not callable(original):
            return
        # Already patched in a prior load of this module? Don't double-wrap.
        if getattr(Console, _CONSOLE_TEE_SENTINEL, None) is not None:
            _console_tee_installed = True
            return

        def _tee_log(sender, message, message_type=None, *args, **kwargs):
            _console_tee_write(sender, message, message_type)
            return original(sender, message, message_type, *args, **kwargs)

        try:
            setattr(Console, _CONSOLE_TEE_SENTINEL, original)
            setattr(Console, "Log", _tee_log)
        except Exception:
            # Native object may reject attribute assignment; leave Console as-is.
            return
        _console_tee_installed = True
    except Exception:
        # Any unexpected failure: leave the real Console untouched.
        pass


def _state_log_write(obj: dict) -> None:
    if _state_log_fh is None:
        return
    try:
        _state_log_fh.write(json.dumps(obj) + "\n")
        _state_log_fh.flush()
        os.fsync(_state_log_fh.fileno())
    except Exception:
        pass


def _state_log_event(ev: str, **extra) -> None:
    obj = {"t": time.strftime("%H:%M:%S"), "ev": ev}
    try:
        obj["map"] = int(Map.GetMapID() or 0)
    except Exception:
        pass
    if _runner is not None:
        try:
            obj["step"] = _runner.get_current_step_name()
        except Exception:
            pass
        try:
            obj["step_idx"] = int(_runner.get_step_progress()[0])
        except Exception:
            pass
        try:
            obj["paused"] = bool(_runner.is_paused())
        except Exception:
            pass
    try:
        aid = int(Player.GetAgentID() or 0)
        if aid > 0:
            try:
                x, y = Player.GetXY()
                obj["x"] = round(float(x), 1)
                obj["y"] = round(float(y), 1)
            except Exception:
                pass
            try:
                obj["hp"] = round(float(Agent.GetHealth(aid)), 3)
            except Exception:
                pass
            try:
                obj["dead"] = bool(Agent.IsDead(aid))
            except Exception:
                pass
    except Exception:
        pass
    for key, value in extra.items():
        obj[key] = value
    _state_log_write(obj)


def _state_log_open(recipe: str) -> None:
    global _state_log_fh
    _state_log_close()
    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        safe = "".join(c if c.isalnum() else "_" for c in (recipe or "recipe"))[:60]
        ts = _run_ts if _run_ts else time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(root, ts + "_ModularTester_" + safe + ".jsonl")
        _state_log_fh = open(path, "a", encoding="utf-8")
    except Exception:
        _state_log_fh = None
        return
    # account binds this log to the client that wrote it: the watchdog's newest_state_log
    # skips a foreign client's run rather than driving recovery off it. "" if login hasn't
    # resolved yet (file stays eligible — backward compat).
    _state_log_event("start", recipe=recipe, account=_account_email())


def _state_log_party() -> None:
    global _state_log_prev_heroes
    try:
        heroes = []
        for h in (Party.GetHeroes() or []):
            try:
                hid = int(h.hero_id.GetID())
            except Exception:
                continue
            name = ""
            try:
                name = str(Party.Heroes.GetHeroNameById(hid) or "")
            except Exception:
                pass
            heroes.append([hid, name])
        key = json.dumps(heroes)
        if key != _state_log_prev_heroes:
            _state_log_prev_heroes = key
            _state_log_event("party", heroes=heroes, count=len(heroes))
    except Exception:
        pass


def _dialog_log_sample() -> None:
    global _dialog_log_prev, _dialog_log_last
    now = time.time()
    if (now - _dialog_log_last) < 0.3:
        return
    _dialog_log_last = now
    try:
        from Py4GWCoreLib import Dialog
        # MAP-READY GATE: don't poke the dialog/native layer during a zone-in
        # (same null-deref-on-load class the position+quest samplers guard against).
        if not Map.IsMapReady() or Map.IsMapLoading():
            return
        buttons = Dialog.get_active_dialog_buttons() or []
    except Exception:
        return
    if not buttons:
        return
    entries = []
    for b in buttons:
        try:
            did = int(getattr(b, "dialog_id", 0) or 0)
            msg = str(getattr(b, "message_decoded", "") or getattr(b, "message", "") or "")
            entries.append([hex(did), msg])
        except Exception:
            pass
    if not entries:
        return
    body = ""
    try:
        active = Dialog.get_active_dialog()
        if active is not None:
            body = str(getattr(active, "message", "") or "")[:160]
    except Exception:
        pass
    key = json.dumps([entries, body])
    if key == _dialog_log_prev:
        return
    _dialog_log_prev = key
    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "dialog_dump.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.strftime("%H:%M:%S"), "body": body, "buttons": entries}) + "\n")
            fh.flush()
    except Exception:
        pass


# Diagnostic capture of quest 810's raw log fields to quest_dump.jsonl. Its job —
# finding the turn-in-able vs freshly-accepted discriminator (map_to) for the quest
# gate — is DONE and that value now lives in the gate, so this ships OFF. Flip to True
# to re-capture (another quest, or to debug the gate); off keeps one fewer always-on
# native reader on the frame path (the 2026-06-10 14:19 crash class).
_QUEST_DUMP_ENABLED = False
_quest_log_prev: str | None = None
_quest_log_last: float = 0.0
_QUEST_DUMP_IDS = (810,)  # Cold Vengeance


def _quest_log_sample() -> None:
    """Dump watched quests' raw log fields to quest_dump.jsonl on change.

    Captures the state-discriminator candidates (raw log_state bits, marker,
    map_to, objectives text) so turn-in-able vs freshly-accepted can be told
    apart empirically. Absent-from-log is logged too (post-turn-in gap).
    """
    if not _QUEST_DUMP_ENABLED:
        return
    global _quest_log_prev, _quest_log_last
    now = time.time()
    if (now - _quest_log_last) < 1.0:
        return
    _quest_log_last = now
    # MAP-READY GATE: the WorldContext quest array and q.marker read raw game memory
    # that is NULL/garbage during a zone-in. A native null-deref there is a c0000005
    # access violation that BYPASSES the try/except below and HARD-CRASHES Gw.exe
    # (suspected cause of the 2026-06-10 14:19 post-relaunch crash, 10s into a rejoin
    # load). Only sample once the map is fully loaded and the player agent is valid.
    try:
        from Py4GWCoreLib import Map, Player, Agent
        if not Map.IsMapReady() or not Agent.IsValid(Player.GetAgentID()):
            return
    except Exception:
        return
    try:
        from Py4GWCoreLib.native_src.context.WorldContext import WorldContext
        world = WorldContext.get_context()
        if world is None:
            return
        quest_log = world.quest_log or []
    except Exception:
        return
    active_id = None
    try:
        active_id = int(getattr(world, "active_quest_id", 0) or 0)
    except Exception:
        pass
    entries = []
    for q in quest_log:
        try:
            qid = int(getattr(q, "quest_id", -1))
            if qid not in _QUEST_DUMP_IDS:
                continue
            marker = None
            try:
                m = q.marker
                if m is not None:
                    marker = [round(float(m.x), 1), round(float(m.y), 1)]
            except Exception:
                pass
            entry = {
                "quest_id": qid,
                "name": None,
                "log_state": hex(int(getattr(q, "log_state", 0))),
                "is_completed": bool(getattr(q, "is_completed", False)),
                "map_from": int(getattr(q, "map_from", 0)),
                "map_to": int(getattr(q, "map_to", 0)),
                "marker": marker,
                "objectives": None,
            }
            try:
                entry["name"] = str(q.name_str or "")[:60]
            except Exception:
                pass
            try:
                entry["objectives"] = str(q.objectives_str or "")[:400]
            except Exception:
                pass
            entries.append(entry)
        except Exception:
            pass
    record = {"active_quest_id": active_id, "quests": entries}
    key = json.dumps(record, sort_keys=True)
    if key == _quest_log_prev:
        return
    _quest_log_prev = key
    try:
        record["t"] = time.strftime("%H:%M:%S")
        try:
            from Py4GWCoreLib import Map
            record["map"] = int(Map.GetMapID())
        except Exception:
            pass
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "quest_dump.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
            fh.flush()
    except Exception:
        pass


def _position_log_sample() -> None:
    global _pos_log_prev, _pos_log_last
    now = time.time()
    if (now - _pos_log_last) < 0.25:
        return
    _pos_log_last = now
    try:
        # MAP-READY GATE: Player.GetXY() reads a position vector off the agent
        # array, which is null/half-loaded during a zone-in -> native null-deref
        # that hard-crashes Gw.exe (the post-rejoin recovery crash class, 2026-06-10).
        # IsMapReady is False (and IsMapLoading True) throughout the instance load.
        if not Map.IsMapReady() or Map.IsMapLoading():
            return
        mid = int(Map.GetMapID() or 0)
        aid = int(Player.GetAgentID() or 0)
        if aid <= 0:
            return
        x, y = Player.GetXY()
        x = round(float(x), 1)
        y = round(float(y), 1)
    except Exception:
        return
    # PER-ACCOUNT FILE: the watchdog's post-relaunch settle gate is FRESHNESS-based, so a
    # shared position_dump.jsonl kept fresh by a SECOND client masks that the relaunched
    # Frostmaw client is still loading -> resume staged mid-zone-in -> proven hard-crash
    # (2026-06-09). Stamping a shared file is NOT enough; the file itself must be per-account.
    # Until the email resolves (login screen / early frames) SKIP writing — the file is
    # diagnostic, so losing pre-login lines is fine.
    email = _account_email()
    if not email:
        return
    key = "{0}|{1}|{2}".format(mid, int(x / 15), int(y / 15))
    if key == _pos_log_prev:
        return
    _pos_log_prev = key
    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        name = "position_dump_{0}.jsonl".format(_account_slug(email))
        with open(os.path.join(root, name), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.strftime("%H:%M:%S"), "map": mid,
                                 "x": x, "y": y, "acct": email}) + "\n")
            fh.flush()
    except Exception:
        pass


def _state_log_sample() -> None:
    global _state_log_last, _state_log_prev_dead
    # Death transition: emit immediately (not rate-limited) when player dies.
    # The standard _state_log_event fields capture map/step/x/y/hp automatically.
    try:
        aid = int(Player.GetAgentID() or 0)
        is_dead = bool(Agent.IsDead(aid)) if aid > 0 else False
    except Exception:
        is_dead = False
    if is_dead and not _state_log_prev_dead:
        _state_log_event("death")
    _state_log_prev_dead = is_dead
    now = time.time()
    if (now - _state_log_last) < _state_log_interval:
        return
    _state_log_last = now
    _state_log_event("tick")
    _state_log_party()


def _state_log_close(reason: str = "", fail_step=None) -> None:
    global _state_log_fh
    if _state_log_fh is None:
        return
    if reason:
        try:
            extra = {}
            if fail_step is not None:
                extra["fail_step"] = str(fail_step)
            _state_log_event("stop", reason=reason, **extra)
        except Exception:
            pass
    try:
        _state_log_fh.close()
    except Exception:
        pass
    _state_log_fh = None


def _planner_outcome():
    """Return (reason, fail_step) based on the runner's planner status.

    Reads the runtime blackboard and step progress from _runner (guarded; _runner
    may be None or the calls may fail). Returns a tuple of:
      - reason: str  ("completed" | "planner_failed" | "finished")
      - fail_step: str | None

    Never raises.
    """
    try:
        if _runner is None:
            return ("finished", None)
        bb = _runner.get_runtime_blackboard()
        status = str(bb.get("PLANNER_STATUS", "") or "")
        if "Completed" in status:
            return ("completed", None)
        if "Failed" in status:
            fail_step = None
            try:
                idx, total, _recipe_title, step_title = _runner.get_step_progress()
                fail_step = f"{idx}/{total} {step_title}"
            except Exception:
                pass
            return ("planner_failed", fail_step)
        return ("finished", None)
    except Exception:
        return ("finished", None)


class _TesterMovePathDrawer(BottingTreeUIMovePathMixin):
    def __init__(self) -> None:
        self.blackboard: dict = {}
        self.draw_move_path_enabled = True
        self.draw_move_path_labels = False
        self.draw_move_path_thickness = 4.0
        self.draw_move_waypoint_radius = 15.0
        self.draw_move_current_waypoint_radius = 20.0
        self.tree = self

    def draw(self) -> None:
        return


_path_drawer = _TesterMovePathDrawer()


def _debug(message: str) -> None:
    if _debug_logging:
        ConsoleLog(MODULE_NAME, message, Console.MessageType.Info)


def _refresh_recipe_files() -> None:
    global _recipe_files, _recipe_tree, _recipe_titles, _recipe_summaries, _selected_recipe, _preview_step_index, _start_step_index
    root = Path(modular_data_root())
    recipes: list[str] = []
    titles: dict[str, str] = {}
    summaries: dict[str, RecipeSummary] = {}
    for path in root.rglob("*.json"):
        rel = path.relative_to(root).as_posix()
        if rel.startswith("tools/") or rel.startswith("prebuilt/"):
            continue
        recipes.append(rel)
        summary = _recipe_summary(rel)
        titles[rel] = summary.title
        summaries[rel] = summary
    _recipe_files = sorted(recipes)
    _recipe_titles = titles
    _recipe_summaries = summaries
    _recipe_tree = _build_recipe_tree(_recipe_files)
    if _selected_recipe not in _recipe_files:
        _selected_recipe = ""
        _preview_step_index = 0
        _start_step_index = 0


def _build_recipe_tree(paths: list[str]) -> dict[str, object]:
    root: dict[str, object] = {"dirs": {}, "files": []}
    for relative_path in paths:
        parts = relative_path.split("/")
        node = root
        for folder in parts[:-1]:
            dirs = node.setdefault("dirs", {})
            if not isinstance(dirs, dict):
                dirs = {}
                node["dirs"] = dirs
            node = dirs.setdefault(folder, {"dirs": {}, "files": []})
        files = node.setdefault("files", [])
        if isinstance(files, list):
            files.append(relative_path)
    return root


def _visible_recipe_files() -> list[str]:
    needle = _filter_text.strip().lower()
    if not needle:
        return list(_recipe_files)
    return [
        path
        for path in _recipe_files
        if needle in path.lower() or needle in (_recipe_titles.get(path) or "").lower()
    ]


def _selected_recipe_path() -> str:
    if _selected_recipe in _recipe_files:
        return _selected_recipe
    return ""


def _browser_node() -> dict[str, object]:
    node = _recipe_tree
    for folder in _browser_path:
        dirs = node.get("dirs", {})
        if not isinstance(dirs, dict):
            return {"dirs": {}, "files": []}
        child = dirs.get(folder)
        if not isinstance(child, dict):
            return {"dirs": {}, "files": []}
        node = child
    return node


def _browser_label() -> str:
    return "/".join(_browser_path) if _browser_path else "modular_data"


def _read_recipe(relative_path: str) -> dict[str, Any]:
    if not relative_path:
        return {}
    path = Path(modular_data_root()) / relative_path
    try:
        recipe = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    return recipe if isinstance(recipe, dict) else {}


def _recipe_summary(relative_path: str) -> RecipeSummary:
    recipe = _read_recipe(relative_path)
    title = str(recipe.get("name") or "").strip()
    if not title:
        title = Path(relative_path).stem.replace("_", " ").title()
    steps = recipe.get("steps", [])
    step_dicts = [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    first_step = _step_label(step_dicts[0], 0) if step_dicts else "No steps"
    kind = Path(relative_path).parts[0] if Path(relative_path).parts else "recipes"
    anchors = sum(1 for step in step_dicts if bool(step.get("anchor")))
    return RecipeSummary(title=title, kind=kind, steps=len(step_dicts), anchors=anchors, first_step=first_step)


def _recipe_steps_for_display(relative_path: str) -> list[dict[str, object]]:
    recipe = _read_recipe(relative_path)
    steps = recipe.get("steps", [])
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


def _step_label(step: dict[str, object], index: int) -> str:
    title = str(step.get("name") or "").strip()
    step_type = str(step.get("type") or "").strip()
    action = str(step.get("action") or step.get("mode") or step.get("target") or "").strip()
    parts = [f"{index + 1:02d}."]
    if title:
        parts.append(title)
    elif step_type:
        parts.append(step_type)
    else:
        parts.append("Step")
    detail = ".".join(part for part in (step_type, action) if part)
    if detail:
        parts.append(f"({detail})")
    if bool(step.get("anchor")):
        parts.append("[anchor]")
    return " ".join(parts)


def _step_type_label(step: dict[str, object]) -> str:
    step_type = str(step.get("type") or "step").strip()
    action = str(step.get("action") or step.get("mode") or "").strip()
    return ".".join(part for part in (step_type, action) if part)


def _points_count(step: dict[str, object]) -> int:
    points = step.get("points")
    if isinstance(points, list):
        return len(points)
    if "x" in step and "y" in step:
        return 1
    return 0


def _coerce_point(value: object) -> tuple[float, float] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
    return None


def _step_points(step: dict[str, object]) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    raw_points = step.get("points")
    if isinstance(raw_points, list):
        for raw_point in raw_points:
            point = _coerce_point(raw_point)
            if point is not None:
                points.append(point)
    point = _coerce_point(step.get("point"))
    if point is not None:
        points.append(point)
    if "x" in step and "y" in step:
        try:
            points.append((float(step["x"]), float(step["y"])))
        except (TypeError, ValueError):
            pass
    return points


def _recipe_route_points(relative_path: str, *, start_step_index: int = 0) -> list[tuple[float, float]]:
    steps = _recipe_steps_for_display(relative_path)
    route_points: list[tuple[float, float]] = []
    for step in steps[max(0, int(start_step_index)) :]:
        if str(step.get("type") or "").strip() != "route":
            continue
        route_points.extend(_step_points(step))
    return route_points


def _path_draw_blackboard() -> dict:
    if _runner is not None:
        blackboard = _runner.get_runtime_blackboard()
        points = blackboard.get("move_path_points")
        if isinstance(points, list) and points:
            state = str(blackboard.get("move_state") or "")
            if state in ("running", "paused") or _runner_is_running() or _runner_is_paused():
                blackboard["move_state"] = "running" if _runner_is_running() else "paused"
                return blackboard

    points = _recipe_route_points(_selected_recipe_path(), start_step_index=_start_step_index)
    if not points:
        return {}
    current_index = min(max(0, _preview_step_index - _start_step_index), len(points) - 1)
    return {
        "move_state": "paused",
        "move_reason": "selected recipe preview",
        "move_target": points[-1],
        "move_path_index": 0,
        "move_path_count": len(points),
        "move_path_points": points,
        "move_current_waypoint": points[current_index],
        "move_current_waypoint_index": current_index,
    }


def _draw_move_path_overlay() -> None:
    if not _draw_move_path:
        return
    blackboard = _path_draw_blackboard()
    if not blackboard:
        return
    _path_drawer.blackboard = blackboard
    _path_drawer.draw_move_path_labels = _draw_move_path_labels
    _path_drawer.draw_move_path_thickness = _draw_move_path_thickness
    _path_drawer.draw_move_waypoint_radius = _draw_move_waypoint_radius
    _path_drawer.draw_move_current_waypoint_radius = _draw_move_current_waypoint_radius
    _path_drawer.DrawMovePathIfEnabled()


def _spec_from_relative_path(relative_path: str) -> RecipeSpec:
    rel = Path(relative_path)
    if len(rel.parts) < 2:
        raise ValueError("Recipe must be inside a modular_data subfolder.")
    kind = rel.parts[0]
    key = Path(*rel.parts[1:]).with_suffix("").as_posix()
    title = _recipe_titles.get(relative_path) or Path(relative_path).stem.replace("_", " ").title()
    return RecipeSpec(kind=kind, key=key, title=title)


def _inventory_log_sample() -> None:
    """Track A: slots-free series + bag snapshots -> inventory_pressure.jsonl.

    Emits a "sample" line on slots-free change / map change / first ready
    frame, and a "bags" stack snapshot (model+qty, bags 1-4) on map change --
    consecutive bag diffs are the offline loot-per-lap measurement
    (python -m ecto_bot.inventory_pressure). Always-on like position_dump;
    polls at most once per 5s, writes only on change. Never raises.
    """
    global _inv_log_last, _inv_prev_free, _inv_prev_map
    if not _INVENTORY_LOG_ENABLED:
        return
    now = time.time()
    if (now - _inv_log_last) < 5.0:
        return
    _inv_log_last = now
    try:
        # MAP-READY GATE: native reads during zone-in hard-crash Gw.exe.
        if not Map.IsMapReady() or Map.IsMapLoading():
            return
        mid = int(Map.GetMapID() or 0)
        free = int(Inventory.GetFreeSlotCount())
        used, capacity = Inventory.GetInventorySpace()
    except Exception:
        return

    first = _inv_prev_free is None
    map_changed = (not first) and mid != _inv_prev_map
    free_changed = (not first) and free != _inv_prev_free
    if not (first or map_changed or free_changed):
        return
    trigger = "start" if first else ("map_change" if map_changed else "slots_change")
    _inv_prev_free = free
    _inv_prev_map = mid

    base: dict = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ms": int(now * 1000),
        "run": "",
        "event": "sample",
        "trigger": trigger,
        "map_id": mid,
        "free": free,
        "used": int(used),
        "capacity": int(capacity),
    }
    try:
        base["account"] = str(Player.GetAccountEmail() or "")
    except Exception:
        pass
    try:
        base["gold"] = int(Inventory.GetGoldOnCharacter())
    except Exception:
        pass
    try:
        if _runner is not None and _runner.is_running():
            base["run"] = _run_ts
            base["step"] = str(_runner.get_current_step_name() or "")
            base["step_idx"] = int(_runner.get_step_progress()[0])
    except Exception:
        pass

    lines = [base]
    if first or map_changed:
        try:
            counts: dict = {}
            bags = ItemArray.CreateBagList(1, 2, 3, 4)
            for item_id in ItemArray.GetItemArray(bags) or []:
                try:
                    model = int(Item.GetModelID(item_id) or 0)
                    qty = int(Item.Properties.GetQuantity(item_id) or 0)
                except Exception:
                    continue
                if model:
                    counts[model] = counts.get(model, 0) + max(1, qty)
            bag_line = dict(base)
            bag_line["event"] = "bags"
            for drop in ("free", "used", "capacity", "gold"):
                bag_line.pop(drop, None)
            bag_line["items"] = [{"model": m, "qty": q} for m, q in sorted(counts.items())]
            lines.append(bag_line)
        except Exception:
            pass

    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "inventory_pressure.jsonl"), "a", encoding="utf-8") as fh:
            for obj in lines:
                fh.write(json.dumps(obj) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        pass


def _capture_ground_snapshot(map_id: int) -> "dict | None":
    """Enumerate every floor item with owner + distance + the looter's would-loot
    verdicts. Returns a `from_map` snapshot dict, or None on any fault.

    `loot_now` / `loot_far` mirror the headless looter's own filter call
    (HeroAI/headless_tree.py:117) at Earshot / Compass, so they reflect exactly
    what the bot would (and would not) grab -- the pure side disentangles owner vs
    rarity vs range from these two flags plus the raw owner id.
    """
    try:
        your_id = int(Player.GetAgentID() or 0)
        px, py = Player.GetXY()
    except Exception:
        return None

    try:
        free = int(Inventory.GetFreeSlotCount())
    except Exception:
        free = None

    # in_aggro proxy: any living foe within Earshot (the looter gates on aggro).
    in_aggro = False
    try:
        foes = AgentArray.Filter.ByDistance(
            AgentArray.GetEnemyArray(), (px, py), Range.Earshot.value
        )
        in_aggro = any(Agent.IsAlive(fid) for fid in foes)
    except Exception:
        pass

    near: set = set()
    far: set = set()
    try:
        near = set(LootConfig().GetfilteredLootArray(
            Range.Earshot.value, multibox_loot=True, allow_unasigned_loot=False))
    except Exception:
        pass
    try:
        far = set(LootConfig().GetfilteredLootArray(
            Range.Compass.value, multibox_loot=True, allow_unasigned_loot=False))
    except Exception:
        pass

    try:
        ground = AgentArray.GetItemArray() or []
    except Exception:
        ground = []
    items: list = []
    for aid in ground:
        try:
            ax, ay = Agent.GetXY(aid)
            dist = Utils.Distance((px, py), (ax, ay))
            owner = int(Agent.GetItemAgentOwnerID(aid))
            item_data = Agent.GetItemAgentByID(aid)
            model = int(Item.GetModelID(item_data.item_id)) if item_data else 0
        except Exception:
            continue
        items.append({
            "agent_id": int(aid),
            "model": model,
            "owner": owner,
            "dist": round(float(dist), 1),
            "loot_now": aid in near,
            "loot_far": aid in far,
        })

    n_ground = len(items)
    items.sort(key=lambda it: it["dist"])
    return {
        "from_map": int(map_id),
        "free": free,
        "in_aggro": in_aggro,
        "your_id": your_id,
        "n_ground": n_ground,
        "all_ids": [it["agent_id"] for it in items],  # uncapped; for cumulative count
        "items": items[:64],   # cap, nearest first
    }


def _loot_ground_snapshot() -> None:
    """Track C: ground-loot snapshot -> loot_misses.jsonl (pickup-success audit).

    The instance and its un-looted drops vanish the moment the map id changes, so
    the leftovers must be read from the map we are LEAVING: we keep a rolling
    in-instance snapshot and flush the last one as a `left_area` event on the
    transition. ecto_bot.loot_misses attributes each leftover to a reason and
    settles the owner_id question. Always-on like the inventory sampler; the
    map-ready gate keeps native agent reads off the zone-in crash path. Never raises.
    """
    global _loot_log_last, _loot_prev_map, _loot_prev_snapshot, _loot_seen_ids
    if not _LOOT_LOG_ENABLED:
        return
    now = time.time()
    if (now - _loot_log_last) < 1.5:
        return
    _loot_log_last = now
    try:
        # MAP-READY GATE: native reads during zone-in hard-crash Gw.exe.
        if not Map.IsMapReady() or Map.IsMapLoading():
            return
        mid = int(Map.GetMapID() or 0)
    except Exception:
        return

    # Map changed -> the held snapshot was taken in the instance we just left;
    # emit it as that area's leftovers, then re-seed in the new map.
    if _loot_prev_map is not None and mid != _loot_prev_map and _loot_prev_snapshot:
        record = dict(_loot_prev_snapshot)
        record.pop("all_ids", None)
        record["event"] = "left_area"
        record["to_map"] = mid
        record["dropped"] = len(_loot_seen_ids)  # distinct items ever on this floor
        record["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        record["ms"] = int(now * 1000)
        record["run"] = ""
        try:
            record["account"] = str(Player.GetAccountEmail() or "")
        except Exception:
            pass
        try:
            if _runner is not None and _runner.is_running():
                record["run"] = _run_ts
        except Exception:
            pass
        try:
            root = modular_logs_root()
            os.makedirs(root, exist_ok=True)
            with open(os.path.join(root, "loot_misses.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            pass
        _loot_prev_snapshot = None
        _loot_seen_ids = set()

    _loot_prev_map = mid

    # Refresh the in-instance snapshot only while agents are safe to read.
    try:
        if not Map.IsExplorable():
            return
        snap = _capture_ground_snapshot(mid)
        if snap is not None:
            _loot_prev_snapshot = snap
            _loot_seen_ids.update(snap.get("all_ids") or [])
    except Exception:
        return


def _resolve_watch_ids() -> list:
    """Resolve the effect watch-list to skill ids, ONCE per session.

    Defaults to Heroic Refrain (resolved by name -- never hardcode the id; it is
    3431, not a guessable literal). An optional ``party_perf_watch.json`` in the
    log dir overrides the list: ``{"skills": ["Heroic_Refrain", 3431, ...]}`` --
    string entries resolve by name, ints are taken as ids. Skill-name resolution
    needs the game loaded, so we keep retrying until it yields a non-empty list.
    """
    global _pp_watch_ids
    if _pp_watch_ids:
        return _pp_watch_ids
    names = list(_pp_watch_names)
    extra_ids: list = []
    try:
        cfg_path = os.path.join(modular_logs_root(), "party_perf_watch.json")
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            items = cfg.get("skills") if isinstance(cfg, dict) else cfg
            # A well-formed override REPLACES the defaults; a malformed or empty
            # config is ignored so the watch-list never silently empties (which
            # would drop Heroic Refrain tracking with no error).
            if isinstance(items, list) and items:
                names = []
                for it in items:
                    if isinstance(it, str):
                        names.append(it)
                    else:
                        try:
                            extra_ids.append(int(it))
                        except (TypeError, ValueError):
                            pass
    except Exception:
        pass

    ids: list = []
    for nm in names:
        try:
            sid = int(GLOBAL_CACHE.Skill.GetID(nm) or 0)
        except Exception:
            sid = 0
        if sid:
            ids.append(sid)
    ids.extend(extra_ids)

    seen: set = set()
    deduped = [s for s in ids if not (s in seen or seen.add(s))]
    if deduped:
        _pp_watch_ids = deduped   # cache only once non-empty (skills were loaded)
    return deduped


def _pp_pct(cur, maximum) -> "float | None":
    """Normalize a (current, max) reading to a 0..1 fraction.

    ``current`` is expected to already be 0..1 (Agent.GetHealth/GetEnergy); if it
    instead arrives as an absolute value (> 1.5) we divide by ``maximum``. Returns
    None when unreadable.
    """
    try:
        c = float(cur)
    except (TypeError, ValueError):
        return None
    if c < 0:
        return None
    if c > 1.5:   # looks absolute -> normalize by max
        try:
            m = float(maximum)
        except (TypeError, ValueError):
            return None
        if m <= 0:
            return None
        c = c / m
    return round(max(0.0, min(1.0, c)), 4)


def _pp_add_member(out: list, agent_id: int, kind: str, account: str, watch: list) -> None:
    """Append one member's snapshot: hp%/energy%/max/alive + watched effects present.

    Energy is readable for self + own heroes (probably henchmen); a member whose
    max-energy reads 0 is treated as energy-unreadable (``energy_pct = null``) and
    excluded from energy stats downstream (tracked as coverage < 1.0).
    """
    try:
        name = str(Agent.GetNameByID(agent_id) or "")
    except Exception:
        name = ""
    try:
        max_hp = int(Agent.GetMaxHealth(agent_id) or 0)
    except Exception:
        max_hp = 0
    try:
        hp = _pp_pct(Agent.GetHealth(agent_id), max_hp)
    except Exception:
        hp = None
    try:
        max_e = int(Agent.GetMaxEnergy(agent_id) or 0)
    except Exception:
        max_e = 0
    energy = None
    if max_e > 0:
        try:
            energy = _pp_pct(Agent.GetEnergy(agent_id), max_e)
        except Exception:
            energy = None
    try:
        alive = bool(Agent.IsAlive(agent_id))
    except Exception:
        alive = True
    effects: list = []
    for sid in watch:
        try:
            if GLOBAL_CACHE.Effects.HasEffect(agent_id, sid):
                effects.append(sid)
        except Exception:
            pass
    out.append({
        "name": name,
        "kind": kind,
        "owner_account": account,
        "agent_id": int(agent_id),
        "hp_pct": hp,
        "energy_pct": energy,
        "max_hp": max_hp or None,
        "max_energy": max_e or None,
        "alive": alive,
        "effects": effects,
    })


def _party_perf_sample() -> None:
    """Party Analyzer: per-party-member hp%/energy%/watched-effect presence +
    party-owned spirit presence -> party_perf.jsonl, one line per ~1s tick.

    Always-on sibling of the inventory/loot samplers. Map-ready gated (native
    reads during zone-in hard-crash Gw.exe) and throttled; never raises.
    """
    global _pp_log_last
    if not _PARTY_PERF_LOG_ENABLED:
        return
    now = time.time()
    if (now - _pp_log_last) < _pp_interval:
        return
    _pp_log_last = now
    try:
        # MAP-READY GATE: native reads during zone-in hard-crash Gw.exe.
        if not Map.IsMapReady() or Map.IsMapLoading():
            return
        mid = int(Map.GetMapID() or 0)
        my_id = int(Player.GetAgentID() or 0)
    except Exception:
        return
    if my_id <= 0:
        return

    watch = _resolve_watch_ids()
    try:
        account = str(Player.GetAccountEmail() or "")
    except Exception:
        account = ""

    # Members THIS client controls: self + my heroes + henchmen.
    members: list = []
    _pp_add_member(members, my_id, "player", account, watch)

    try:
        my_login = int(Party.Players.GetLoginNumberByAgentID(my_id) or 0)
    except Exception:
        my_login = 0
    try:
        for h in Party.GetHeroes() or []:
            try:
                if int(getattr(h, "owner_player_id", 0) or 0) != my_login:
                    continue
                hid = int(getattr(h, "agent_id", 0) or 0)
            except Exception:
                continue
            if hid > 0:
                _pp_add_member(members, hid, "hero", account, watch)
    except Exception:
        pass
    try:
        for hen in Party.GetHenchmen() or []:
            try:
                hid = int(getattr(hen, "agent_id", 0) or 0)
            except Exception:
                continue
            if hid > 0:
                _pp_add_member(members, hid, "henchman", account, watch)
    except Exception:
        pass

    if not members:
        return

    # Party-owned spirits alive in the instance (owner is one of my members; an
    # owner of 0 = unknown caster, kept so single-account farms aren't blanked).
    spirits: list = []
    party_ids = {m["agent_id"] for m in members}
    try:
        for sid in AgentArray.GetSpiritPetArray() or []:
            try:
                if not Agent.IsSpirit(sid) or not Agent.IsAlive(sid):
                    continue
                model = int(Agent.GetPlayerNumber(sid) or 0)
                if model not in SpiritModelID._value2member_map_:
                    continue
                owner = int(Agent.GetOwnerID(sid) or 0)
                if owner != 0 and owner not in party_ids:
                    continue   # enemy / another party's spirit
                try:
                    skill_id = int(SPIRIT_BUFF_MAP.get(SpiritModelID(model)) or 0)
                except Exception:
                    skill_id = 0
                spirits.append({
                    "model_id": model,
                    "skill_id": skill_id or None,
                    "agent_id": int(sid),
                    "owner_id": owner,
                })
            except Exception:
                continue
    except Exception:
        pass

    record: dict = {
        "event": "party_perf",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ms": int(now * 1000),
        "account": account,
        "run": "",
        "map_id": mid,
        "watch": list(watch),
        "members": members,
        "spirits": spirits,
    }
    try:
        if _runner is not None and _runner.is_running():
            record["run"] = _run_ts
    except Exception:
        pass

    try:
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "party_perf.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        pass


def _emit_run_manifest(relative_path: str, start_step_index: int, loop: bool) -> None:
    """One-line run manifest -> run_manifest.jsonl (Track A).

    Records what configuration this run ACTUALLY started with: recipe version
    sha1/mtime (step indices renumber on recipe edits), raw options block,
    fork commit, account/char, loop + 1-based start step. The dashboard
    auto-ingests any new *.jsonl as a service log. Never raises.
    """
    try:
        record: dict = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "ms": int(time.time() * 1000),
            "event": "manifest",
            "run": _run_ts,
            "recipe": str(relative_path),
            "loop": bool(loop),
            "start_step": int(start_step_index) + 1,   # 1-based, matches the UI
        }
        try:
            record["account"] = str(Player.GetAccountEmail() or "")
        except Exception:
            pass
        try:
            record["char"] = str(Player.GetName() or "")
        except Exception:
            pass
        try:
            recipe_abs = os.path.join(modular_data_root(), relative_path)
            with open(recipe_abs, "rb") as fh:
                raw = fh.read()
            record["recipe_sha1"] = hashlib.sha1(raw).hexdigest()[:12]
            record["recipe_mtime"] = int(os.path.getmtime(recipe_abs))
            obj = json.loads(raw.decode("utf-8"))
            steps = obj.get("steps")
            if isinstance(steps, list):
                record["steps"] = len(steps)
            options = obj.get("options")
            if isinstance(options, dict):
                record["options"] = options
        except Exception:
            pass
        try:
            fork_root = os.path.normpath(
                os.path.join(os.path.dirname(__file__), "..", "..", "..")
            )
            with open(os.path.join(fork_root, ".git", "HEAD"), "r", encoding="utf-8") as fh:
                head = fh.read().strip()
            if head.startswith("ref:"):
                ref = head.split(" ", 1)[1].strip()
                record["fork_branch"] = ref.rsplit("/", 1)[-1]
                with open(os.path.join(fork_root, ".git", *ref.split("/")), "r", encoding="utf-8") as fh:
                    record["fork_head"] = fh.read().strip()[:8]
            else:
                record["fork_head"] = head[:8]
        except Exception:
            pass
        root = modular_logs_root()
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "run_manifest.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        pass


def _start_recipe(relative_path: str, start_step_index: int, loop: bool) -> None:
    """Core start path used by both the UI button and the watchdog resume hook.

    Constructs the runner, stamps _run_ts, and opens the full logger set
    (state log, telemetry, splits). Any existing run should be stopped before
    calling this. Never raises — errors are captured into _status.
    """
    global _runner, _status, _last_recipe, _run_ts
    # Flush any leftover queued Move/Interact actions from the previous run so
    # they cannot bleed into this one (leftover-queue stutter fix; mirrors
    # DervCOFFarm.py:160 ResetAllQueues-on-start). Guarded: never raises.
    try:
        ActionQueueManager().ResetNonTransitionQueues()
    except Exception:
        pass
    if not relative_path:
        _status = "No recipe path provided."
        return
    try:
        spec = _spec_from_relative_path(relative_path)
    except Exception as exc:
        _status = f"Bad recipe path: {exc}"
        return
    try:
        runner = BTRecipeRunner(
            name=f"Modular Tester: {relative_path}",
            specs=[spec],
            start_step_index=start_step_index,
            loop=bool(loop),
            debug_hook=_debug,
        )
        runner.start()
        _runner = runner
        _run_ts = time.strftime("%Y%m%d_%H%M%S")
        _state_log_open(relative_path)   # uses _run_ts
        _telemetry_open(relative_path)   # uses _run_ts
        _splits_open()
        _emit_run_manifest(relative_path, start_step_index, loop)
        _last_recipe = relative_path
        _status = f"Started {relative_path} @ step {start_step_index + 1}."
    except Exception as exc:
        _runner = None
        _status = f"Start failed: {exc}"


def _start_selected_recipe() -> None:
    """UI button path: start the selected recipe from the chosen start step."""
    global _status
    relative_path = _selected_recipe_path()
    if not relative_path:
        _status = "No recipe selected."
        return
    _start_recipe(relative_path, _start_step_index, bool(_loop))


def _maybe_resume_from_watchdog() -> None:
    """Check resume.json and, on a new run_id, start the recipe at the resolved step.

    Three-tier step resolution (mirrors Frostmaw Autostart logic):
      1. adaptive + same map as crash + crash_step in [1, num_steps]
         -> resume at the exact crashed step (in-place continue)
      2. adaptive + live map is a known dungeon level in dungeon_steps
         -> resume at that level's entry step (fallback when tier 1 doesn't apply)
      3. else -> nominal start_step from the payload

    Fully guarded — a fault in this function must never break the widget.
    Only fires when no run is active (idempotent: a run_id starts exactly once).
    """
    global _resume_last_run_id, _status
    try:
        # Read resume.json; bail quickly when absent / malformed.
        try:
            with open(RESUME_PATH, encoding="utf-8-sig") as _f:
                _req = json.load(_f)
            if not isinstance(_req, dict):
                return
        except (OSError, ValueError):
            return

        run_id = str(_req.get("run_id", ""))
        if not run_id or run_id == _resume_last_run_id:
            return  # no request, or already handled this run_id

        # TTL: a stale resume.json is a landmine. Live-hit 2026-06-10 01:28: a 15-min-old
        # leftover (staged, never acked, never cleaned) was consumed the instant a crash-
        # rejoin landed in-game and started step-1 Travel out of the freshly-rejoined
        # instance mid-load -> instant hard crash. Older than 180s -> delete and ignore.
        try:
            _age = time.time() - float(_req.get("ts") or 0)
        except Exception:
            _age = 0.0
        if _age > 180.0:
            try:
                os.remove(RESUME_PATH)
            except OSError:
                pass
            return

        # ACCOUNT GUARD: when resume.json carries the target account's email, only the
        # client logged into THAT account may consume it. Every client in the install
        # runs this same widget, so without this any client wins the race and starts the
        # recipe on the wrong account (live-hit 2026-06-09: bdonne33 picked up peronia's
        # Frostmaw resume). Mismatch leaves resume.json untouched for the right client;
        # an empty own-email (still loading) retries next frame; a payload without
        # "account" keeps today's first-come behavior.
        target_account = str(_req.get("account", "") or "").strip().lower()
        if target_account:
            try:
                my_account = str(Player.GetAccountEmail() or "").strip().lower()
            except Exception:
                my_account = ""
            if my_account != target_account:
                return

        # A run is already active — don't interrupt it, UNLESS the watchdog explicitly
        # forces (stuck-wedge re-lap: a wedged run is still ticking by definition, so a
        # non-force resume could never break it). The start path below stops any
        # existing runner before starting.
        if (_runner_is_running() or _runner_is_paused()) and not bool(_req.get("force", False)):
            return

        # Wait until we're in-game — map loads asynchronously after a relaunch.
        try:
            cur_map = int(Map.GetMapID() or 0)
            in_game = cur_map > 0 and int(Player.GetAgentID() or 0) > 0
        except Exception:
            cur_map, in_game = 0, False
        if not in_game:
            return  # not loaded yet; retry next frame, leave resume.json in place

        recipe = str(_req.get("recipe", ""))
        nominal_step = int(_req.get("start_step", 1))
        loop = bool(_req.get("loop", True))

        # Three-tier step resolution.
        adaptive = bool(_req.get("adaptive", False))
        crash_step = _req.get("crash_step")
        crash_map = _req.get("crash_map")
        num_steps = _req.get("num_steps")
        dungeon_steps = _req.get("dungeon_steps")
        start_step = nominal_step
        if adaptive:
            # Tier 1: exact in-place resume when char is back in the crashed map.
            same_map = (crash_step is not None and crash_map is not None
                        and cur_map == int(crash_map))
            if same_map:
                cs = int(crash_step)
                in_range = (not num_steps) or (1 <= cs <= int(num_steps))
                if in_range:
                    start_step = cs
            if start_step == nominal_step and dungeon_steps:
                # Tier 2: entry-step fallback for the current dungeon level.
                entry = dungeon_steps.get(str(cur_map))
                if entry is not None:
                    try:
                        start_step = int(entry)
                    except (TypeError, ValueError):
                        pass

        # Mark as handled BEFORE starting so a start failure doesn't hot-loop.
        _resume_last_run_id = run_id

        # If a stopped/finished runner still exists, stop it cleanly first.
        if _runner is not None:
            try:
                _runner.stop()
            except Exception:
                pass

        # Start the recipe via the shared full-instrumentation path.
        _start_recipe(recipe, max(0, start_step - 1), loop)  # payload is 1-based

        # Note whether this was an adaptive resume for the status line.
        if adaptive and start_step != nominal_step:
            _status = _status + " [adaptive: in-dungeon continue]"

        # Write started.json ack.
        try:
            os.makedirs(WATCHDOG_DIR, exist_ok=True)
            _tmp = STARTED_PATH + ".tmp"
            with open(_tmp, "w", encoding="utf-8") as _sf:
                json.dump({"run_id": run_id, "start_step": start_step,
                           "ts": time.time()}, _sf)
                _sf.flush()
                os.fsync(_sf.fileno())
            os.replace(_tmp, STARTED_PATH)
        except OSError:
            pass

        # Delete resume.json so the watchdog knows it was consumed.
        try:
            os.remove(RESUME_PATH)
        except OSError:
            pass

    except Exception:
        # A fault here must never surface to the widget frame loop.
        pass


def _hard_stop_player() -> None:
    """Belt-and-suspenders so Stop TRULY halts the character.

    The recovery services can leave the player's target parked on SELF
    (clear_dead_target.retarget_self_on_death) or on a stale enemy; combined with HeroAI
    still re-acquiring, that keeps the player jittering after the tree has already stopped.
    Drop the target and issue a stop-in-place. Fully guarded — never raises.

    Order matters: flush queued actions FIRST (so the stop commands we enqueue
    next are not immediately wiped), then enqueue ChangeTarget + Move-to-self.
    ResetNonTransitionQueues preserves the TRANSITION queue owned by other widgets.
    """
    # 1. Flush any already-queued Move/Interact/etc so they don't fire after Stop.
    #    Use ResetNonTransitionQueues to leave the TRANSITION queue intact.
    try:
        ActionQueueManager().ResetNonTransitionQueues()
    except Exception:
        pass
    try:
        from Py4GWCoreLib import Player
    except Exception:
        return
    # 2. Drop the current target (0 is never a stale agent → assertion-safe).
    try:
        Player.ChangeTarget(0)
    except Exception:
        pass
    # 3. Move-to-self cancels any in-flight walk; these two commands now survive
    #    because the queue was cleared before they were enqueued.
    try:
        x, y = Player.GetXY()
        Player.Move(float(x), float(y))
    except Exception:
        pass


def _stop_runner() -> None:
    global _status
    if _runner is not None:
        _runner.stop()
    # Post-stop trace: open BEFORE hard-stop so the marks bracket it.
    _poststop_open("manual_stop")
    if _poststop is not None:
        try:
            _poststop.mark("bt_stopped", _poststop_snap())
        except Exception:
            pass
    _hard_stop_player()
    if _poststop is not None:
        try:
            _poststop.mark("hard_stop_done", _poststop_snap())
        except Exception:
            pass
    _splits_close("manual_stop")
    _state_log_close("manual_stop")
    _telemetry_close("manual_stop")
    _status = "Stopped."


def _pause_runner() -> None:
    global _status
    if _runner is not None:
        _runner.pause()
    _status = "Paused."


def _resume_runner() -> None:
    global _status
    if _runner is not None:
        _runner.resume()
    _status = "Resumed."


def _runner_is_running() -> bool:
    return _runner is not None and bool(_runner.is_running())


def _runner_is_paused() -> bool:
    return _runner is not None and bool(_runner.is_paused())


def _progress_fraction() -> float:
    if _runner is None:
        return 0.0
    step_current, step_total, _recipe_title, _step_title = _runner.get_step_progress()
    if step_total <= 0:
        return 0.0
    return max(0.0, min(1.0, float(step_current) / float(step_total)))


def _kind_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for summary in _recipe_summaries.values():
        counts[summary.kind] = counts.get(summary.kind, 0) + 1
    return counts


def _draw_text(label: str, color: tuple[float, float, float, float] = TEXT) -> None:
    PyImGui.text_colored(label, color)


def _draw_label_value(label: str, value: str, color: tuple[float, float, float, float] = TEXT) -> None:
    PyImGui.text_colored(label, MUTED)
    PyImGui.same_line(0, 6)
    PyImGui.text_colored(value, color)


def _draw_button_style(
    base: tuple[float, float, float, float],
    hover: tuple[float, float, float, float],
    active: tuple[float, float, float, float],
) -> None:
    PyImGui.push_style_color(PyImGui.ImGuiCol.Button, base)
    PyImGui.push_style_color(PyImGui.ImGuiCol.ButtonHovered, hover)
    PyImGui.push_style_color(PyImGui.ImGuiCol.ButtonActive, active)


def _pop_button_style() -> None:
    PyImGui.pop_style_color(3)


def _selectable_row(label: str, selected: bool = False) -> bool:
    return PyImGui.selectable(label, selected, int(PyImGui.SelectableFlags.SpanAllColumns), [0.0, 0.0])


def _push_tester_theme() -> int:
    colors = [
        (PyImGui.ImGuiCol.WindowBg, WINDOW_BG),
        (PyImGui.ImGuiCol.ChildBg, PANEL_BG),
        (PyImGui.ImGuiCol.PopupBg, PANEL_BG),
        (PyImGui.ImGuiCol.Border, BORDER),
        (PyImGui.ImGuiCol.FrameBg, PANEL_ALT_BG),
        (PyImGui.ImGuiCol.FrameBgHovered, (0.13, 0.17, 0.19, 1.0)),
        (PyImGui.ImGuiCol.FrameBgActive, (0.15, 0.22, 0.25, 1.0)),
        (PyImGui.ImGuiCol.TitleBg, (0.055, 0.070, 0.085, 1.0)),
        (PyImGui.ImGuiCol.TitleBgActive, (0.080, 0.125, 0.145, 1.0)),
        (PyImGui.ImGuiCol.Header, HEADER_BG),
        (PyImGui.ImGuiCol.HeaderHovered, HEADER_HOVER),
        (PyImGui.ImGuiCol.HeaderActive, HEADER_ACTIVE),
        (PyImGui.ImGuiCol.Separator, BORDER),
        (PyImGui.ImGuiCol.SeparatorHovered, ACCENT),
        (PyImGui.ImGuiCol.SeparatorActive, ACCENT),
        (PyImGui.ImGuiCol.Tab, (0.075, 0.105, 0.125, 1.0)),
        (PyImGui.ImGuiCol.TabHovered, HEADER_HOVER),
        (PyImGui.ImGuiCol.TabActive, (0.10, 0.32, 0.38, 1.0)),
        (PyImGui.ImGuiCol.TabUnfocused, (0.065, 0.080, 0.095, 1.0)),
        (PyImGui.ImGuiCol.TabUnfocusedActive, (0.085, 0.145, 0.165, 1.0)),
        (PyImGui.ImGuiCol.TableHeaderBg, (0.09, 0.13, 0.15, 1.0)),
        (PyImGui.ImGuiCol.TableBorderStrong, BORDER),
        (PyImGui.ImGuiCol.TableBorderLight, (0.13, 0.18, 0.20, 0.70)),
        (PyImGui.ImGuiCol.TableRowBg, (0.08, 0.10, 0.12, 0.68)),
        (PyImGui.ImGuiCol.TableRowBgAlt, (0.10, 0.12, 0.14, 0.72)),
        (PyImGui.ImGuiCol.ScrollbarBg, (0.055, 0.070, 0.085, 0.88)),
        (PyImGui.ImGuiCol.ScrollbarGrab, (0.18, 0.29, 0.33, 0.90)),
        (PyImGui.ImGuiCol.ScrollbarGrabHovered, (0.23, 0.39, 0.45, 1.0)),
        (PyImGui.ImGuiCol.ScrollbarGrabActive, (0.28, 0.54, 0.62, 1.0)),
        (PyImGui.ImGuiCol.CheckMark, ACCENT),
        (PyImGui.ImGuiCol.TextSelectedBg, (0.22, 0.54, 0.62, 0.38)),
    ]
    for color_index, color in colors:
        PyImGui.push_style_color(color_index, color)
    return len(colors)


def _primary_button(label: str, width: float = 0.0) -> bool:
    _draw_button_style((0.10, 0.45, 0.52, 1.0), (0.12, 0.58, 0.66, 1.0), (0.08, 0.36, 0.42, 1.0))
    clicked = PyImGui.button(label, width, 28)
    _pop_button_style()
    return clicked


def _danger_button(label: str, width: float = 0.0) -> bool:
    _draw_button_style((0.56, 0.18, 0.18, 1.0), (0.70, 0.22, 0.22, 1.0), (0.42, 0.12, 0.12, 1.0))
    clicked = PyImGui.button(label, width, 28)
    _pop_button_style()
    return clicked


def _quiet_button(label: str, width: float = 0.0) -> bool:
    _draw_button_style((0.18, 0.21, 0.24, 1.0), (0.24, 0.28, 0.32, 1.0), (0.14, 0.16, 0.18, 1.0))
    clicked = PyImGui.button(label, width, 28)
    _pop_button_style()
    return clicked


def _status_color() -> tuple[float, float, float, float]:
    if _runner_is_running():
        return GOOD
    if _runner_is_paused():
        return WARN
    if _status.lower().startswith("start failed"):
        return BAD
    if _runner is not None:
        return WARN
    return MUTED


def _status_text() -> str:
    if _runner_is_running():
        return "Running"
    if _runner_is_paused():
        return "Paused"
    if _runner is None:
        return "Ready"
    return "Stopped"


def _draw_top_bar() -> None:
    global _loop, _debug_logging, _draw_move_path, _draw_move_path_labels
    PyImGui.begin_group()
    PyImGui.text_scaled("Modular Tester", ACCENT, 1.22)
    PyImGui.text_colored("Browse Sources/modular_data, choose a JSON recipe, pick a start step, run it.", MUTED)
    PyImGui.end_group()
    PyImGui.same_line(max(0.0, PyImGui.get_content_region_avail()[0] - 84.0), 10)
    _draw_text(_status_text(), _status_color())
    PyImGui.separator()
    _loop = PyImGui.checkbox("Loop", _loop)
    PyImGui.same_line(0, 14)
    _debug_logging = PyImGui.checkbox("Debug logging", _debug_logging)
    PyImGui.same_line(0, 14)
    _draw_move_path = PyImGui.checkbox("Draw path", _draw_move_path)
    PyImGui.same_line(0, 14)
    _draw_move_path_labels = PyImGui.checkbox("Path labels", _draw_move_path_labels)


def _draw_recipe_picker() -> None:
    global _filter_text
    if not _recipe_files:
        _refresh_recipe_files()

    _draw_section_title("Recipes", f"{len(_recipe_files)} loaded")
    _draw_selection_controls()
    PyImGui.spacing()
    PyImGui.set_next_item_width(max(120.0, PyImGui.get_content_region_avail()[0] - 82.0))
    _filter_text = PyImGui.input_text("##modular_tester_filter", _filter_text, 128)
    PyImGui.same_line(0, 6)
    if _quiet_button("Refresh", 74):
        _refresh_recipe_files()
    PyImGui.spacing()
    _draw_kind_strip()
    PyImGui.spacing()
    if _filter_text.strip():
        _draw_filtered_recipes()
    else:
        _draw_button_browser()


def _draw_selection_controls() -> None:
    selected = _selected_recipe_path()
    running = _runner_is_running()
    paused = _runner_is_paused()
    can_go_up = bool(_browser_path) and not _filter_text.strip()
    PyImGui.begin_disabled(not can_go_up)
    if _quiet_button("Up", 42):
        _go_up()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not selected or running)
    if _primary_button("Run", 58):
        _start_selected_recipe()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not running)
    if _quiet_button("Pause", 58):
        _pause_runner()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not paused)
    if _primary_button("Resume", 68):
        _resume_runner()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not (running or paused))
    if _danger_button("Stop", 52):
        _stop_runner()
    PyImGui.end_disabled()


def _go_up() -> None:
    global _browser_path
    if _browser_path:
        _browser_path = _browser_path[:-1]


def _draw_kind_strip() -> None:
    global _browser_path, _filter_text
    counts = _kind_counts()
    if not counts:
        PyImGui.text_colored("No recipes found.", MUTED)
        return
    if PyImGui.begin_child("##modular_tester_kind_strip", (0, 118), True, PyImGui.WindowFlags.NoFlag):
        flags = PyImGui.TableFlags.SizingStretchSame | PyImGui.TableFlags.NoSavedSettings
        if PyImGui.begin_table("##modular_tester_kind_table", 2, flags):
            for index, kind in enumerate(sorted(counts)):
                if index % 2 == 0:
                    PyImGui.table_next_row()
                PyImGui.table_set_column_index(index % 2)
                selected = bool(_browser_path and _browser_path[0] == kind)
                label = f"{kind}  {counts[kind]}##kind_{kind}"
                if selected:
                    _draw_button_style(
                        (0.10, 0.45, 0.52, 1.0),
                        (0.12, 0.58, 0.66, 1.0),
                        (0.08, 0.36, 0.42, 1.0),
                    )
                if PyImGui.button(label, max(96.0, PyImGui.get_content_region_avail()[0]), 24):
                    _browser_path = [kind]
                    _filter_text = ""
                if selected:
                    _pop_button_style()
            PyImGui.end_table()
    PyImGui.end_child()


def _draw_filtered_recipes() -> None:
    visible = _visible_recipe_files()
    _draw_section_title("Matches", f"{len(visible)}")
    if PyImGui.begin_child("##modular_tester_matches", (0, 0), True, PyImGui.WindowFlags.HorizontalScrollbar):
        if not visible:
            PyImGui.text_colored("No matching recipes.", MUTED)
        for relative_path in visible:
            _draw_recipe_row(relative_path)
    PyImGui.end_child()


def _draw_button_browser() -> None:
    _draw_breadcrumbs()
    node = _browser_node()
    dirs = node.get("dirs", {})
    files = node.get("files", [])
    if PyImGui.begin_child("##modular_tester_recipe_browser", (0, 0), True, PyImGui.WindowFlags.HorizontalScrollbar):
        drew_any = False
        if isinstance(dirs, dict):
            for folder_name in sorted(str(name) for name in dirs):
                _draw_folder_row(folder_name)
                drew_any = True
        if isinstance(files, list):
            for relative_path in sorted(str(path) for path in files):
                _draw_recipe_row(relative_path)
                drew_any = True
        if not drew_any:
            PyImGui.text_colored("No recipes here.", MUTED)
    PyImGui.end_child()


def _draw_breadcrumbs() -> None:
    global _browser_path
    PyImGui.text_colored("Path", MUTED)
    PyImGui.same_line(0, 8)
    if PyImGui.small_button("modular_data##crumb_root"):
        _browser_path = []
    current: list[str] = []
    for depth, folder in enumerate(_browser_path):
        current.append(folder)
        PyImGui.same_line(0, 4)
        PyImGui.text_colored("/", MUTED)
        PyImGui.same_line(0, 4)
        if PyImGui.small_button(f"{folder}##crumb_{depth}_{'/'.join(current)}"):
            _browser_path = list(current)
    if _browser_path:
        PyImGui.same_line(0, 10)
        if PyImGui.small_button("Up##browser_up"):
            _go_up()


def _draw_folder_row(folder_name: str) -> None:
    global _browser_path
    label = f"> {folder_name}##folder_{_browser_label()}_{folder_name}"
    if _selectable_row(label):
        _browser_path = [*_browser_path, folder_name]
    PyImGui.text_colored(f"  {_browser_label()}/{folder_name}", MUTED)


def _draw_recipe_row(relative_path: str) -> None:
    global _selected_recipe, _preview_step_index, _start_step_index
    summary = _recipe_summaries.get(relative_path) or _recipe_summary(relative_path)
    selected = relative_path == _selected_recipe
    prefix = "* " if selected else "  "
    label = f"{prefix}{summary.title}##recipe_{relative_path}"
    if _selectable_row(label, selected):
        _selected_recipe = relative_path
        _preview_step_index = 0
        _start_step_index = 0
    PyImGui.text_colored(f"  {relative_path}  |  {summary.steps} steps", MUTED)


def _draw_section_title(title: str, meta: str = "") -> None:
    PyImGui.text_colored(title, ACCENT)
    if meta:
        PyImGui.same_line(0, 8)
        PyImGui.text_colored(meta, MUTED)


def _draw_recipe_overview() -> None:
    selected = _selected_recipe_path()
    summary = _recipe_summaries.get(selected)
    if not selected or summary is None:
        PyImGui.text_colored("Select a JSON recipe from Sources/modular_data.", MUTED)
        return

    _draw_section_title(summary.title, summary.kind)
    PyImGui.text_wrapped(selected)
    PyImGui.spacing()
    if PyImGui.begin_table("##modular_tester_metrics", 3, PyImGui.TableFlags.SizingStretchSame | PyImGui.TableFlags.NoSavedSettings):
        PyImGui.table_next_row()
        PyImGui.table_set_column_index(0)
        _draw_metric("Steps", str(summary.steps), ACCENT)
        PyImGui.table_set_column_index(1)
        _draw_metric("Anchors", str(summary.anchors), WARN if summary.anchors else MUTED)
        PyImGui.table_set_column_index(2)
        _draw_metric("Mode", "Loop" if _loop else "Single", GOOD if _loop else TEXT)
        PyImGui.end_table()
    start_label = "1"
    steps = _recipe_steps_for_display(selected)
    if steps:
        start_label = f"{_start_step_index + 1}: {_step_label(steps[min(_start_step_index, len(steps) - 1)], min(_start_step_index, len(steps) - 1))}"
    _draw_label_value("Start at", start_label, ACCENT)
    route_points = _recipe_route_points(selected, start_step_index=_start_step_index)
    _draw_label_value("Path preview", f"{len(route_points)} waypoint(s)", GOOD if route_points else MUTED)
    PyImGui.spacing()


def _draw_metric(label: str, value: str, color: tuple[float, float, float, float]) -> None:
    PyImGui.text_colored(label, MUTED)
    PyImGui.text_scaled(value, color, 1.12)


def _draw_progress_panel() -> None:
    if _runner is None:
        PyImGui.progress_bar(0.0, -1.0, 0.0, "Idle")
        return

    running = _runner_is_running()
    paused = _runner_is_paused()
    phase_current, phase_total, phase_title = _runner.get_phase_progress()
    step_current, step_total, recipe_title, step_title = _runner.get_step_progress()
    metadata = _runner.get_current_step_metadata()
    overlay = f"{step_current}/{step_total}" if step_total > 0 else _status_text()
    PyImGui.progress_bar(_progress_fraction(), -1.0, 0.0, overlay)
    PyImGui.spacing()
    run_state = "Running" if running else "Paused" if paused else "Stopped"
    _draw_label_value("Run", run_state, GOOD if running else WARN)
    if phase_total > 0:
        _draw_label_value("Phase", f"{phase_current}/{phase_total} {phase_title}")
    if recipe_title:
        _draw_label_value("Recipe", recipe_title)
    if step_total > 0:
        anchor_label = " anchor" if metadata is not None and bool(metadata.anchor) else ""
        _draw_label_value("Step", f"{step_current}/{step_total} {step_title}{anchor_label}", ACCENT)
    else:
        _draw_label_value("Step", "not started", MUTED)
    if _split_timer is not None:
        fmt_clock = _fmt_clock or (lambda secs: f"{secs:.0f}s")
        current_area = None
        try:
            current_area = _split_timer.current()
        except Exception:
            current_area = None
        if current_area is not None:
            _draw_label_value(
                "Area", f"{current_area['label']}  {fmt_clock(current_area['elapsed'])}", GOOD
            )
        try:
            _draw_label_value("Elapsed", fmt_clock(_split_timer.total()), ACCENT)
        except Exception:
            pass


def _draw_runtime_controls() -> None:
    selected = _selected_recipe_path()
    running = _runner_is_running()
    paused = _runner_is_paused()
    PyImGui.begin_disabled(not selected or running)
    if _primary_button("Run selected", 116):
        _start_selected_recipe()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not running)
    if _quiet_button("Pause", 78):
        _pause_runner()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not paused)
    if _primary_button("Resume", 82):
        _resume_runner()
    PyImGui.end_disabled()
    PyImGui.same_line(0, 6)
    PyImGui.begin_disabled(not (running or paused))
    if _danger_button("Stop", 70):
        _stop_runner()
    PyImGui.end_disabled()


def _draw_step_timeline() -> None:
    global _preview_step_index, _start_step_index
    selected = _selected_recipe_path()
    steps = _recipe_steps_for_display(selected)
    if not steps:
        PyImGui.text_colored("No selected recipe steps.", MUTED)
        return
    active_index = 0
    if _runner is not None and selected == _last_recipe:
        step_current, _step_total, _recipe_title, _step_title = _runner.get_step_progress()
        active_index = int(step_current or 0)
    if _preview_step_index >= len(steps):
        _preview_step_index = max(0, len(steps) - 1)
    if _start_step_index >= len(steps):
        _start_step_index = max(0, len(steps) - 1)
    PyImGui.text_colored("Select a step before running to start from there.", MUTED)
    if PyImGui.begin_child("##modular_tester_steps", (0, 0), True, PyImGui.WindowFlags.HorizontalScrollbar):
        for index, step in enumerate(steps):
            completed = bool(active_index and index + 1 < active_index)
            active = bool(active_index and index + 1 == active_index)
            start_step = index == _start_step_index
            selected_step = index == _preview_step_index
            row_color = GOOD if completed else ACCENT if active else TEXT
            if bool(step.get("anchor")) and not active:
                row_color = WARN
            start_prefix = "[start] " if start_step and not active else ""
            label = f"{start_prefix}{_step_label(step, index)}"
            if _selectable_row(f"{label}##step_{index}", selected_step):
                _preview_step_index = index
                if not (_runner_is_running() or _runner_is_paused()):
                    _start_step_index = index
            PyImGui.text_colored(f"  {_step_type_label(step)}", row_color if active else MUTED)
    PyImGui.end_child()


def _draw_step_detail() -> None:
    global _start_step_index
    selected = _selected_recipe_path()
    steps = _recipe_steps_for_display(selected)
    if not steps:
        PyImGui.text_colored("No step selected.", MUTED)
        return
    index = min(max(0, _preview_step_index), len(steps) - 1)
    step = steps[index]
    _draw_section_title(_step_label(step, index), f"{index + 1}/{len(steps)}")
    PyImGui.begin_disabled(_runner_is_running() or _runner_is_paused())
    if _primary_button("Start from this step", 170):
        _start_step_index = index
    PyImGui.end_disabled()
    PyImGui.spacing()
    if PyImGui.begin_table("##modular_tester_step_detail", 2, PyImGui.TableFlags.SizingStretchProp | PyImGui.TableFlags.RowBg):
        _draw_detail_row("Type", str(step.get("type") or ""))
        _draw_detail_row("Action", str(step.get("action") or step.get("mode") or ""))
        _draw_detail_row("Target", str(step.get("target") or step.get("npc") or step.get("gadget") or ""))
        _draw_detail_row("Map", str(step.get("map_id") or step.get("target_map_id") or step.get("map") or ""))
        _draw_detail_row("Points", str(_points_count(step)))
        _draw_detail_row("Anchor", "yes" if bool(step.get("anchor")) else "no")
        PyImGui.end_table()


def _draw_detail_row(label: str, value: str) -> None:
    PyImGui.table_next_row()
    PyImGui.table_set_column_index(0)
    PyImGui.text_colored(label, MUTED)
    PyImGui.table_set_column_index(1)
    PyImGui.text_wrapped(value or "-")


def _draw_splits_panel() -> None:
    """Per-area (dungeon level) split times for the active/last run."""
    if _split_timer is None:
        PyImGui.text_colored("Splits appear once a run starts (per dungeon level).", MUTED)
        return
    fmt_clock = _fmt_clock or (lambda secs: f"{secs:.0f}s")
    try:
        total = float(_split_timer.total())
    except Exception:
        total = 0.0
    _draw_label_value("Total", fmt_clock(total), ACCENT)
    PyImGui.spacing()
    try:
        rows = _split_timer.all_splits()
    except Exception:
        rows = []
    if not rows:
        PyImGui.text_colored("No area entered yet.", MUTED)
        return
    flags = PyImGui.TableFlags.SizingStretchProp | PyImGui.TableFlags.RowBg | PyImGui.TableFlags.BordersInnerV
    if PyImGui.begin_table("##modular_tester_splits", 2, flags):
        PyImGui.table_setup_column("Area", PyImGui.TableColumnFlags.WidthStretch)
        PyImGui.table_setup_column("Time", PyImGui.TableColumnFlags.WidthFixed, 96.0)
        for row in rows:
            running = bool(row.get("running"))
            PyImGui.table_next_row()
            PyImGui.table_set_column_index(0)
            prefix = "> " if running else "  "
            PyImGui.text_colored(prefix + str(row.get("label") or "?"), GOOD if running else TEXT)
            PyImGui.table_set_column_index(1)
            duration = fmt_clock(float(row.get("duration") or 0.0))
            PyImGui.text_colored(duration, WARN if running else MUTED)
        PyImGui.end_table()
    PyImGui.spacing()
    PyImGui.text_colored("Cross-run: python -m ecto_bot.splits", MUTED)


def _draw_right_panel() -> None:
    _draw_recipe_overview()
    _draw_runtime_controls()
    PyImGui.spacing()
    _draw_progress_panel()
    if _status:
        PyImGui.spacing()
        PyImGui.text_colored(_status, _status_color())
    PyImGui.separator()
    if PyImGui.begin_tab_bar("##modular_tester_tabs", PyImGui.TabBarFlags.NoFlag):
        if PyImGui.begin_tab_item("Timeline"):
            _draw_step_timeline()
            PyImGui.end_tab_item()
        if PyImGui.begin_tab_item("Step Detail"):
            _draw_step_detail()
            PyImGui.end_tab_item()
        if PyImGui.begin_tab_item("Splits"):
            _draw_splits_panel()
            PyImGui.end_tab_item()
        PyImGui.end_tab_bar()


def _draw_main_layout() -> None:
    flags = PyImGui.TableFlags.Resizable | PyImGui.TableFlags.SizingStretchProp | PyImGui.TableFlags.BordersInnerV
    if PyImGui.begin_table("##modular_tester_layout", 2, flags, 0.0, 0.0):
        PyImGui.table_setup_column("##recipes", PyImGui.TableColumnFlags.WidthFixed, 320.0)
        PyImGui.table_setup_column("##runner", PyImGui.TableColumnFlags.WidthStretch)
        PyImGui.table_next_row()
        PyImGui.table_set_column_index(0)
        if PyImGui.begin_child("##modular_tester_left", (0, 0), True, PyImGui.WindowFlags.NoFlag):
            _draw_recipe_picker()
        PyImGui.end_child()
        PyImGui.table_set_column_index(1)
        if PyImGui.begin_child("##modular_tester_right", (0, 0), True, PyImGui.WindowFlags.NoFlag):
            _draw_right_panel()
        PyImGui.end_child()
        PyImGui.end_table()
    else:
        _draw_recipe_picker()
        PyImGui.separator()
        _draw_right_panel()


def _main_impl() -> None:
    global _state_log_prev_running
    _install_console_tee()
    _dialog_log_sample()
    _quest_log_sample()
    _position_log_sample()
    _inventory_log_sample()
    _loot_ground_snapshot()
    _party_perf_sample()
    running_now = _runner is not None and _runner.is_running()
    if running_now:
        try:
            _runner.update()
        except Exception as exc:
            import traceback as _traceback
            _state_log_event("error", err=str(exc), err_type=type(exc).__name__, tb=_traceback.format_exc())
            _splits_close("exception")
            _state_log_close("exception")
            _telemetry_close("exception")
            _state_log_prev_running = False
            raise
        _state_log_sample()
        _telemetry_sample()
        _splits_sample()
    elif _state_log_prev_running:
        reason, fail_step = _planner_outcome()
        _splits_close(reason, fail_step=fail_step)
        _state_log_close(reason, fail_step=fail_step)
        _telemetry_close(reason, fail_step=fail_step)
        # Flush leftover queued Move/Interact actions so they don't stutter after
        # natural completion. The manual-Stop path calls this via _stop_runner();
        # the natural-finish path bypassed it, leaving stale queues that the
        # Environment Upkeeper drains every frame and cause visible stuttering when
        # the next run starts. loop_to_step never reaches here (runner restarts
        # internally and never transitions running→stopped at the widget level).
        _hard_stop_player()
    _state_log_prev_running = running_now
    # Post-stop trace: sample every frame for ~15s regardless of runner state.
    if _poststop_active:
        _poststop_sample()

    # Watchdog resume hook: check once per frame; no-op when no resume.json exists
    # or when a run is already active. Fully guarded inside the function.
    _maybe_resume_from_watchdog()

    PyImGui.set_next_window_size((880, 640), PyImGui.ImGuiCond.FirstUseEver)
    PyImGui.set_next_window_bg_alpha(1.0)
    theme_colors = _push_tester_theme()
    if not PyImGui.begin(MODULE_NAME):
        PyImGui.end()
        PyImGui.pop_style_color(theme_colors)
        return
    _draw_top_bar()
    _draw_main_layout()
    PyImGui.end()
    _draw_move_path_overlay()
    PyImGui.pop_style_color(theme_colors)


def main() -> None:
    guarded_widget_main(MODULE_NAME, _main_impl, get_bot=lambda: _runner)


def tooltip() -> None:
    PyImGui.set_next_window_size((430, 0))
    PyImGui.begin_tooltip()
    PyImGui.text(MODULE_NAME)
    PyImGui.separator()
    PyImGui.text_wrapped("Run one canonical modular JSON recipe through the BT compiler.")
    PyImGui.text_wrapped("Use this for checking a newly recorded bot before adding it to a campaign.")
    PyImGui.end_tooltip()


if __name__ == "__main__":
    main()
