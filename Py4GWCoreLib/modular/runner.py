"""BottingTree-backed runner wrapper for modular JSON recipe groups."""
from __future__ import annotations

import json
import os
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from typing import Sequence

from Py4GWCoreLib.BottingTree import BottingTree
from Py4GWCoreLib.py4gwcorelib_src.BehaviorTree import BehaviorTree

from .json_bt_compiler import MODULAR_JUMP_REQUEST_KEY
from .json_bt_compiler import CompiledRecipeStep
from .json_bt_compiler import RecipeStepMetadata
from .json_bt_compiler import compile_recipe_step_to_bt
from .json_bt_compiler import compile_recipe_steps_to_bt
from .json_bt_compiler import load_recipe


# Distance (gwinches) a shrine-res teleport must exceed to count as a real
# revive teleport. Mirrors PartyWipeRecoveryService's threshold
# (Range.Spellcast.value == 1248.0 in enums_src/GameData_enums.py) so the two
# services agree on what "teleported far on revive" means.
_DEATH_RESYNC_TELEPORT_DIST = 1248.0

_DEATH_RESYNC_LOG_PATH = os.path.join(
    "C:\\", "Users", "17274", "code", "py4gw", "fresh", "Logs", "modular_bot", "death_resync.jsonl"
)

_STUCK_RETREAT_LOG_PATH = os.path.join(
    "C:\\", "Users", "17274", "code", "py4gw", "fresh", "Logs", "modular_bot", "stuck_retreat.jsonl"
)

_RES_WAIT_LOG_PATH = os.path.join(
    "C:\\", "Users", "17274", "code", "py4gw", "fresh", "Logs", "modular_bot", "res_wait.jsonl"
)

_DEAD_TARGET_CLEAR_LOG_PATH = os.path.join(
    "C:\\", "Users", "17274", "code", "py4gw", "fresh", "Logs", "modular_bot", "dead_target_clear.jsonl"
)

# Default time (ms) the route is held while a party member stays dead before
# this service gives up the episode and lets the route advance again — keeps a
# permanently-unressable death (e.g. nothing alive to res) from freezing the
# run forever.
_RES_WAIT_DEFAULT_TIMEOUT_MS = 30000

# How long the player must stay dead (ms) before the stuck-retreat failsafe
# flags the heroes back to a safe spot. Gives a transient death time to res on
# its own before we yank the party out of combat.
_STUCK_RETREAT_DEFAULT_DELAY_MS = 15000


def _death_resync_log(event: str, **fields: object) -> None:
    """Append one always-on JSON event line to death_resync.jsonl.

    Fully guarded: a logging fault must never break the BT tick. Flushes every
    line so a hard GW.exe crash still leaves the last transition on disk.
    """
    try:
        record = {"t": time.strftime("%H:%M:%S"), "event": str(event)}
        record.update(fields)
        os.makedirs(os.path.dirname(_DEATH_RESYNC_LOG_PATH), exist_ok=True)
        with open(_DEATH_RESYNC_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
    except Exception:
        pass


def _stuck_retreat_log(event: str, **fields: object) -> None:
    """Append one always-on JSON event line to stuck_retreat.jsonl.

    Mirrors ``_death_resync_log``: fully guarded so a logging fault never breaks
    the BT tick, and flushes every line so a hard GW.exe crash still leaves the
    last transition on disk.
    """
    try:
        record = {"t": time.strftime("%H:%M:%S"), "event": str(event)}
        record.update(fields)
        os.makedirs(os.path.dirname(_STUCK_RETREAT_LOG_PATH), exist_ok=True)
        with open(_STUCK_RETREAT_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
    except Exception:
        pass


def _res_wait_log(event: str, **fields: object) -> None:
    """Append one always-on JSON event line to res_wait.jsonl.

    Mirrors ``_death_resync_log``/``_stuck_retreat_log``: fully guarded so a
    logging fault never breaks the BT tick, and flushes every line so a hard
    GW.exe crash still leaves the last transition on disk.
    """
    try:
        record = {"t": time.strftime("%H:%M:%S"), "event": str(event)}
        record.update(fields)
        os.makedirs(os.path.dirname(_RES_WAIT_LOG_PATH), exist_ok=True)
        with open(_RES_WAIT_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
    except Exception:
        pass


def _dead_target_clear_log(event: str, **fields: object) -> None:
    """Append one always-on JSON event line to dead_target_clear.jsonl.

    Mirrors ``_death_resync_log``/``_stuck_retreat_log``/``_res_wait_log``:
    fully guarded so a logging fault never breaks the BT tick, and flushes every
    line so a hard GW.exe crash still leaves the last transition on disk.
    """
    try:
        record = {"t": time.strftime("%H:%M:%S"), "event": str(event)}
        record.update(fields)
        os.makedirs(os.path.dirname(_DEAD_TARGET_CLEAR_LOG_PATH), exist_ok=True)
        with open(_DEAD_TARGET_CLEAR_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
    except Exception:
        pass


# --- res_rescue service (Frozen-Soil hero-res stall recovery) ----------------
# Pure decision core lives in the umbrella scripts/ecto_bot (res_rescue.py +
# frozen_soil.py, unit-tested offline); this file holds only the thin live
# adapter + logger. Fork patch -- ledger in notes/py4gw/fork-patches.md.
_RES_RESCUE_LOG_PATH = os.path.join(
    "C:\\", "Users", "17274", "code", "py4gw", "fresh", "Logs", "modular_bot", "res_rescue.jsonl"
)

# Resurrection skill ids (mirrors HeroAI/resurrection_scroll.py _RES_SKILLS) --
# used by the OFF-by-default cheap force-res path to find a hero's res slot.
_RES_SKILL_SLOT_IDS = frozenset({2, 52, 58, 247, 509, 878, 894, 1180, 1264, 1778})


def _res_rescue_log(event: str, **fields: object) -> None:
    """Append one always-on JSON event line to res_rescue.jsonl.

    Mirrors the sibling service loggers (guarded; flush every line so a hard
    GW.exe crash keeps the last transition). Carries an ``account`` field so two
    parallel clients don't interleave into one impossible stream (the logging
    gap the rescue note called out).
    """
    try:
        # Derive from modular_logs_root() so the line lands in the ACTIVE run's
        # log dir (machine-independent + where the dashboard/logview ingests),
        # falling back to the literal path if the import is unavailable.
        try:
            from .paths import modular_logs_root

            log_dir = modular_logs_root()
        except Exception:
            log_dir = os.path.dirname(_RES_RESCUE_LOG_PATH)
        path = os.path.join(log_dir, "res_rescue.jsonl")
        record = {"t": time.strftime("%H:%M:%S"), "event": str(event)}
        record.update(fields)
        os.makedirs(log_dir, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
    except Exception:
        pass


def _ensure_scripts_on_path() -> None:
    """Put the umbrella scripts/ dir on sys.path so the pure ecto_bot.* rescue
    core imports from this fork file. Guarded + idempotent; mirrors the Modular
    Tester widget's insert with the same hardcoded fallback."""
    import sys

    candidate = os.path.normpath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts")
    )
    if not os.path.isdir(candidate):
        candidate = r"C:\Users\17274\code\py4gw\scripts"
    if os.path.isdir(candidate) and candidate not in sys.path:
        sys.path.insert(0, candidate)


def _safe_account_email() -> str:
    try:
        from Py4GWCoreLib.Player import Player

        return str(Player.GetAccountEmail() or "")
    except Exception:
        return ""


def _hero_slot_skill_id(bar: object, slot: int) -> int:
    """Best-effort skill-id extraction from a hero skillbar entry (dict/obj/int).
    The cheap force-res path is OFF by default; this stays defensive so an
    unexpected skillbar shape no-ops instead of raising."""
    try:
        entry = bar[slot - 1]  # type: ignore[index]
    except Exception:
        return 0
    if isinstance(entry, dict):
        for key in ("id", "skill_id", "Id", "SkillID", "skill"):
            value = entry.get(key)
            if isinstance(value, int) and value:
                return int(value)
        return 0
    for key in ("id", "skill_id", "Id"):
        value = getattr(entry, key, None)
        if isinstance(value, int) and value:
            return int(value)
    try:
        return int(entry)  # type: ignore[arg-type]
    except Exception:
        return 0


@dataclass(frozen=True)
class RecipeSpec:
    kind: str
    key: str
    title: str


@dataclass(frozen=True)
class RecipePhaseView:
    name: str


@dataclass(frozen=True)
class CompiledRecipe:
    spec: RecipeSpec
    steps: tuple[CompiledRecipeStep, ...]


@dataclass(frozen=True)
class RuntimeStepView:
    planner_step_name: str
    spec: RecipeSpec
    phase_index: int
    recipe_title: str
    step_index: int
    step_total: int
    metadata: RecipeStepMetadata
    compiled_step: CompiledRecipeStep


class BTRecipeRunner:
    def __init__(
        self,
        name: str,
        specs: Sequence[RecipeSpec],
        *,
        start_index: int = 0,
        start_step_index: int = 0,
        loop: bool = False,
        debug_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.name = str(name)
        self._specs = list(specs)
        self._start_index = max(0, min(int(start_index), max(0, len(self._specs) - 1)))
        self._start_step_index = max(0, int(start_step_index))
        self._loop = bool(loop)
        self._debug_hook = debug_hook
        self._last_state: BehaviorTree.NodeState | None = None
        self._last_debug_phase_index: int | None = None
        self._last_debug_step_index: int | None = None
        self._last_debug_state: str | None = None
        self._last_active_step_name = ""
        self._phases = [
            RecipePhaseView(name=f"{index + 1:02d}. {spec.kind.title()}: {spec.title}")
            for index, spec in enumerate(self._specs)
        ]
        # GATED, default OFF: when the recipe sets options.loop_to_step to a step
        # name, the runner restarts the planner from that step each time the
        # planner finishes (instead of stopping), so the recipe repeats forever.
        # Read BEFORE _build_runtime_steps: when set, the step list must stay FULL
        # (not truncated to a resume point) so the loop target survives a mid-lap
        # resume (live-hit 2026-06-10 13:33). Guarded; empty leaves the
        # finish-and-stop behavior unchanged.
        self._loop_to_step = self._read_loop_to_step_option()
        self._recipes = self._compile_recipes()
        self._runtime_steps = self._build_runtime_steps()
        self._step_by_name = {step.planner_step_name: step for step in self._runtime_steps}
        # GATED, default OFF: options.account_isolation == true gives this account its own
        # shared-memory IsolationGroupID (party-synced; heroes inherit the owner's group),
        # so two accounts running independent modular recipes stop cross-talking (whiteboard
        # intents, HeroAI skill leases, multibox-flagged steps are all group-filtered).
        # Absent/false keeps the historical hardcoded isolation_enabled=False (group 0 =
        # global pool, required when this account multiboxes WITH other accounts).
        self._botting_tree = BottingTree(
            bot_name=self.name,
            pause_on_combat=False,
            isolation_enabled=self._read_account_isolation_option(),
        )
        # GATED, default OFF: when the recipe sets
        # options.pause_timeouts_in_combat == true, the Move + WaitForMapLoad
        # nodes pause their timeout budget while the player can't move (combat,
        # knockdown, or dead). Read once here from the raw recipe; absent/false
        # leaves every node byte-for-byte unchanged. Guarded so a malformed
        # options block can never break the runner.
        self._pause_timeouts_in_combat = self._read_pause_timeouts_option()
        # GATED, default OFF: when the recipe sets options.move_timeout_retries > 0,
        # the Move timeout watcher grants up to that many fresh timeout budgets per
        # waypoint before hard-failing. Default 0 leaves every Move node byte-for-byte
        # unchanged. Guarded so a malformed options block can never break the runner.
        self._move_timeout_retries = self._read_move_timeout_retries_option()
        # GATED, default OFF: when the recipe sets options.stuck_restart_ms > 0, the Move
        # node restarts the active planner step after that long with no net displacement
        # (player held inside a options.stuck_restart_dist box, default 150u), capped per
        # step. Catches crawl/jitter wedges the per-waypoint timeout misses. Default 0
        # leaves Move nodes byte-for-byte unchanged. Guarded.
        self._stuck_restart_ms, self._stuck_restart_dist = self._read_stuck_restart_option()
        # (loop_to_step is read earlier, before _build_runtime_steps.)
        # GATED, default OFF: when the recipe sets options.resurrection_scroll == true,
        # the HeroAI headless tree enables automatic use of Scrolls of Resurrection
        # on dead party members. Absent/false leaves the setting unchanged.
        # Guarded so a malformed options block can never break the runner.
        if self._read_resurrection_scroll_option():
            self._botting_tree.headless_heroai.SetResurrectionScrollEnabled(True)
        # Plain recipe step name -> full planner step name (e.g. "Branch Start"
        # -> "01.005 Branch Start"). Lets quest_gate / loop_to_step reference a
        # step by its bare ``name`` instead of the index-prefixed planner name.
        # First occurrence wins if two steps share a title.
        self._planner_name_by_title: dict[str, str] = {}
        for _step in self._runtime_steps:
            _title = str(_step.metadata.title)
            if _title and _title not in self._planner_name_by_title:
                self._planner_name_by_title[_title] = _step.planner_step_name
        self._install_planner_steps(reset=True)
        self._install_optional_services()
        self._apply_runtime_blackboard()
        self._debug(
            f"Initialized runner specs={len(self._specs)} compiled={len(self._recipes)} "
            f"runtime_steps={len(self._runtime_steps)} "
            f"start_index={self._start_index + 1 if self._specs else 0}/{len(self._specs)} "
            f"start_step_index={self._start_step_index + 1 if self._start_step_index else 1} loop={self._loop}."
        )

    def _read_pause_timeouts_option(self) -> bool:
        """Read the GATED ``options.pause_timeouts_in_combat`` flag from the recipe.

        Default OFF: returns False if there are no specs, the recipe can't be
        loaded, there is no ``options`` block, or the key is absent/false. Fully
        guarded — a fault here must never break runner construction, and the
        result simply leaves the timeout nodes in their unchanged default path.
        """
        try:
            if not self._specs:
                return False
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            options = recipe.get("options") if isinstance(recipe, dict) else None
            if not isinstance(options, dict):
                return False
            return bool(options.get("pause_timeouts_in_combat", False))
        except Exception as exc:
            self._debug(f"pause_timeouts_in_combat read skipped: {type(exc).__name__}: {exc}")
            return False

    def _read_move_timeout_retries_option(self) -> int:
        """Read the GATED ``options.move_timeout_retries`` count from the recipe.

        Default OFF: returns 0 if there are no specs, the recipe can't be
        loaded, there is no ``options`` block, or the key is absent/zero. Fully
        guarded — a fault here must never break runner construction, and 0
        leaves every Move timeout node in its unchanged hard-fail path. Negative
        values are clamped to 0.
        """
        try:
            if not self._specs:
                return 0
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            options = recipe.get("options") if isinstance(recipe, dict) else None
            if not isinstance(options, dict):
                return 0
            value = options.get("move_timeout_retries", 0)
            try:
                result = int(value or 0)
            except Exception:
                return 0
            return max(0, result)
        except Exception as exc:
            self._debug(f"move_timeout_retries read skipped: {type(exc).__name__}: {exc}")
            return 0

    def _read_account_isolation_option(self) -> bool:
        """Read the GATED ``options.account_isolation`` flag from the recipe.

        Default OFF: returns False (the historical hardcoded value) if there are no
        specs, the recipe can't be loaded, there is no ``options`` block, or the key is
        absent/false. True opts this account into its own shared-memory isolation group
        so an independently-scripted second account can't cross-talk with it. Fully
        guarded — a fault here must never break runner construction.
        """
        try:
            if not self._specs:
                return False
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            options = recipe.get("options") if isinstance(recipe, dict) else None
            if not isinstance(options, dict):
                return False
            return bool(options.get("account_isolation", False))
        except Exception as exc:
            self._debug(f"account_isolation read skipped: {type(exc).__name__}: {exc}")
            return False

    def _read_stuck_restart_option(self) -> tuple[int, float]:
        """Read the GATED ``options.stuck_restart_ms`` (+ optional ``stuck_restart_dist``).

        Default OFF: returns ``(0, 150.0)`` if there are no specs, the recipe can't be
        loaded, there is no ``options`` block, or the key is absent/zero — leaving Move
        nodes in their unchanged path. ``stuck_restart_ms`` is the no-net-progress window
        (ms); a move held inside a ``stuck_restart_dist``-unit box that long restarts the
        active planner step. Fully guarded; negative ms clamps to 0, non-positive dist
        falls back to the 150u default.
        """
        default_dist = 150.0
        try:
            if not self._specs:
                return 0, default_dist
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            options = recipe.get("options") if isinstance(recipe, dict) else None
            if not isinstance(options, dict):
                return 0, default_dist
            try:
                ms = max(0, int(options.get("stuck_restart_ms", 0) or 0))
            except Exception:
                ms = 0
            try:
                dist = float(options.get("stuck_restart_dist", default_dist) or default_dist)
            except Exception:
                dist = default_dist
            if dist <= 0:
                dist = default_dist
            return ms, dist
        except Exception as exc:
            self._debug(f"stuck_restart read skipped: {type(exc).__name__}: {exc}")
            return 0, default_dist

    def _read_loop_to_step_option(self) -> str:
        """Read the GATED ``options.loop_to_step`` step name from the recipe.

        Default OFF: returns ``""`` if there are no specs, the recipe can't be
        loaded, there is no ``options`` block, or the key is absent/blank. A
        non-empty result is the PLAIN step name the planner restarts from each
        time it finishes. Fully guarded — a fault here must never break runner
        construction, and an empty result simply leaves the finish-and-stop
        behavior unchanged.
        """
        try:
            if not self._specs:
                return ""
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            options = recipe.get("options") if isinstance(recipe, dict) else None
            if not isinstance(options, dict):
                return ""
            value = options.get("loop_to_step")
            return str(value).strip() if value is not None else ""
        except Exception as exc:
            self._debug(f"loop_to_step read skipped: {type(exc).__name__}: {exc}")
            return ""

    def _read_resurrection_scroll_option(self) -> bool:
        """Read the GATED ``options.resurrection_scroll`` flag from the recipe.

        Default OFF: returns False if there are no specs, the recipe can't be
        loaded, there is no ``options`` block, or the key is absent/false. Fully
        guarded — a fault here must never break runner construction.
        """
        try:
            if not self._specs:
                return False
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            options = recipe.get("options") if isinstance(recipe, dict) else None
            if not isinstance(options, dict):
                return False
            return bool(options.get("resurrection_scroll", False))
        except Exception as exc:
            self._debug(f"resurrection_scroll read skipped: {type(exc).__name__}: {exc}")
            return False

    def _resolve_planner_step_name(self, requested: str) -> str | None:
        """Resolve a jump target to a full planner step name, or None.

        Accepts either a PLAIN recipe step name (its ``name`` field, e.g.
        ``"Branch Start"``) or an already-prefixed planner name (e.g.
        ``"01.005 Branch Start"``). Returns the matching planner step name, or
        None if it matches no step. Fully guarded.
        """
        try:
            name = str(requested or "").strip()
            if not name:
                return None
            if name in self._step_by_name:
                return name
            return self._planner_name_by_title.get(name)
        except Exception:
            return None

    def _process_modular_jump_request(self) -> None:
        """Resolve and fire a ``quest_gate`` jump request, if one was set.

        A ``quest_gate`` step writes a PLAIN target step name onto the shared
        blackboard under ``MODULAR_JUMP_REQUEST_KEY``. Here (after the tick) we
        consume it, resolve it to a full planner step name, and hand it to the
        existing named-step restart (forward or back). Unresolvable / blank
        requests are dropped. Fully guarded so a fault can never break the run.
        """
        try:
            requested = str(
                self._botting_tree.GetBlackboardValue(MODULAR_JUMP_REQUEST_KEY, "") or ""
            )
            if not requested:
                return
            self._botting_tree.ClearBlackboardValue(MODULAR_JUMP_REQUEST_KEY)
            resolved = self._resolve_planner_step_name(requested)
            if not resolved:
                self._debug(
                    f"quest_gate jump target {requested!r} matched no step; ignored."
                )
                return
            self._debug(f"quest_gate jump to {resolved!r} (from {requested!r}).")
            self._botting_tree.RestartFromNamedPlannerStep(resolved, auto_start=True)
            self._apply_runtime_blackboard()
        except Exception as exc:
            self._debug(f"quest_gate jump skipped: {type(exc).__name__}: {exc}")

    def _maybe_loop_to_step(self) -> bool:
        """Restart the planner from ``loop_to_step`` when it has just finished.

        Returns True if a loop restart was fired. OFF by default: with no
        ``options.loop_to_step`` set this is a no-op and the planner stays
        stopped (unchanged finish behavior). Only fires on a clean
        completion (``PLANNER: Completed``), never on a failure. Fully guarded.
        """
        try:
            if not self._loop_to_step:
                return False
            if self._botting_tree.IsStarted():
                return False
            status = str(self._botting_tree.GetBlackboardValue("PLANNER_STATUS", "") or "")
            if status != "PLANNER: Completed":
                return False
            resolved = self._resolve_planner_step_name(self._loop_to_step)
            if not resolved:
                self._debug(
                    f"loop_to_step target {self._loop_to_step!r} matched no step; not looping."
                )
                return False
            self._debug(f"loop_to_step: restarting planner from {resolved!r}.")
            self._botting_tree.RestartFromNamedPlannerStep(resolved, auto_start=True)
            self._apply_runtime_blackboard()
            return True
        except Exception as exc:
            self._debug(f"loop_to_step skipped: {type(exc).__name__}: {exc}")
            return False

    def _apply_runtime_blackboard(self) -> None:
        """Publish runtime option flags onto the shared BottingTree blackboard.

        Called after every blackboard clear (construction, reset, and start) so
        the GATED ``pause_timeouts_in_combat`` flag is always present for the
        Move + WaitForMapLoad nodes, which read it fresh each frame. Guarded so a
        fault can never break the runner lifecycle. With the flag OFF this writes
        a harmless ``False`` (the nodes' default-path value), so behavior is
        unchanged.
        """
        try:
            self._botting_tree.SetBlackboardValue(
                "pause_timeouts_in_combat", bool(self._pause_timeouts_in_combat)
            )
        except Exception as exc:
            self._debug(f"pause_timeouts_in_combat apply skipped: {type(exc).__name__}: {exc}")
        try:
            self._botting_tree.SetBlackboardValue(
                "move_timeout_retries", int(self._move_timeout_retries)
            )
        except Exception as exc:
            self._debug(f"move_timeout_retries apply skipped: {type(exc).__name__}: {exc}")
        try:
            self._botting_tree.SetBlackboardValue(
                "stuck_restart_ms", int(self._stuck_restart_ms)
            )
            self._botting_tree.SetBlackboardValue(
                "stuck_restart_dist", float(self._stuck_restart_dist)
            )
        except Exception as exc:
            self._debug(f"stuck_restart apply skipped: {type(exc).__name__}: {exc}")
        # FIX 1: sentinel so the post-tick heal guard can detect a cleared
        # blackboard (RestartFromNamedPlannerStep wipes the BB, which erases
        # the flags above; the guard in update() re-applies them the same tick).
        try:
            self._botting_tree.SetBlackboardValue("runtime_flags_applied", True)
        except Exception as exc:
            self._debug(f"runtime_flags_applied sentinel skipped: {type(exc).__name__}: {exc}")

    def start(self) -> None:
        self.reset()
        self._botting_tree.Start()
        # BottingTree.Start() clears the blackboard (via Reset()) last, so the
        # gate flag must be re-applied AFTER it to survive into the run.
        self._apply_runtime_blackboard()
        self._debug("Started.")

    def stop(self) -> None:
        if self.is_running() or self.is_paused():
            self._debug(f"Stopped by user. {self.debug_snapshot()}")
        self._botting_tree.Stop()

    def pause(self) -> None:
        if not self.is_running():
            return
        self._botting_tree.Pause(True)
        self._debug(f"Paused. {self.debug_snapshot()}")

    def resume(self) -> None:
        if not self.is_paused():
            return
        self._botting_tree.Pause(False)
        self._debug(f"Resumed. {self.debug_snapshot()}")

    def reset(self) -> None:
        if self._botting_tree.IsStarted():
            self._botting_tree.Stop()
        else:
            self._botting_tree.Reset()
        self._last_state = None
        self._last_debug_phase_index = None
        self._last_debug_step_index = None
        self._last_debug_state = None
        self._last_active_step_name = ""
        self._install_planner_steps(reset=True)
        self._apply_runtime_blackboard()

    def is_running(self) -> bool:
        return self._botting_tree.IsStarted() and not self._botting_tree.IsPaused()

    def is_paused(self) -> bool:
        return self._botting_tree.IsPaused()

    def update(self) -> None:
        if not self._botting_tree.IsStarted():
            return
        self._debug_progress()
        try:
            self._last_state = self._botting_tree.tick()
        except Exception as exc:
            self._debug(f"Tick exception: {type(exc).__name__}: {exc}. {self.debug_snapshot()}")
            self._debug(traceback.format_exc())
            self._botting_tree.Stop()
            raise
        # FIX 1: self-healing blackboard re-apply.  RestartFromNamedPlannerStep
        # (tier-3 re-path AND DeathResync rewind) clears the shared blackboard,
        # wiping move_timeout_retries + pause_timeouts_in_combat.  One cheap BB
        # read per tick; if the sentinel is gone, re-apply all runtime flags now
        # so the Move nodes always see their correct values.
        try:
            if self._botting_tree.IsStarted() and self._botting_tree.GetBlackboardValue(
                "runtime_flags_applied", None
            ) is not True:
                self._apply_runtime_blackboard()
        except Exception as exc:
            self._debug(f"runtime_flags heal skipped: {type(exc).__name__}: {exc}")
        self._debug_progress()
        self._debug_state()
        # Consume a quest_gate jump request (forward or back) before judging
        # completion: a successful jump re-starts the planner, so IsStarted()
        # below is True again and the run continues from the branch target.
        self._process_modular_jump_request()
        if not self._botting_tree.IsStarted():
            status = str(self._botting_tree.GetBlackboardValue("PLANNER_STATUS", "") or "")
            if status == "PLANNER: Failed":
                self._debug(f"Planner failed. {self.debug_snapshot()}")
            elif status == "PLANNER: Completed":
                # GATED: when options.loop_to_step is set, restart from that step
                # instead of stopping, so the recipe repeats forever. Off by
                # default -> falls through to the unchanged completion log.
                if self._maybe_loop_to_step():
                    return
                self._debug("Completed all recipes.")

    def get_current_step_name(self) -> str:
        _index, _total, _recipe_title, step_title = self.get_step_progress()
        return step_title or self.name

    def get_current_step_metadata(self) -> RecipeStepMetadata | None:
        view = self._active_step_view()
        return view.metadata if view is not None else None

    def get_phase_title(self, index: int) -> str:
        if 0 <= int(index) < len(self._phases):
            return self._phases[int(index)].name
        return f"Phase {int(index) + 1}"

    def get_phase_progress(self) -> tuple[int, int, str]:
        total = len(self._specs)
        view = self._active_step_view()
        if view is None:
            return 0, total, ""
        return view.phase_index + 1, total, view.spec.title

    def get_step_progress(self) -> tuple[int, int, str, str]:
        view = self._active_step_view()
        if view is None:
            return 0, 0, "", ""
        return view.step_index, view.step_total, view.recipe_title, view.metadata.title

    def get_runtime_blackboard(self) -> dict:
        return dict(self._botting_tree.blackboard)

    def debug_snapshot(self) -> str:
        phase_current, phase_total, phase_title = self.get_phase_progress()
        step_current, step_total, recipe_title, step_title = self.get_step_progress()
        metadata = self.get_current_step_metadata()
        anchor = bool(metadata.anchor) if metadata is not None else False
        state = self._last_state.name if isinstance(self._last_state, BehaviorTree.NodeState) else str(self._last_state)
        return (
            f"runner={self.name!r} running={self.is_running()} state={state} "
            f"phase={phase_current}/{phase_total} {phase_title!r} "
            f"recipe={recipe_title!r} step={step_current}/{step_total} {step_title!r} anchor={anchor}"
        )

    def _compile_recipes(self) -> list[CompiledRecipe]:
        recipes: list[CompiledRecipe] = []
        for absolute_index, spec in enumerate(self._specs[self._start_index :], start=self._start_index):
            path = _recipe_path(spec)
            recipe_name = f"{spec.kind.title()}: {spec.title}"
            self._debug(f"Compiling phase {absolute_index + 1}/{len(self._specs)} {spec.kind}:{spec.key} from {path}.")
            try:
                recipe = load_recipe(path)
                steps = compile_recipe_steps_to_bt(recipe, recipe_name=recipe_name)
                recipes.append(
                    CompiledRecipe(
                        spec=spec,
                        steps=steps,
                    )
                )
                self._debug(f"Compiled {spec.kind}:{spec.key} title={recipe_name!r} steps={len(steps)}.")
            except Exception as exc:
                self._debug(f"Compile failed for {spec.kind}:{spec.key} path={path}: {type(exc).__name__}: {exc}")
                self._debug(traceback.format_exc())
                raise
        return recipes

    def _build_runtime_steps(self) -> list[RuntimeStepView]:
        runtime_steps: list[RuntimeStepView] = []
        # When loop_to_step is set the recipe is a repeating lap whose loop target
        # may sit BEFORE the resume point (resume mid-dungeon at step 39, loop
        # target "To Latham" at step 7). Truncating the list to the resume point
        # drops the target so _maybe_loop_to_step can't find it and the lap
        # silently fails to loop (live-hit 2026-06-10 13:33). Keep the FULL list;
        # _install_planner_steps drives the resume via the planner's start_from.
        preserve_full = bool(self._loop_to_step)
        for recipe_offset, recipe in enumerate(self._recipes):
            phase_index = self._start_index + recipe_offset
            step_total = len(recipe.steps)
            first_step_index = 0
            if recipe_offset == 0 and step_total > 0 and not preserve_full:
                first_step_index = min(self._start_step_index, step_total - 1)
            for step_offset, compiled_step in enumerate(recipe.steps[first_step_index:], start=first_step_index):
                step_index = step_offset + 1
                title = compiled_step.metadata.title
                planner_step_name = f"{phase_index + 1:02d}.{step_index:03d} {title}"
                runtime_steps.append(
                    RuntimeStepView(
                        planner_step_name=planner_step_name,
                        spec=recipe.spec,
                        phase_index=phase_index,
                        recipe_title=recipe.spec.title,
                        step_index=step_index,
                        step_total=step_total,
                        metadata=compiled_step.metadata,
                        compiled_step=compiled_step,
                    )
                )
        return runtime_steps

    def _install_planner_steps(self, *, reset: bool) -> None:
        planner_steps: list[tuple[str, Callable[[], object]]] = [
            (step.planner_step_name, self._make_step_builder(step))
            for step in self._runtime_steps
        ]
        # repeat=True (the widget's Loop flag) wraps the planner natively back to
        # step 1 on finish, so the planner never reports Completed and
        # _maybe_loop_to_step never fires — the two loop mechanisms are mutually
        # exclusive and repeat silently wins (live-hit 2026-06-10: lap end wrapped
        # to "Travel to Sifhalla" instead of looping to "To Latham"). When the
        # recipe declares loop_to_step, it owns looping: force repeat off.
        # With loop_to_step the full step list is preserved (see
        # _build_runtime_steps), so begin execution at the resume step via the
        # planner's start_from instead of truncation — the loop target stays in
        # the list for _maybe_loop_to_step. Off (start_from=None) when not looping
        # or when starting at step 1, keeping the legacy truncated path unchanged.
        start_from = None
        if self._loop_to_step and self._start_step_index > 0 and self._runtime_steps:
            idx = min(self._start_step_index, len(self._runtime_steps) - 1)
            start_from = self._runtime_steps[idx].planner_step_name
        self._botting_tree.SetCurrentNamedPlannerSteps(
            planner_steps,
            start_from=start_from,
            name="ModularRecipeRunner",
            auto_start=False,
            reset=reset,
            repeat=self._loop and not bool(self._loop_to_step),
        )

    def _install_optional_services(self) -> None:
        """Register optional service trees declared by a recipe's top-level ``services`` dict.

        The loader only consumes ``steps``, so the raw recipe dict is re-loaded here (via the same
        ``load_recipe``/``_recipe_path`` the runner already uses) to read the optional ``services``
        key. This is OFF by default: recipes ship without a ``services`` key, so nothing registers.
        Fully guarded so a malformed/absent ``services`` block can never break the runner.
        """
        try:
            if not self._specs:
                return
            recipe = load_recipe(_recipe_path(self._specs[self._start_index]))
            services = recipe.get("services") if isinstance(recipe, dict) else None
            if not isinstance(services, dict):
                return

            chest_cfg = services.get("locked_chest_opener")
            if isinstance(chest_cfg, dict):
                from Py4GWCoreLib.routines_src.BehaviourTrees import BT

                def _build_locked_chest_service(cfg: dict = dict(chest_cfg)) -> BehaviorTree:
                    return BT.Upkeepers.LockedChestOpenerService(
                        key_model_ids=tuple(cfg.get("key_model_ids", (22751, 25410))),
                        extra_chest_gadget_ids=tuple(cfg.get("extra_chest_gadget_ids", ())),
                        scan_range=float(cfg.get("scan_range", 1248.0)),
                        log=bool(cfg.get("log", False)),
                    )

                self._botting_tree.AddServiceTree(
                    "LockedChestOpenerService", _build_locked_chest_service
                )
                self._debug("Registered optional service: LockedChestOpenerService.")

            try:
                death_cfg = services.get("death_resync")
                if death_cfg is not None:
                    log = bool(death_cfg.get("log")) if isinstance(death_cfg, dict) else False
                    self._botting_tree.AddServiceTree(
                        "DeathResyncService", self._build_death_resync_service(log=log)
                    )
                    self._debug("Registered optional service: DeathResyncService.")
            except Exception as exc:
                self._debug(f"DeathResyncService install skipped: {type(exc).__name__}: {exc}")

            try:
                stuck_cfg = services.get("stuck_retreat")
                if isinstance(stuck_cfg, dict):
                    map_id = int(stuck_cfg.get("map_id"))
                    retreat_raw = stuck_cfg.get("retreat") or (0, 0)
                    retreat_xy = (float(retreat_raw[0]), float(retreat_raw[1]))
                    delay_ms = int(stuck_cfg.get("delay_ms", _STUCK_RETREAT_DEFAULT_DELAY_MS))
                    log = bool(stuck_cfg.get("log"))
                    self._botting_tree.AddServiceTree(
                        "StuckRetreatService",
                        self._build_stuck_retreat_service(map_id, retreat_xy, delay_ms, log),
                    )
                    self._debug("Registered optional service: StuckRetreatService.")
            except Exception as exc:
                self._debug(f"StuckRetreatService install skipped: {type(exc).__name__}: {exc}")

            try:
                res_wait_cfg = services.get("res_wait")
                if isinstance(res_wait_cfg, dict):
                    timeout_ms = int(res_wait_cfg.get("timeout_ms", _RES_WAIT_DEFAULT_TIMEOUT_MS))
                    log = bool(res_wait_cfg.get("log"))
                    self._botting_tree.AddServiceTree(
                        "ResWaitService", self._build_res_wait_service(timeout_ms, log)
                    )
                    self._debug("Registered optional service: ResWaitService.")
            except Exception as exc:
                self._debug(f"ResWaitService install skipped: {type(exc).__name__}: {exc}")

            try:
                clear_dead_cfg = services.get("clear_dead_target")
                if isinstance(clear_dead_cfg, dict):
                    log = bool(clear_dead_cfg.get("log"))
                    throttle_ms = int(clear_dead_cfg.get("throttle_ms", 1000))
                    retarget_self_on_death = bool(
                        clear_dead_cfg.get("retarget_self_on_death", False)
                    )
                    self._botting_tree.AddServiceTree(
                        "DeadTargetClearService",
                        self._build_dead_target_clear_service(
                            log,
                            throttle_ms=throttle_ms,
                            retarget_self_on_death=retarget_self_on_death,
                        ),
                    )
                    self._debug("Registered optional service: DeadTargetClearService.")
            except Exception as exc:
                self._debug(f"DeadTargetClearService install skipped: {type(exc).__name__}: {exc}")

            try:
                res_rescue_cfg = services.get("res_rescue")
                if isinstance(res_rescue_cfg, dict):
                    log = bool(res_rescue_cfg.get("log"))
                    self._botting_tree.AddServiceTree(
                        "ResRescueService",
                        self._build_res_rescue_service(res_rescue_cfg, log),
                    )
                    self._debug("Registered optional service: ResRescueService.")
            except Exception as exc:
                self._debug(f"ResRescueService install skipped: {type(exc).__name__}: {exc}")
        except Exception as exc:
            self._debug(f"Optional service install skipped: {type(exc).__name__}: {exc}")

    def _build_death_resync_service(self, log: bool = False) -> BehaviorTree:
        """Perpetual service tree: on a SINGLE-player death + shrine-res that
        teleports far on the SAME map, rewind the planner to the most recent
        ``anchor: true`` step so the route re-walks from the shrine.

        The same-map guard is what makes this single-death-only: a full party
        wipe ends in an OUTPOST (different map id), which this skips and leaves
        for PartyWipeRecoveryService. We never double-fire because PartyWipe
        only writes ``restart_step_name_request`` once it reaches an outpost,
        whereas this fires while still on the explorable map.

        Runs as an ActionNode that ALWAYS returns RUNNING (matching the proven
        PartyWipeRecoveryService pattern); the parallel root already wraps each
        service in a RepeaterForeverNode, so a perpetual RUNNING node is the
        correct never-completing service contract.
        """
        runtime_steps = list(self._runtime_steps)
        state: dict[str, object] = {"was_dead": False, "dead_pos": None, "dead_map": None}

        # Derive the map each step RUNS on, so the anchor scan can stay on the death's map.
        # A route 'exit' / 'map' step with a target map transitions AFTER it executes, so the
        # step itself keeps the prior map while the steps that follow it (including that
        # level's entry anchor) get the new map. 0 == unknown (e.g. before the first travel).
        def _derive_step_maps(steps: list) -> list:
            maps: list[int] = []
            current = 0
            for step in steps:
                maps.append(current)
                try:
                    src = getattr(step.compiled_step, "source_step", None) or {}
                    tmap = int(src.get("target_map_id", src.get("map_id", 0)) or 0)
                    if tmap:
                        current = tmap
                except Exception:
                    pass
            return maps

        step_maps = _derive_step_maps(runtime_steps)

        def _reset_death() -> None:
            state["was_dead"] = False
            state["dead_pos"] = None
            state["dead_map"] = None

        def _find_anchor_step_name(current_step_name: str, target_map: int) -> str | None:
            index = None
            for i, step in enumerate(runtime_steps):
                if step.planner_step_name == current_step_name:
                    index = i
                    break
            if index is None:
                return None
            for i in range(index, -1, -1):
                if not bool(runtime_steps[i].metadata.anchor):
                    continue
                # MAP-BOUNDARY GUARD: only rewind to an anchor on the SAME map as the death.
                # Without it, dying early in a level (before that level's first anchor) finds
                # the PREVIOUS level's shrine and rewinds the planner there while you stand in
                # the new level -> the route walks the new map toward old-map waypoints (the
                # cross-map "rolled back too far" bug). target_map<=0 / unknown step map => no
                # filtering (keeps the old behavior for non-dungeon recipes).
                if target_map and step_maps[i] and step_maps[i] != target_map:
                    continue
                return runtime_steps[i].planner_step_name
            return None

        def _tick(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            try:
                from Py4GWCoreLib.Agent import Agent
                from Py4GWCoreLib.Player import Player
                from Py4GWCoreLib.Map import Map
                from Py4GWCoreLib.py4gwcorelib_src.Utils import Utils

                player_id = Player.GetAgentID()
                if not Agent.IsValid(player_id):
                    _reset_death()
                    return BehaviorTree.NodeState.RUNNING

                is_dead = bool(Agent.IsDead(player_id))

                if is_dead:
                    if not state["was_dead"]:
                        state["dead_pos"] = Agent.GetXY(player_id)
                        state["dead_map"] = int(Map.GetMapID())
                        state["was_dead"] = True
                        _death_resync_log(
                            "dead",
                            pos=list(state["dead_pos"]) if state["dead_pos"] else None,
                            map=state["dead_map"],
                        )
                    return BehaviorTree.NodeState.RUNNING

                if not state["was_dead"]:
                    return BehaviorTree.NodeState.RUNNING

                # Just revived this tick.
                state["was_dead"] = False
                dead_pos = state.get("dead_pos")
                dead_map = state.get("dead_map")
                current_pos = Agent.GetXY(player_id)
                current_map = int(Map.GetMapID())
                dist = float(Utils.Distance(dead_pos, current_pos)) if dead_pos else 0.0
                same_map = dead_map is not None and current_map == dead_map
                _death_resync_log(
                    "revived",
                    pos=list(current_pos) if current_pos else None,
                    dist=round(dist, 1),
                    same_map=bool(same_map),
                )

                # A wipe -> outpost changes the map id, so skipping the
                # different-map case keeps this single-death-only.
                if not same_map:
                    _reset_death()
                    return BehaviorTree.NodeState.RUNNING
                if dist <= _DEATH_RESYNC_TELEPORT_DIST:
                    _death_resync_log("no_teleport", dist=round(dist, 1))
                    _reset_death()
                    return BehaviorTree.NodeState.RUNNING

                current_step_name = str(node.blackboard.get("current_step_name", "") or "")
                anchor_step_name = _find_anchor_step_name(current_step_name, current_map)
                if anchor_step_name:
                    node.blackboard["restart_step_name_request"] = anchor_step_name
                    if log:
                        self._debug(
                            f"DeathResync: rewinding to anchor {anchor_step_name!r} "
                            f"(from {current_step_name!r}, dist={dist:.0f})."
                        )
                    _death_resync_log(
                        "resync", anchor_step=anchor_step_name, from_step=current_step_name
                    )
                else:
                    if log:
                        self._debug(
                            f"DeathResync: no anchor found before {current_step_name!r}; no rewind."
                        )
                    _death_resync_log("no_anchor", from_step=current_step_name)

                _reset_death()
                return BehaviorTree.NodeState.RUNNING
            except Exception as exc:
                try:
                    _death_resync_log("error", error=f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
                _reset_death()
                return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ActionNode(
                name="DeathResyncService",
                action_fn=_tick,
                aftercast_ms=0,
            )
        )

    def _build_stuck_retreat_service(
        self, map_id: int, retreat_xy: tuple[float, float], delay_ms: int, log: bool
    ) -> BehaviorTree:
        """Perpetual failsafe service tree that breaks an end-of-L3 deadlock.

        On one map (``map_id``, e.g. 632 = L3) the party can deadlock: the
        PLAYER dies, the surviving heroes are pinned "in combat" by attackers
        they can't reach, so HeroAI never res's the dead and the run freezes.
        Pulling the heroes back (flagging them to ``retreat_xy``) drops the
        party out of combat, so the dead res (shrine-res and/or hero res
        skills) and the run resumes.

        This service's ONLY job is to detect the stuck-dead state and flag the
        heroes to retreat until the player is back up. It NEVER writes
        ``restart_step_name_request`` — the existing DeathResyncService owns the
        route rewind once the player res's (on the same map), so the two compose
        without double-firing.

        Like DeathResyncService it runs as an ActionNode that ALWAYS returns
        RUNNING; the parallel root wraps each service in a RepeaterForeverNode,
        so a perpetual RUNNING node is the correct never-completing contract.
        Map-gated: outside ``map_id`` it unflags once (if it had flagged) and
        resets, so it can never interfere with the rest of the route.
        """
        target_map = int(map_id)
        retreat_x = float(retreat_xy[0])
        retreat_y = float(retreat_xy[1])
        grace_ms = int(delay_ms)
        # Re-issue the retreat flag at least this often while the player stays
        # dead, in case HeroAI re-engages and clears the flag.
        reflag_interval_ms = 2000

        state: dict[str, object] = {
            "armed": False,
            "player_dead_since_ms": None,
            "flagged": False,
            "last_flag_ms": 0,
        }

        def _reset_state() -> None:
            state["armed"] = False
            state["player_dead_since_ms"] = None
            state["flagged"] = False
            state["last_flag_ms"] = 0

        def _tick(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            try:
                from Py4GWCoreLib.Agent import Agent
                from Py4GWCoreLib.Player import Player
                from Py4GWCoreLib.Party import Party
                from Py4GWCoreLib.Map import Map
                from Py4GWCoreLib.py4gwcorelib_src.Utils import Utils

                now = int(Utils.GetBaseTimestamp())
                current_map = int(Map.GetMapID())

                # Off the gated map: clean up any flag, reset, and idle.
                if current_map != target_map:
                    if state["flagged"]:
                        Party.Heroes.UnflagAllHeroes()
                        _stuck_retreat_log("map_left", map=current_map)
                    _reset_state()
                    return BehaviorTree.NodeState.RUNNING

                player_id = Player.GetAgentID()
                player_dead = bool(
                    Agent.IsValid(player_id) and Agent.IsDead(player_id)
                )

                alive_heroes = 0
                for hero in Party.GetHeroes() or []:
                    hero_id = getattr(hero, "agent_id", 0)
                    if Agent.IsValid(hero_id) and not Agent.IsDead(hero_id):
                        alive_heroes += 1

                if not player_dead:
                    if state["flagged"]:
                        since = state.get("player_dead_since_ms")
                        dead_duration = now - int(since) if since is not None else 0
                        Party.Heroes.UnflagAllHeroes()
                        _stuck_retreat_log(
                            "released", dead_duration_ms=int(dead_duration)
                        )
                        if log:
                            self._debug(
                                f"StuckRetreat: player revived after "
                                f"{int(dead_duration)}ms; unflagged heroes."
                            )
                        state["flagged"] = False
                        state["armed"] = False
                    state["player_dead_since_ms"] = None
                    return BehaviorTree.NodeState.RUNNING

                # Player is dead from here on.
                if state["player_dead_since_ms"] is None:
                    # Death edge: start the grace timer; don't act yet.
                    state["player_dead_since_ms"] = now
                    return BehaviorTree.NodeState.RUNNING

                dead_for_ms = now - int(state["player_dead_since_ms"])
                if dead_for_ms < grace_ms:
                    # Still within grace; a transient death may res on its own.
                    return BehaviorTree.NodeState.RUNNING

                if alive_heroes < 1:
                    # No heroes left to retreat; nothing this failsafe can do.
                    return BehaviorTree.NodeState.RUNNING

                if not state["flagged"]:
                    _stuck_retreat_log("armed", player_dead_ms=int(dead_for_ms))
                    if log:
                        self._debug(
                            f"StuckRetreat: player dead {int(dead_for_ms)}ms on map "
                            f"{target_map}; flagging {alive_heroes} hero(es) to retreat."
                        )
                    Party.Heroes.FlagAllHeroes(retreat_x, retreat_y)
                    state["armed"] = True
                    state["flagged"] = True
                    state["last_flag_ms"] = now
                    _stuck_retreat_log(
                        "flag_retreat",
                        retreat=[retreat_x, retreat_y],
                        heroes_alive=int(alive_heroes),
                    )
                elif now - int(state["last_flag_ms"]) >= reflag_interval_ms:
                    Party.Heroes.FlagAllHeroes(retreat_x, retreat_y)
                    state["last_flag_ms"] = now

                return BehaviorTree.NodeState.RUNNING
            except Exception as exc:
                try:
                    _stuck_retreat_log("error", error=f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
                return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ActionNode(
                name="StuckRetreatService",
                action_fn=_tick,
                aftercast_ms=0,
            )
        )

    def _build_res_wait_service(self, timeout_ms: int, log: bool) -> BehaviorTree:
        """Perpetual service tree that HOLDS the route while any party member is
        dead, so alive members stop to res the dead instead of walking off and
        leaving them behind.

        Telemetry showed the route advancing out of an area with a dead hero
        (``route_advanced_while_dead`` events). DeathResyncService and
        StuckRetreatService only react to the PLAYER's death; nothing held the
        route for dead HEROES. This closes that gap.

        Mechanism: HeroAI recomputes ``PAUSE_MOVEMENT`` every tick (ticks.py),
        which already honors ``bb.get('res_wait_active', False)``. So while this
        service sets the SHARED blackboard flag ``res_wait_active = True``, the
        route's Move node pauses and the party holds in place → alive members
        res the dead → then it advances. This service's ONLY job is to drive
        that flag. It NEVER targets agents and NEVER writes
        ``restart_step_name_request`` (DeathResyncService owns the route
        rewind), so it composes with the other services without double-firing.

        Like the sibling services it runs as an ActionNode that ALWAYS returns
        RUNNING; the parallel root wraps each service in a RepeaterForeverNode,
        so a perpetual RUNNING node is the correct never-completing contract.
        A ``timeout_ms`` failsafe gives up the episode (releases the flag) so a
        permanently-unressable death can never freeze the run forever.

        ``res_wait_active`` is written EXPLICITLY every tick (True only while
        actively holding, else False) because HeroAI reads it fresh each frame —
        a stale True must never linger and pin the party in place.
        """
        timeout = int(timeout_ms)
        # Throttle interval (ms) for the periodic "holding" heartbeat event so a
        # long hold is visibly persisting in res_wait.jsonl without spamming a
        # line every frame. None until the first armed transition.
        holding_log_interval_ms = 4000
        state: dict[str, object] = {
            "dead_since_ms": None,
            "holding": False,
            "timed_out": False,
            "last_holding_log_ms": None,
        }

        def _tick(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            try:
                from Py4GWCoreLib.Agent import Agent
                from Py4GWCoreLib.Player import Player
                from Py4GWCoreLib.Party import Party
                from Py4GWCoreLib.py4gwcorelib_src.Utils import Utils

                now = int(Utils.GetBaseTimestamp())

                dead_count = 0
                dead_names: list[str] = []

                player_id = Player.GetAgentID()
                if Agent.IsValid(player_id) and Agent.IsDead(player_id):
                    dead_count += 1
                    dead_names.append(str(Agent.GetNameByID(player_id)))

                heroes = Party.GetHeroes() or []
                for hero in heroes:
                    hero_id = getattr(hero, "agent_id", 0)
                    if Agent.IsValid(hero_id) and Agent.IsDead(hero_id):
                        dead_count += 1
                        dead_names.append(str(Agent.GetNameByID(hero_id)))

                # Population this service actually tracks for life/death (the
                # player + its heroes — exactly the agents counted above). Used
                # only for logging; alive_count is derived from it so dead+alive
                # always reconcile against the same set. Never below dead_count.
                tracked_count = 1 + len(heroes)
                alive_count = tracked_count - dead_count
                if alive_count < 0:
                    alive_count = 0

                # Best-effort context for the proof events. Both are guarded
                # individually so a missing blackboard key or Map call can never
                # break the hold logic — they are pure telemetry.
                try:
                    current_step = str(
                        node.blackboard.get("current_step_name", "") or ""
                    )
                except Exception:
                    current_step = ""
                try:
                    from Py4GWCoreLib.Map import Map

                    current_map = int(Map.GetMapID())
                except Exception:
                    current_map = -1

                if dead_count == 0:
                    if state["holding"]:
                        since = state.get("dead_since_ms")
                        held_ms = now - int(since) if since is not None else 0
                        node.blackboard["res_wait_active"] = False
                        # We RESUMED. This branch is reached only with
                        # dead_count == 0, so all_alive is definitionally true —
                        # logged explicitly so res_wait.jsonl proves the resume
                        # happened only once every tracked member was back up.
                        _res_wait_log(
                            "released",
                            all_alive=True,
                            alive_count=int(alive_count),
                            dead_count=0,
                            held_ms=int(held_ms),
                            step=current_step,
                            map_id=int(current_map),
                        )
                        if log:
                            self._debug(
                                f"ResWait: party fully up ({int(alive_count)} alive) "
                                f"after {int(held_ms)}ms; released route hold."
                            )
                        state["holding"] = False
                    else:
                        node.blackboard["res_wait_active"] = False
                    state["dead_since_ms"] = None
                    state["timed_out"] = False
                    state["last_holding_log_ms"] = None
                    return BehaviorTree.NodeState.RUNNING

                # At least one party member is dead from here on.
                if state["dead_since_ms"] is None:
                    state["dead_since_ms"] = now
                held_for = now - int(state["dead_since_ms"])

                if state["timed_out"]:
                    # Already gave up this episode; keep the route moving.
                    node.blackboard["res_wait_active"] = False
                    return BehaviorTree.NodeState.RUNNING

                if held_for >= timeout:
                    node.blackboard["res_wait_active"] = False
                    state["timed_out"] = True
                    if state["holding"]:
                        # We GAVE UP and let the route move with bodies still
                        # down. Log exactly who is still dead so an over-timeout
                        # abandonment is unmistakable in res_wait.jsonl.
                        _res_wait_log(
                            "timeout",
                            dead_count=int(dead_count),
                            dead=list(dead_names),
                            alive_count=int(alive_count),
                            held_ms=int(held_for),
                            step=current_step,
                            map_id=int(current_map),
                        )
                        if log:
                            self._debug(
                                f"ResWait: timed out after {int(held_for)}ms with "
                                f"{int(dead_count)} dead {dead_names}; "
                                f"releasing route hold."
                            )
                        state["holding"] = False
                    state["last_holding_log_ms"] = None
                    return BehaviorTree.NodeState.RUNNING

                node.blackboard["res_wait_active"] = True
                if not state["holding"]:
                    # We STOPPED. The moment a member dies this arms the hold;
                    # log the dead NAMES + counts + step/map so res_wait.jsonl
                    # proves exactly who triggered the stop and where.
                    _res_wait_log(
                        "armed",
                        dead_count=int(dead_count),
                        dead=list(dead_names),
                        alive_count=int(alive_count),
                        step=current_step,
                        map_id=int(current_map),
                    )
                    if log:
                        self._debug(
                            f"ResWait: holding route for {int(dead_count)} dead "
                            f"member(s) {dead_names} ({int(alive_count)} alive)."
                        )
                    state["holding"] = True
                    state["last_holding_log_ms"] = now
                else:
                    # Throttled heartbeat WHILE actively holding so a persisting
                    # hold is visible and we can see who is still down. Fires at
                    # most ~every holding_log_interval_ms.
                    last = state.get("last_holding_log_ms")
                    if last is None or (now - int(last)) >= holding_log_interval_ms:
                        _res_wait_log(
                            "holding",
                            dead_count=int(dead_count),
                            dead=list(dead_names),
                            alive_count=int(alive_count),
                            held_ms=int(held_for),
                            step=current_step,
                            map_id=int(current_map),
                        )
                        state["last_holding_log_ms"] = now
                return BehaviorTree.NodeState.RUNNING
            except Exception as exc:
                try:
                    _res_wait_log("error", error=f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
                try:
                    node.blackboard["res_wait_active"] = False
                except Exception:
                    pass
                state["holding"] = False
                state["dead_since_ms"] = None
                state["timed_out"] = False
                state["last_holding_log_ms"] = None
                return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ActionNode(
                name="ResWaitService",
                action_fn=_tick,
                aftercast_ms=0,
            )
        )

    def _build_dead_target_clear_service(
        self, log: bool, throttle_ms: int = 1000, retarget_self_on_death: bool = False
    ) -> BehaviorTree:
        """Perpetual guard that prevents the GW ``AvSelect`` hard-crash.

        GW asserts ``!(manualAgentId && !ManagerFindAgent(manualAgentId))``
        (AvSelect.cpp) and hard-crashes when the player's CURRENT TARGET refers
        to an agent that has despawned — a dying enemy / corpse that the client
        has dropped. The proven fix (used by Underworld.py and Dhuum Helper.py)
        is to proactively CLEAR the player's target before the stale id can trip
        the assertion. This service does that generally during a run.

        It clears two cases:

        1. INVALID (despawned) targets — IMMEDIATELY, every tick. A despawned id
           is already stale and will trip the assertion the moment GW
           re-validates it, so this branch is never throttled.
        2. Dead ENEMY (corpse) targets — THROTTLED to at most once per
           ``throttle_ms`` (default 1000 ms). This is the PROACTIVE branch: it
           clears a still-valid corpse target BEFORE GW despawns it (which only
           happens ~30 s after death), winning the sub-frame despawn race that
           the invalid branch alone can lose. The throttle is the whole point of
           the A/B history (2026-06-07): clearing a corpse EVERY frame caught the
           crash but made HeroAI re-acquire the corpse in a per-frame loop,
           jittering movement badly enough to fail the run (died at Jaga). The
           narrow fix that removed this branch stopped the jitter but then missed
           the crash (fired 0 times, crashed at L2 on a sub-frame despawn).
           Clearing at ~1/60th the per-frame rate still wipes the corpse target
           ~30× over before the ~30 s despawn (crash protection intact), while
           leaving HeroAI enough frames to re-path so the route keeps moving.

        It NEVER clears a dead ALLY (a resurrection target owned by the res
        logic), nor a valid non-enemy / gadget / NPC target. It only ever clears
        TO 0 (``Player.ChangeTarget(0)``); 0 is never a stale agent, so
        clearing-to-0 is always assertion-safe. Because it only clears the target
        — it never sets a live target, never touches ``PAUSE_MOVEMENT`` or
        ``restart_step_name_request`` — it composes with every other service.

        Like the sibling services it runs as an ActionNode that ALWAYS returns
        RUNNING; the parallel root wraps each service in a RepeaterForeverNode,
        so a perpetual RUNNING node is the correct never-completing contract.
        ``last_cleared_id`` de-dupes the log so a stale id is recorded once, not
        every frame. ``last_clear_ms`` gates the throttled dead-enemy branch.
        """
        state: dict[str, object] = {
            "last_cleared_id": 0,
            "last_clear_ms": 0,
            # Per-target console-spam suppression: maps target_id -> last console
            # emit timestamp (ms). Capped at 64 entries; cleared on overflow.
            # JSONL writes are always unconditional — only the console echo is
            # gated. "retargeted_self" / "parked on self" messages are NEVER
            # suppressed (rare + important); only "cleared_dead_enemy" and
            # "cleared_invalid" are subject to the 5000 ms window.
            "last_console_ms_by_target": {},
        }

        def _should_console(tid: int, now_ms: int) -> bool:
            """Return True if this target_id should emit a console line now.

            Suppresses duplicate per-target console output within a 5000 ms
            window. The cap-and-clear on >64 entries prevents unbounded growth
            across a long fight with many unique agent ids.
            Only used for the noisy repeat-clear paths (cleared_dead_enemy,
            cleared_invalid). Retargeted-self messages bypass this entirely.
            """
            try:
                lc = state["last_console_ms_by_target"]
                last = lc.get(tid, 0)
                if now_ms - last < 5000:
                    return False
                if len(lc) > 64:
                    lc.clear()
                lc[tid] = now_ms
                return True
            except Exception:
                return True  # fail-open: emit rather than swallow

        def _tick(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            try:
                from Py4GWCoreLib.Agent import Agent
                from Py4GWCoreLib.Player import Player
                from Py4GWCoreLib.enums_src.GameData_enums import Allegiance
                from Py4GWCoreLib.py4gwcorelib_src.Utils import Utils

                target_id = int(Player.GetTargetID() or 0)

                if target_id == 0:
                    state["last_cleared_id"] = 0
                    return BehaviorTree.NodeState.RUNNING

                # Retarget-on-death (gated). When the player is DOWN (dead or
                # knocked down) and the target is RISKY (a dead enemy / corpse, or
                # an already-despawned id), PARK the target on SELF instead of
                # clearing to 0. Self is a persistent agent that can never
                # despawn, so the AvSelect assertion cannot trip on it. Plain
                # clear-to-0 was proven insufficient for the player-death case
                # (2026-06-07: while the player was dead the target reverted to the
                # corpse 59x in 5 s and GW crashed when it despawned). The player
                # cannot act while down, so parking on self costs only a single
                # re-acquire after recovery. Only fires on a risky target, so a
                # live target during a knockdown is left alone (no DPS loss).
                if retarget_self_on_death:
                    self_id = int(Player.GetAgentID() or 0)
                    if self_id and target_id != self_id:
                        player_down = bool(Agent.IsDead(self_id))
                        if not player_down:
                            try:
                                from Py4GWCoreLib import Routines

                                player_down = bool(
                                    Routines.Checks.Player.IsKnockedDown()
                                )
                            except Exception:
                                player_down = False
                        if player_down:
                            target_risky = not Agent.IsValid(target_id)
                            if not target_risky:
                                try:
                                    target_risky = bool(
                                        Agent.IsDead(target_id)
                                        and Agent.GetAllegiance(target_id)[0]
                                        == Allegiance.Enemy.value
                                    )
                                except Exception:
                                    target_risky = False
                            if target_risky:
                                Player.ChangeTarget(self_id)
                                if target_id != state["last_cleared_id"]:
                                    if log:
                                        self._debug(
                                            f"DeadTargetClear: parked target on self "
                                            f"({self_id}) off risky target {target_id} "
                                            f"while player down."
                                        )
                                    _dead_target_clear_log(
                                        "retargeted_self",
                                        target_id=int(target_id),
                                        self_id=int(self_id),
                                    )
                                    state["last_cleared_id"] = int(target_id)
                                return BehaviorTree.NodeState.RUNNING

                if not Agent.IsValid(target_id):
                    # The target despawned: its id is now stale and will trip the
                    # AvSelect assertion the moment GW re-validates it. Clear it
                    # IMMEDIATELY (never throttled — the id is already unsafe).
                    Player.ChangeTarget(0)
                    if target_id != state["last_cleared_id"]:
                        # JSONL always written; console suppressed per-target within
                        # 5000 ms to prevent spam (59% of console_log was this msg).
                        if log and _should_console(
                            int(target_id), int(Utils.GetBaseTimestamp())
                        ):
                            self._debug(
                                f"DeadTargetClear: cleared invalid (despawned) "
                                f"target {target_id}."
                            )
                        _dead_target_clear_log("cleared_invalid", target_id=int(target_id))
                        state["last_cleared_id"] = int(target_id)
                    return BehaviorTree.NodeState.RUNNING

                # Valid target. Proactively clear it ONLY if it is a dead ENEMY
                # (a corpse that will despawn and trip the assertion), and only
                # at most once per throttle_ms so HeroAI does not re-acquire the
                # corpse every frame and jitter movement (A/B confirmed
                # 2026-06-07). Dead ALLIES (res targets) and live targets are
                # never cleared here.
                now = int(Utils.GetBaseTimestamp())
                if (
                    Agent.IsDead(target_id)
                    and Agent.GetAllegiance(target_id)[0] == Allegiance.Enemy.value
                    and now - int(state["last_clear_ms"]) >= throttle_ms
                ):
                    Player.ChangeTarget(0)
                    state["last_clear_ms"] = now
                    if target_id != state["last_cleared_id"]:
                        # JSONL always written; console suppressed per-target within
                        # 5000 ms to prevent spam (59% of console_log was this msg).
                        if log and _should_console(int(target_id), int(now)):
                            self._debug(
                                f"DeadTargetClear: cleared dead enemy (corpse) "
                                f"target {target_id}."
                            )
                        _dead_target_clear_log("cleared_dead_enemy", target_id=int(target_id))
                        state["last_cleared_id"] = int(target_id)
                    return BehaviorTree.NodeState.RUNNING

                # Valid non-enemy / live / dead-ally target, or throttled: leave
                # it. Reset the de-dup id so the next distinct clear is logged.
                if state["last_cleared_id"] != 0:
                    state["last_cleared_id"] = 0
                return BehaviorTree.NodeState.RUNNING
            except Exception as exc:
                try:
                    _dead_target_clear_log("error", error=f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
                return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ActionNode(
                name="DeadTargetClearService",
                action_fn=_tick,
                aftercast_ms=0,
            )
        )

    def _build_res_rescue_service(self, cfg: dict, log: bool) -> BehaviorTree:
        """Perpetual service that resolves a Frozen-Soil-blocked resurrection stall.

        Frozen Soil (cast by stationary Icy Stalagmites in Frostmaw's) stops res
        ACTIVATION within the spirit's field, so a death there stalls the run
        indefinitely (notes/py4gw/hero-res-stall-enemies-near.md). This service
        detects res-blocking ENEMY spirits near a corpse and clears them:

          * player DEAD  -> FlagAllHeroes onto the nearest blocker until it dies
            (the proven path -- StuckRetreatService flags heroes while dead too),
          * player ALIVE -> walk the player over and kill it (CallTarget + Move),
          * no blocker, player dead, cheap path ENABLED -> force a hero res via
            HeroUseSkill (OFF by default; unverified while the own player is dead).

        It HOLDS the route by asserting the shared ``res_wait_active`` blackboard
        flag HeroAI already honours (the ResWait hand-off) -- composing with or
        superseding ResWaitService without coupling -- and NEVER writes
        ``restart_step_name_request``. On bail (all heroes dead / timeout) it
        releases and lets PartyWipe/DeathResync own recovery.

        All decision logic is the unit-tested pure core (scripts/ecto_bot:
        res_rescue.py + frozen_soil.py); this method is the thin live adapter.
        Map-ready gated (zone-in native-read crash rule); the tick is wrapped
        try/except -> RUNNING per the service contract.
        """
        # Pure decision core (umbrella scripts/). Guarded: a missing checkout
        # degrades this service to a no-op rather than breaking the run.
        engine = None
        pure: dict = {}
        try:
            _ensure_scripts_on_path()
            from ecto_bot.frozen_soil import SpiritObservation, find_blocking_spirits
            from ecto_bot.res_rescue import (
                Blocker,
                Corpse,
                RescueConfig,
                RescueSnapshot,
                ResRescue,
            )

            rescue_config = RescueConfig(
                grace_ms=int(cfg.get("grace_ms", 45000)),
                bail_timeout_ms=int(cfg.get("bail_timeout_ms", 120000)),
                reflag_interval_ms=int(cfg.get("reflag_interval_ms", 10000)),
                cheap_watch_ms=int(cfg.get("cheap_watch_ms", 15000)),
                release_wait_ms=int(cfg.get("release_wait_ms", 30000)),
                cheap_res_enabled=bool(cfg.get("cheap_res_enabled", False)),
            )
            engine = ResRescue(rescue_config)
            pure = {
                "SpiritObservation": SpiritObservation,
                "find_blocking_spirits": find_blocking_spirits,
                "Blocker": Blocker,
                "Corpse": Corpse,
                "RescueSnapshot": RescueSnapshot,
            }
        except Exception as exc:
            self._debug(
                f"ResRescueService: pure core unavailable "
                f"({type(exc).__name__}: {exc}); service idle."
            )

        spirit_range = float(cfg.get("spirit_range", 2500.0))  # Range.Spirit
        # walk-kill move/call throttle (ms) -- never spam action packets.
        walk_throttle_ms = int(cfg.get("walk_throttle_ms", 1000))
        rstate: dict[str, object] = {"walked": False, "last_log_key": None, "last_walk_ms": 0}

        def _emit(decision, **extra) -> None:
            if not decision.log_event:
                return
            key = (decision.phase, decision.action)
            if rstate.get("last_log_key") == key:
                return
            rstate["last_log_key"] = key
            payload = decision.as_dict()
            payload.update(extra)
            _res_rescue_log(decision.log_event, **payload)

        def _force_res(Party, SkillBar, Agent, corpse_id: int, heroes) -> None:
            """Cheap path (OFF by default, unverified while own player is dead):
            unflag, then order the first alive res-capable hero to res the body."""
            try:
                Party.Heroes.UnflagAllHeroes()
            except Exception:
                pass
            for hero_number, hero in enumerate(heroes, start=1):
                hid = int(getattr(hero, "agent_id", 0) or 0)
                if not hid or not Agent.IsValid(hid) or Agent.IsDead(hid):
                    continue
                try:
                    bar = SkillBar.GetHeroSkillbar(hero_number) or []
                except Exception:
                    continue
                for slot in range(1, 9):
                    if _hero_slot_skill_id(bar, slot) in _RES_SKILL_SLOT_IDS:
                        try:
                            SkillBar.HeroUseSkill(int(corpse_id), slot, hero_number)
                        except Exception:
                            pass
                        return

        def _tick(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            try:
                if engine is None:
                    return BehaviorTree.NodeState.RUNNING
                from Py4GWCoreLib.Agent import Agent
                from Py4GWCoreLib.AgentArray import AgentArray
                from Py4GWCoreLib.Map import Map
                from Py4GWCoreLib.Party import Party
                from Py4GWCoreLib.Player import Player
                from Py4GWCoreLib.Skillbar import SkillBar
                from Py4GWCoreLib.enums_src.GameData_enums import Range
                from Py4GWCoreLib.py4gwcorelib_src.Utils import Utils

                # MAP-READY GATE: native agent reads during zone-in hard-crash Gw.exe.
                if not Map.IsMapReady() or Map.IsMapLoading() or not Map.IsExplorable():
                    node.blackboard["res_wait_active"] = False
                    return BehaviorTree.NodeState.RUNNING

                now = int(Utils.GetBaseTimestamp())
                Corpse = pure["Corpse"]
                Blocker = pure["Blocker"]
                RescueSnapshot = pure["RescueSnapshot"]
                SpiritObservation = pure["SpiritObservation"]
                find_blocking_spirits = pure["find_blocking_spirits"]

                # --- corpses (dead party members) + alive hero count --------- #
                corpses = []
                player_id = int(Player.GetAgentID() or 0)
                if player_id and Agent.IsValid(player_id) and Agent.IsDead(player_id):
                    px, py = Agent.GetXY(player_id)
                    corpses.append(Corpse(player_id, float(px), float(py), True))
                heroes = Party.GetHeroes() or []
                alive_heroes = 0
                for hero in heroes:
                    hid = int(getattr(hero, "agent_id", 0) or 0)
                    if not hid or not Agent.IsValid(hid):
                        continue
                    if Agent.IsDead(hid):
                        hx, hy = Agent.GetXY(hid)
                        corpses.append(Corpse(hid, float(hx), float(hy), False))
                    else:
                        alive_heroes += 1

                corpse_pts = [(c.x, c.y) for c in corpses]

                # --- enemy spirits + in-combat (live non-spirit near a corpse) - #
                spirits = []
                in_combat = False
                earshot = float(Range.Earshot.value)
                for raw_eid in (AgentArray.GetEnemyArray() or []):
                    eid = int(raw_eid)
                    if not Agent.IsValid(eid) or not Agent.IsAlive(eid):
                        continue
                    ex, ey = Agent.GetXY(eid)
                    if Agent.IsSpirit(eid):
                        spirits.append(
                            SpiritObservation(
                                eid,
                                int(Agent.GetPlayerNumber(eid)),
                                float(ex),
                                float(ey),
                                float(Agent.GetHealth(eid)),
                                True,
                            )
                        )
                    elif corpse_pts and not in_combat:
                        for (cx, cy) in corpse_pts:
                            if ((ex - cx) ** 2 + (ey - cy) ** 2) ** 0.5 <= earshot:
                                in_combat = True
                                break

                blockers = [
                    Blocker(b.agent_id, b.pos, b.distance, b.is_frozen_soil)
                    for b in find_blocking_spirits(spirits, corpse_pts, radius=spirit_range)
                ]

                snap = RescueSnapshot(
                    now_ms=now,
                    corpses=tuple(corpses),
                    blocking_spirits=tuple(blockers),
                    alive_hero_count=alive_heroes,
                    in_combat=in_combat,
                )
                decision = engine.decide(snap)
                node.blackboard["res_wait_active"] = bool(decision.hold_route)

                action = decision.action
                if action == "idle":
                    rstate["last_log_key"] = None
                    rstate["walked"] = False
                elif action == "flag_heroes" and decision.target_xy is not None:
                    Party.Heroes.FlagAllHeroes(
                        float(decision.target_xy[0]), float(decision.target_xy[1])
                    )
                    if decision.spirit_id:
                        try:
                            Player.CallTarget(int(decision.spirit_id))
                        except Exception:
                            pass
                elif action == "walk_kill" and decision.target_xy is not None:
                    rstate["walked"] = True
                    if now - int(rstate.get("last_walk_ms", 0) or 0) >= walk_throttle_ms:
                        rstate["last_walk_ms"] = now
                        sid = int(decision.spirit_id or 0)
                        if sid:
                            try:
                                Player.ChangeTarget(sid)
                                Player.CallTarget(sid)
                            except Exception:
                                pass
                        # Park the heroes at the body so they can res once the
                        # player solos the spirit (else they trail the player
                        # into the pack and nobody is positioned to res).
                        if decision.hold_heroes_at is not None:
                            try:
                                Party.Heroes.FlagAllHeroes(
                                    float(decision.hold_heroes_at[0]),
                                    float(decision.hold_heroes_at[1]),
                                )
                            except Exception:
                                pass
                        # Raw Move (no pathfinding) -- fine for the squishy spirit
                        # near where the party just fought; bail_timeout backstops a
                        # stall if a far blocker sits behind line-of-sight. Upgrade
                        # to AutoPathing if live runs show walk-kill stalling.
                        Player.Move(
                            float(decision.target_xy[0]), float(decision.target_xy[1])
                        )
                elif action == "force_res" and decision.corpse_id:
                    _force_res(Party, SkillBar, Agent, int(decision.corpse_id), heroes)
                elif action in ("unflag", "release", "bail"):
                    try:
                        Party.Heroes.UnflagAllHeroes()
                    except Exception:
                        pass
                    if action in ("release", "bail"):
                        rstate["walked"] = False

                _emit(
                    decision,
                    corpses=len(corpses),
                    blockers=len(blockers),
                    alive_heroes=int(alive_heroes),
                    in_combat=bool(in_combat),
                    account=_safe_account_email(),
                )
                if log and decision.log_event:
                    self._debug(
                        f"ResRescue: {decision.phase}/{decision.action} ({decision.reason})"
                    )
                return BehaviorTree.NodeState.RUNNING
            except Exception as exc:
                try:
                    _res_rescue_log("error", error=f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
                try:
                    node.blackboard["res_wait_active"] = False
                except Exception:
                    pass
                return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ActionNode(
                name="ResRescueService",
                action_fn=_tick,
                aftercast_ms=0,
            )
        )

    def _make_step_builder(self, step: RuntimeStepView) -> Callable[[], BehaviorTree]:
        def _build_step_tree(step: RuntimeStepView = step) -> BehaviorTree:
            return compile_recipe_step_to_bt(
                dict(step.compiled_step.source_step),
                step.compiled_step.context,
            )

        return _build_step_tree

    def _active_step_view(self) -> RuntimeStepView | None:
        current_step_name = str(self._botting_tree.GetBlackboardValue("current_step_name", "") or "")
        if current_step_name in self._step_by_name:
            self._last_active_step_name = current_step_name
            return self._step_by_name[current_step_name]
        if self._last_active_step_name in self._step_by_name:
            return self._step_by_name[self._last_active_step_name]
        if self._runtime_steps:
            return self._runtime_steps[0]
        return None

    def _debug_progress(self) -> None:
        view = self._active_step_view()
        if view is None:
            return
        if (
            self._last_debug_phase_index == view.phase_index + 1
            and self._last_debug_step_index == view.step_index
        ):
            return
        self._last_debug_phase_index = view.phase_index + 1
        self._last_debug_step_index = view.step_index
        anchor_label = " anchor=true" if bool(view.metadata.anchor) else ""
        self._debug(
            f"Progress phase={view.phase_index + 1}/{len(self._specs)} {view.spec.kind}:{view.spec.key} "
            f"step={view.step_index}/{view.step_total} {view.metadata.title!r}{anchor_label}."
        )

    def _debug_state(self) -> None:
        status = str(self._botting_tree.GetBlackboardValue("PLANNER_STATUS", "") or "")
        if status == self._last_debug_state:
            return
        self._last_debug_state = status
        if status:
            self._debug(f"Planner status={status}.")

    def _debug(self, message: str) -> None:
        if self._debug_hook is None:
            return
        try:
            self._debug_hook(str(message))
        except Exception:
            pass


def specs_from_campaign_rows(rows: Sequence[tuple[str, str, str, str]]) -> list[RecipeSpec]:
    return [RecipeSpec(kind=str(kind), key=str(key), title=str(title)) for _region, kind, key, title in rows]


def _recipe_path(spec: RecipeSpec) -> Path:
    folder_by_kind = {
        "dungeon": "dungeons",
        "farm": "farms",
        "mission": "missions",
        "quest": "quests",
        "route": "routes",
    }
    folder = folder_by_kind.get(spec.kind, spec.kind)
    return Path(folder) / f"{spec.key}.json"
