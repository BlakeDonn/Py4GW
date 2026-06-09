"""Frostmaw Autostart — external-watchdog resume hook (in-game side).

Companion to scripts/frostmaw_watchdog. Enable this widget ONCE (its enabled state
persists in WidgetManager.ini across re-injections). Each frame it:
  1. ticks its hosted BTRecipeRunner and writes the *_ModularTester_*.jsonl state log
     the watchdog monitors (same schema/filename token as the Modular Tester logger);
  2. watches resume.json (written by the watchdog) and, on a new run_id, (re)starts the
     recipe at the requested 1-based step, writes started.json as an ack, and deletes
     resume.json. Idempotent: a given run_id starts exactly once.

This makes recovery hands-free — after a relaunch + re-inject, the freshly loaded widget
sees resume.json and starts the lap; mid-session it restarts a stopped run in place.

PULL-REVERTIBLE (lives in the gitignored fork). Reapply from notes/py4gw/frostmaw-watchdog.md
after `git -C fresh pull`. WATCHDOG_DIR must equal frostmaw_watchdog.config.WATCHDOG_DIR.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

import PyImGui

from Py4GWCoreLib import Agent
from Py4GWCoreLib import Console
from Py4GWCoreLib import ConsoleLog
from Py4GWCoreLib import Map
from Py4GWCoreLib import Party
from Py4GWCoreLib import Player
from Py4GWCoreLib.modular import BTRecipeRunner
from Py4GWCoreLib.modular import RecipeSpec
from Py4GWCoreLib.modular.paths import modular_logs_root
from Py4GWCoreLib.modular.widget_runtime import guarded_widget_main

MODULE_NAME = "Frostmaw Autostart"
MODULE_ICON = "Textures/Module_Icons/Route Planner.png"
MODULE_TAGS = ["Automation", "modular_bot", "watchdog"]

# Must match frostmaw_watchdog.config.WATCHDOG_DIR (umbrella repo, gitignored).
WATCHDOG_DIR = r"C:\Users\17274\code\py4gw\notes\ecto-bot\watchdog"
RESUME_PATH = os.path.join(WATCHDOG_DIR, "resume.json")
STARTED_PATH = os.path.join(WATCHDOG_DIR, "started.json")

# --- runner + state-log module state ---
_runner: Optional[BTRecipeRunner] = None
_last_run_id: str = ""
_status = "idle"
_prev_running = False

_state_log_fh = None
_state_log_last = 0.0
_state_log_interval = 0.5
_state_log_prev_dead = False
_state_log_prev_heroes = ""


def _debug(message: str) -> None:
    try:
        ConsoleLog(MODULE_NAME, message, Console.MessageType.Info)
    except Exception:
        pass


# --- console tee: mirror Console.Log to console_log.jsonl so the watchdog can read
# "Planner tree failed" / "Movement timed out" in autonomous mode (when only this widget
# runs). Coordinated with the Modular Tester tee via the SAME sentinel on Console, so the
# patch is installed at most once regardless of which widget loads first.
_CONSOLE_TEE_SENTINEL = "_py4gw_console_tee_original"
_console_tee_installed = False


def _console_tee_write(sender, message, message_type) -> None:
    try:
        rec = {
            "t": time.strftime("%H:%M:%S"),
            "sender": str(sender),
            "message": str(message),
            "type": getattr(message_type, "name", None) or str(message_type),
        }
        path = os.path.join(modular_logs_root(), "console_log.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except Exception:
                pass
    except Exception:
        pass


def _install_console_tee() -> None:
    global _console_tee_installed
    if _console_tee_installed:
        return
    try:
        original = getattr(Console, "Log", None)
        if not callable(original):
            return
        if getattr(Console, _CONSOLE_TEE_SENTINEL, None) is not None:
            _console_tee_installed = True   # already installed (e.g. by Modular Tester)
            return

        def _tee_log(sender, message, message_type=None, *args, **kwargs):
            _console_tee_write(sender, message, message_type)
            return original(sender, message, message_type, *args, **kwargs)

        try:
            setattr(Console, _CONSOLE_TEE_SENTINEL, original)
            setattr(Console, "Log", _tee_log)
        except Exception:
            return
        _console_tee_installed = True
    except Exception:
        pass


# --- state log (schema must match the watchdog's analyzer) -------------------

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
        # Reuse the "ModularTester" token so the watchdog + watch_modular.ps1 find it.
        path = os.path.join(root, time.strftime("%Y%m%d_%H%M%S") + "_ModularTester_" + safe + ".jsonl")
        _state_log_fh = open(path, "a", encoding="utf-8")
    except Exception:
        _state_log_fh = None
        return
    _state_log_event("start", recipe=recipe)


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


def _state_log_sample() -> None:
    global _state_log_last, _state_log_prev_dead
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


def _state_log_close(reason: str = "") -> None:
    global _state_log_fh
    if _state_log_fh is None:
        return
    if reason:
        try:
            _state_log_event("stop", reason=reason)
        except Exception:
            pass
    try:
        _state_log_fh.close()
    except Exception:
        pass
    _state_log_fh = None


# --- resume handshake --------------------------------------------------------

def _spec_from_recipe(relative_path: str) -> RecipeSpec:
    rel = Path(relative_path)
    if len(rel.parts) < 2:
        raise ValueError("Recipe must be inside a modular_data subfolder (e.g. dungeons/...).")
    kind = rel.parts[0]
    key = Path(*rel.parts[1:]).with_suffix("").as_posix()
    title = rel.stem.replace("_", " ").title()
    return RecipeSpec(kind=kind, key=key, title=title)


def _read_resume() -> Optional[dict]:
    try:
        with open(RESUME_PATH, encoding="utf-8-sig") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _ack_started(run_id: str, start_step: int) -> None:
    try:
        os.makedirs(WATCHDOG_DIR, exist_ok=True)
        tmp = STARTED_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"run_id": run_id, "start_step": start_step, "ts": time.time()}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STARTED_PATH)
    except OSError:
        pass


def _consume_resume() -> None:
    try:
        os.remove(RESUME_PATH)
    except OSError:
        pass


def _maybe_start_from_resume() -> None:
    global _runner, _last_run_id, _status
    req = _read_resume()
    if not req:
        return
    run_id = str(req.get("run_id", ""))
    if not run_id or run_id == _last_run_id:
        return  # already handled this request

    # Wait until we're actually in-game before starting — after a relaunch the map loads
    # asynchronously, and the adaptive step below needs the real current map.
    try:
        cur_map = int(Map.GetMapID() or 0)
        in_game = cur_map > 0 and int(Player.GetAgentID() or 0) > 0
    except Exception:
        cur_map, in_game = 0, False
    if not in_game:
        return  # not loaded yet; retry next frame, leave resume.json in place

    recipe = str(req.get("recipe", ""))
    nominal_step = int(req.get("start_step", 1))
    loop = bool(req.get("loop", True))
    # Adaptive "continue" resume: if GW dropped us back inside a dungeon (heroes intact),
    # resume at that level's entry step instead of the nominal step-1 re-lap. Mirrors
    # frostmaw_watchdog.recipe.adaptive_start_step.
    adaptive = bool(req.get("adaptive", False))
    dungeon_steps = req.get("dungeon_steps") or {}
    start_step = nominal_step
    if adaptive and str(cur_map) in dungeon_steps:
        start_step = int(dungeon_steps[str(cur_map)])

    try:
        spec = _spec_from_recipe(recipe)
    except Exception as exc:
        _status = f"bad resume recipe: {exc}"
        _last_run_id = run_id          # don't retry a malformed request every frame
        _consume_resume()
        return

    # Replace any existing run (watchdog asked for a fresh (re)start).
    if _runner is not None and (_runner.is_running() or _runner.is_paused()):
        try:
            _runner.stop()
        except Exception:
            pass
        _state_log_close("watchdog_restart")

    try:
        runner = BTRecipeRunner(
            name=f"Frostmaw Autostart: {recipe}",
            specs=[spec],
            start_step_index=max(0, start_step - 1),   # resume.json is 1-based
            loop=loop,
            debug_hook=_debug,
        )
        runner.start()
        _runner = runner
        _state_log_open(recipe)
        _last_run_id = run_id
        adaptive_note = " [adaptive: in-dungeon continue]" if start_step != nominal_step else ""
        _status = f"started {recipe} @ step {start_step} (map {cur_map}, loop={loop}){adaptive_note}"
        _debug(_status)
    except Exception as exc:
        _runner = None
        _status = f"start failed: {exc}"
        _last_run_id = run_id          # avoid hot-looping a failing start; watchdog escalates
    finally:
        _ack_started(run_id, start_step)
        _consume_resume()


# --- per-frame ---------------------------------------------------------------

def _impl() -> None:
    global _prev_running
    _install_console_tee()
    running_now = _runner is not None and _runner.is_running()
    if running_now:
        try:
            _runner.update()
        except Exception as exc:
            import traceback as _tb
            _state_log_event("error", err=str(exc), err_type=type(exc).__name__, tb=_tb.format_exc())
            _state_log_close("exception")
            _prev_running = False
            raise
        _state_log_sample()
    elif _prev_running:
        _state_log_close("finished")
    _prev_running = _runner is not None and _runner.is_running()

    # Only look for a new resume request when nothing is actively running.
    if not (_runner is not None and (_runner.is_running() or _runner.is_paused())):
        _maybe_start_from_resume()

    _draw_status()


def _draw_status() -> None:
    PyImGui.set_next_window_size((360, 0), PyImGui.ImGuiCond.FirstUseEver)
    if not PyImGui.begin(MODULE_NAME):
        PyImGui.end()
        return
    running = _runner is not None and _runner.is_running()
    PyImGui.text(f"runner: {'RUNNING' if running else 'idle'}")
    if _runner is not None:
        try:
            cur, total, _rt, step_title = _runner.get_step_progress()
            PyImGui.text(f"step {cur}/{total}: {step_title}")
        except Exception:
            pass
    PyImGui.text(f"run_id: {_last_run_id or '-'}")
    PyImGui.text_wrapped(f"status: {_status}")
    PyImGui.separator()
    PyImGui.text_wrapped(f"watching: {RESUME_PATH}")
    PyImGui.end()


def main() -> None:
    guarded_widget_main(MODULE_NAME, _impl, get_bot=lambda: _runner)


def tooltip() -> None:
    PyImGui.begin_tooltip()
    PyImGui.text(MODULE_NAME)
    PyImGui.separator()
    PyImGui.text_wrapped("Resume hook for the external Frostmaw recovery watchdog. "
                         "Keep enabled for hands-free autonomous farming.")
    PyImGui.end_tooltip()


if __name__ == "__main__":
    main()
