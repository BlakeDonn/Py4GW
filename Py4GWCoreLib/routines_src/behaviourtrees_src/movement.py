"""
BT routines file notes
======================

This file is both:
- part of the public BT grouped routine surface
- a discovery source for higher-level tooling

Authoring and discovery conventions
-----------------------------------
- Keep existing class names as the system-level grouping surface.
- Use `PascalCase` for public/front-facing routine methods.
- Use `snake_case` for helper/internal methods.
- Use `_snake_case` for explicitly private helpers.
- Keep helper/internal methods out of the public discovery surface.

Routine docstring template
--------------------------
Each user-facing routine method should use:
- a free human-readable description first
- a structured `Meta:` block after it

Template:

    \"\"\"
    One or more human-readable paragraphs explaining what the routine builds.

    Meta:
      Expose: true
      Audience: beginner
      Display: Move And Target
      Purpose: Build a tree that combines movement and a targeting step.
      UserDescription: Use this when you want to move first and then target something.
      Notes: Keep metadata single-line. Structural truth should stay in code.
    \"\"\"

Docstring parsing rules
-----------------------
- Only the `Meta:` section is intended for machine parsing.
- Keep metadata lines single-line and in `Key: Value` form.
- Unknown keys should be safe for tooling to ignore.
- Prefer adding presentation/help metadata in docstrings instead of duplicating
  structural metadata that already exists in code.
"""

from __future__ import annotations

from collections.abc import Callable
import random
from typing import Any, TYPE_CHECKING, Callable, TypedDict, cast

from ...Agent import Agent

from ...Map import Map
from ...enums_src.GameData_enums import Range
from ...native_src.internals.types import Point2D
from ...native_src.internals.types import PointPath
from ...native_src.internals.types import PointOrPath
from ...native_src.internals.types import Vec2f
from ...py4gwcorelib_src.BehaviorTree import BehaviorTree
from .composite import BTComposite
from .composite import BTCompositeHelpers
from ...Player import Player
from ...GlobalCache import GLOBAL_CACHE
from ...enums import SharedCommandType
from ...py4gwcorelib_src.Console import ConsoleLog, Console
from ..Checks import Checks
from ...UIManager import UIManager
from ...enums_src.UI_enums import ControlAction



def _log(source: str, message: str, *, log: bool = False, message_type=Console.MessageType.Info) -> None:
    ConsoleLog(source, message, message_type, log=log)


def _fail_log(source: str, message: str, message_type=Console.MessageType.Warning) -> None:
    ConsoleLog(source, message, message_type, log=True)


DEFAULT_MOVE_TOLERANCE = 150.0

# FIX 2: module-level re-path cap counter (survives blackboard clears caused by
# RestartFromNamedPlannerStep).  Maps step_name -> (count, last_ms).  Entries
# expire after 10 minutes of inactivity so the next lap/run isn't wrongly capped.
# Keyed by the full planner step name (same string used in tier-3 recovery).
_REPATH_COUNTS: dict[str, tuple[int, int]] = {}
_REPATH_EXPIRY_MS: int = 600_000  # 10 minutes


def _repath_count_get(step_name: str, now_ms: int) -> int:
    """Return the current re-path count for *step_name*, expiring stale entries."""
    entry = _REPATH_COUNTS.get(step_name)
    if entry is None:
        return 0
    count, last_ms = entry
    if now_ms - last_ms > _REPATH_EXPIRY_MS:
        # Stale: treat as 0 and evict so the dict doesn't grow unboundedly.
        del _REPATH_COUNTS[step_name]
        return 0
    return count


def _repath_count_increment(step_name: str, now_ms: int) -> int:
    """Increment and return the new re-path count for *step_name*."""
    count = _repath_count_get(step_name, now_ms) + 1
    _REPATH_COUNTS[step_name] = (count, now_ms)
    return count


# Module-level stuck-restart cap (mirrors _REPATH_COUNTS, independent budget). The
# net-displacement stuck-restart restarts the active planner step when the player covers
# no real ground for a while; this caps how many times per step so a truly dead spot
# can't restart-loop forever (after the cap it hands off to hard-fail -> watchdog re-lap).
_STUCK_RESTART_COUNTS: dict[str, tuple[int, int]] = {}


def _stuck_count_get(step_name: str, now_ms: int) -> int:
    entry = _STUCK_RESTART_COUNTS.get(step_name)
    if entry is None:
        return 0
    count, last_ms = entry
    if now_ms - last_ms > _REPATH_EXPIRY_MS:   # same 10-min expiry as re-path
        del _STUCK_RESTART_COUNTS[step_name]
        return 0
    return count


def _stuck_count_increment(step_name: str, now_ms: int) -> int:
    count = _stuck_count_get(step_name, now_ms) + 1
    _STUCK_RESTART_COUNTS[step_name] = (count, now_ms)
    return count


class _StuckDetector:
    """Path-index-independent stuck detection via a net-displacement bounding box.

    MIRROR of scripts/ecto_bot/stuck_detect.StuckDetector (kept in sync; the offline unit
    tests live there). While the player holds inside a ``dist``-sized box, a timer accrues;
    once it reaches ``window_ms`` of non-paused time without the box leaving ``dist``,
    update() returns True. Any frame that would grow the box past ``dist`` re-anchors it
    (= real ground covered = progress). This catches the crawl/jitter that the per-waypoint
    timeout misses (the timeout resets on every path_index advance)."""

    __slots__ = ("window_ms", "dist", "_minx", "_maxx", "_miny", "_maxy",
                 "_since_ms", "_last_ms")

    def __init__(self, window_ms: int, dist: float):
        self.window_ms = int(window_ms)
        self.dist = float(dist)
        self.reset()

    def reset(self) -> None:
        self._minx = self._maxx = None
        self._miny = self._maxy = None
        self._since_ms = None
        self._last_ms = None

    def configure(self, window_ms: int, dist: float) -> None:
        self.window_ms = int(window_ms)
        self.dist = float(dist)

    def update(self, x: float, y: float, now_ms: int, paused: bool = False) -> bool:
        if self.window_ms <= 0:
            self._last_ms = now_ms
            return False
        if paused:
            if self._since_ms is not None and self._last_ms is not None:
                self._since_ms += now_ms - self._last_ms
            self._last_ms = now_ms
            return False
        self._last_ms = now_ms
        if self._minx is None:
            self._anchor(x, y, now_ms)
            return False
        nminx, nmaxx = min(self._minx, x), max(self._maxx, x)
        nminy, nmaxy = min(self._miny, y), max(self._maxy, y)
        if (nmaxx - nminx) > self.dist or (nmaxy - nminy) > self.dist:
            self._anchor(x, y, now_ms)
            return False
        self._minx, self._maxx, self._miny, self._maxy = nminx, nmaxx, nminy, nmaxy
        return (now_ms - self._since_ms) >= self.window_ms

    def _anchor(self, x: float, y: float, now_ms: int) -> None:
        self._minx = self._maxx = x
        self._miny = self._maxy = y
        self._since_ms = now_ms


class BTMovement:
    """
    Public BT helper group for movement-first composite routines.

    Meta:
      Expose: true
      Audience: advanced
      Display: Movement
      Purpose: Group public BT routines that combine movement with targeting, interaction, and dialog flows.
      UserDescription: Built-in BT helper group for movement-driven BT routines.
      Notes: Public `PascalCase` methods in this class are discovery candidates when marked exposed.
    """
    @staticmethod
    def _as_path(pos: PointOrPath) -> list[Vec2f]:
        return PointPath.as_path(pos)

    @staticmethod
    def _build_path_tree(
        name: str,
        pos: PointOrPath,
        leaf_builder: Callable[[Vec2f], BehaviorTree],
    ) -> BehaviorTree:
        points = BTMovement._as_path(pos)
        if not points:
            return BehaviorTree(
                BehaviorTree.SucceederNode(
                    name=f"{name}EmptyPath",
                )
            )
        if len(points) == 1:
            return leaf_builder(points[0])
        return BTComposite.Sequence(
            *(leaf_builder(point) for point in points),
            name=name,
        )
        
    class _TimeoutState(TypedDict):
        started_ms: int | None
        waypoint_index: int | None
        paused_since_ms: int | None
        paused_total_ms: int
        retry_count: int
        retry_waypoint: int | None

    class _MoveState(TypedDict):
        path_gen: Any | None
        path_points: list[Point2D] | None
        path_index: int
        last_distance: float | None
        last_progress_ms: int | None
        move_issued: bool
        completed: bool
        result_state: str
        result_reason: str
        initial_map_id: int | None
        last_move_point: Point2D | None
        pause_logged: bool
        was_paused: bool
        resume_recovery_active: bool
        resume_recovery_reason: str
        resume_recovery_restart_pending: bool
        current_pause_reason: str
        last_logged_waypoint_index: int
        failure_details: dict[str, Any]
        stall_retry_count: int
        strafe_side: str
        strafe_phase: int
        strafe_active: bool
        strafe_started_ms: int | None
        strafe_duration_ms: int
        last_move_command_ms: int | None
        nudge_until_ms: int | None
        nudge_point: Point2D | None
        
    #region Move
    @staticmethod
    def Move(
        x: float,
        y: float,
        tolerance: float = 50.0,
        timeout_ms: int = 15000,
        stall_threshold_ms: int = 500,
        pause_on_combat: bool = True,
        pause_flag_key: str = "PAUSE_MOVEMENT",
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
        path_points_override: list[tuple[float, float]] | None = None,
        clear_target: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that moves the player to target coordinates using autopathing and runtime recovery logic.

        Meta:
            Expose: true
            Audience: advanced
            Display: Move
            Purpose: Move the player to target coordinates with waypoint tracking, pause handling, and timeout protection.
            UserDescription: Use this when you want a robust movement routine that can pause, recover, and report progress through the blackboard.
            Notes: Writes movement state to the blackboard and uses a parallel runtime with move, timeout, and map-transition watchers. Optionally flags all heroes to each dispatched waypoint.
        """
        state: BTMovement._MoveState = {
            "path_gen": None,
            "path_points": None,
            "path_index": 0,
            "last_distance": None,
            "last_progress_ms": None,
            "move_issued": False,
            "completed": False,
            "result_state": "",
            "result_reason": "",
            "initial_map_id": None,
            "last_move_point": None,
            "pause_logged": False,
            "was_paused": False,
            "resume_recovery_active": False,
            "resume_recovery_reason": "",
            "resume_recovery_restart_pending": False,
            "current_pause_reason": "",
            "last_logged_waypoint_index": -1,
            "failure_details": {},
            "stall_retry_count": 0,
            "strafe_side": "",
            "strafe_phase": 0,
            "strafe_active": False,
            "strafe_started_ms": None,
            "strafe_duration_ms": 500,
            "last_move_command_ms": None,
            "nudge_until_ms": None,
            "nudge_point": None,
        }

        def _reset_runtime() -> None:
            """
            Reset transient runtime movement state.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Reset Runtime Helper
                Purpose: Clear path-following and pause-related runtime state for the movement routine.
                UserDescription: Internal support routine.
                Notes: Leaves final result state alone so completion reporting can happen separately.
            """
            state["path_gen"] = None
            state["path_points"] = None
            state["path_index"] = 0
            state["last_distance"] = None
            state["last_progress_ms"] = None
            state["move_issued"] = False
            state["initial_map_id"] = None
            state["last_move_point"] = None
            state["pause_logged"] = False
            state["was_paused"] = False
            state["resume_recovery_active"] = False
            state["resume_recovery_reason"] = ""
            state["resume_recovery_restart_pending"] = False
            state["current_pause_reason"] = ""
            state["last_logged_waypoint_index"] = -1
            state["failure_details"] = {}
            state["stall_retry_count"] = 0
            state["strafe_side"] = ""
            state["strafe_phase"] = 0
            state["strafe_active"] = False
            state["strafe_started_ms"] = None
            state["strafe_duration_ms"] = 500
            state["last_move_command_ms"] = None
            state["nudge_until_ms"] = None
            state["nudge_point"] = None

        def _reset_result() -> None:
            """
            Reset completion and failure-result tracking for movement.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Reset Result Helper
                Purpose: Clear the final result bookkeeping before a new movement attempt begins.
                UserDescription: Internal support routine.
                Notes: Preserves path runtime state until the broader runtime reset runs.
            """
            state["completed"] = False
            state["result_state"] = ""
            state["result_reason"] = ""
            state["failure_details"] = {}

        def _set_blackboard(node: BehaviorTree.Node, move_state: str, reason: str = "") -> None:
            """
            Publish movement state and path details to the blackboard.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Set Blackboard Helper
                Purpose: Write the current movement status, path information, and recovery flags to the blackboard.
                UserDescription: Internal support routine.
                Notes: Updates move-state keys consumed by diagnostics, UI, and downstream BT logic.
            """
            path_points: list[Point2D] = [
                (float(path_x), float(path_y))
                for path_x, path_y in (state["path_points"] or [])
            ]
            current_waypoint: Point2D | None = None
            current_waypoint_index: int = -1
            if state["path_points"] is not None and 0 <= state["path_index"] < len(state["path_points"]):
                waypoint_x, waypoint_y = state["path_points"][state["path_index"]]
                current_waypoint = (float(waypoint_x), float(waypoint_y))
                current_waypoint_index = int(state["path_index"])

            node.blackboard["move_state"] = move_state
            node.blackboard["move_reason"] = reason
            node.blackboard["move_target"] = (x, y)
            total_points: int = len(path_points)
            node.blackboard["move_path_index"] = int(state["path_index"])
            node.blackboard["move_path_count"] = int(total_points)
            node.blackboard["move_path_points"] = path_points
            node.blackboard["move_current_waypoint"] = current_waypoint
            node.blackboard["move_current_waypoint_index"] = current_waypoint_index
            node.blackboard["move_last_move_point"] = state["last_move_point"]
            node.blackboard["move_resume_recovery_active"] = bool(state["resume_recovery_active"])
            node.blackboard["move_resume_recovery_reason"] = state["resume_recovery_reason"]
            node.blackboard["move_resume_recovery_restart_pending"] = bool(state["resume_recovery_restart_pending"])
            node.blackboard["move_current_pause_reason"] = state["current_pause_reason"]
            node.blackboard["move_stall_retry_count"] = int(state["stall_retry_count"])
            node.blackboard["move_strafe_side"] = state["strafe_side"]
            node.blackboard["move_strafe_phase"] = int(state["strafe_phase"])
            node.blackboard["move_strafe_active"] = bool(state["strafe_active"])

        def _debug_enabled(node: BehaviorTree.Node) -> bool:
            """
            Determine whether verbose movement debug logging should be active.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Debug Enabled Helper
                Purpose: Use the routine log flag to control movement debug logging.
                UserDescription: Internal support routine.
                Notes: BT.Move should only emit verbose movement logs when the caller explicitly enables logging.
            """
            return log

        def _finalize_move(node: BehaviorTree.Node, move_state: str, reason: str = "") -> None:
            """
            Finalize movement with a terminal status and publish the result.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Finalize Move Helper
                Purpose: Mark movement complete, emit final diagnostics, publish blackboard state, and reset runtime state.
                UserDescription: Internal support routine.
                Notes: Includes detailed failure diagnostics when the movement result is `failed`.
            """
            state["completed"] = True
            state["result_state"] = move_state
            state["result_reason"] = reason
            _stop_strafe()
            if move_state == "failed":
                current_pos: Point2D = Player.GetXY()
                waypoint: Point2D | None = None
                distance_to_waypoint: float | None = None
                remaining_waypoints: int = 0
                if state["path_points"] is not None and 0 <= state["path_index"] < len(state["path_points"]):
                    waypoint = state["path_points"][state["path_index"]]
                    from ...Py4GWcorelib import Utils
                    distance_to_waypoint = Utils.Distance(current_pos, waypoint)
                    remaining_waypoints = len(state["path_points"]) - state["path_index"]
                failure_details: dict[str, Any] = state.get("failure_details", {})
                _fail_log(
                    "Move",
                    (
                        f"Movement failed: reason={reason or 'unknown'}, target=({x}, {y}), "
                        f"path_index={state['path_index']}, current_pos={current_pos}, "
                        f"waypoint={waypoint}, distance_to_waypoint={distance_to_waypoint}, "
                        f"remaining_waypoints={remaining_waypoints}, move_issued={state['move_issued']}, "
                        f"resume_recovery_active={state['resume_recovery_active']}, "
                        f"resume_recovery_reason={state['resume_recovery_reason']}, "
                        f"current_pause_reason={state['current_pause_reason']}, "
                        f"failure_details={failure_details}."
                    ),
                )
            elif _debug_enabled(node):
                _log(
                    "Move",
                    f"Finalizing move with state={move_state}, reason={reason or 'none'}, path_index={state['path_index']}.",
                    message_type=Console.MessageType.Info if move_state == "finished" else Console.MessageType.Warning,
                    log=True,
                )
            _set_blackboard(node, move_state, reason)
            _reset_runtime()

        def _get_pause_reason(node: BehaviorTree.Node) -> str:
            """
            Determine whether movement should pause and why.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Get Pause Reason Helper
                Purpose: Evaluate movement pause conditions such as loot handling, death, combat, external pause flags, and casting.
                UserDescription: Internal support routine.
                Notes: Returns an empty string when movement should continue normally.
            """
            account_email: str = Player.GetAccountEmail()
            index: int
            message: Any
            index, message = GLOBAL_CACHE.ShMem.PreviewNextMessage(account_email)
            if (
                index != -1
                and message
                and message.Command == SharedCommandType.PickUpLoot
                and bool(getattr(message, "Running", False))
            ):
                return "loot_message_active"
            if Checks.Player.IsDead():
                return "player_dead"
            if pause_on_combat and bool(node.blackboard.get("COMBAT_ACTIVE", False)):
                return "combat"
            if bool(node.blackboard.get(pause_flag_key, False)):
                return "external_pause"
            if Checks.Player.IsCasting():
                return "casting"
            return ""

        def _issue_move(target_x: float, target_y: float) -> None:
            """
            Send a move command toward the current waypoint.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Issue Move Helper
                Purpose: Dispatch the low-level move command and apply small jitter when repeated move points are too similar.
                UserDescription: Internal support routine.
                Notes: Records the last issued move point so repeated nudges can avoid exact duplicates.
            """
            from ...Party import Party
            from .party import _apply_multibox_all_flag
            move_x: float = target_x
            move_y: float = target_y
            last_move_point: Point2D | None = state["last_move_point"]
            if last_move_point is not None:
                last_x, last_y = last_move_point
                if abs(move_x - last_x) <= 10 and abs(move_y - last_y) <= 10:
                    move_x += random.uniform(-10.0, 10.0)
                    move_y += random.uniform(-10.0, 10.0)
            Player.Move(move_x, move_y)
            if flag_heroes_to_waypoint and Map.IsExplorable() and Party.IsPartyLeader():
                if int(Party.GetHeroCount() or 0) > 0:
                    Party.Heroes.FlagAllHeroes(float(target_x), float(target_y))
                _apply_multibox_all_flag(float(target_x), float(target_y))
            state["last_move_point"] = (move_x, move_y)
            from ...Py4GWcorelib import Utils
            state["last_move_command_ms"] = Utils.GetBaseTimestamp()
            if log:
                if move_x != target_x or move_y != target_y:
                    _log(
                        "Move",
                        f"Moving to waypoint ({target_x}, {target_y}) with jittered point ({move_x}, {move_y}).",
                        message_type=Console.MessageType.Info,
                        log=log,
                    )
                else:
                    _log("Move", f"Moving to waypoint ({target_x}, {target_y}).", message_type=Console.MessageType.Info, log=log)

        def _get_combat_move_issue_cooldown_ms() -> int:
            player_living = Agent.GetLivingAgentByID(Player.GetAgentID())
            if player_living is None:
                return 1750

            attack_speed = float(getattr(player_living, "weapon_attack_speed", 0.0) or 0.0)
            attack_speed_modifier = float(getattr(player_living, "attack_speed_modifier", 1.0) or 1.0)
            if attack_speed <= 0.0:
                attack_speed = 1.75
            if attack_speed_modifier <= 0.0:
                attack_speed_modifier = 1.0
            return max(250, int((attack_speed / attack_speed_modifier) * 1000))

        def _try_nudge_combat_target(node: BehaviorTree.Node) -> None:
            from ..Agents import Agents as RoutinesAgents

            combat_distance = float(Range.Earshot.value)
            cached_data = node.blackboard.get("headless_heroai_cached_data")
            if cached_data is not None and hasattr(cached_data, "GetActiveScanRange"):
                try:
                    combat_distance = float(cached_data.GetActiveScanRange())
                except Exception:
                    combat_distance = float(Range.Earshot.value)

            target_id = int(RoutinesAgents.GetNearestEnemy(combat_distance) or 0)
            if target_id <= 0:
                return

            Player.ChangeTarget(target_id)
            Player.Interact(target_id, False)
            node.blackboard["move_pause_target_id"] = target_id

        def _try_issue_move(node: BehaviorTree.Node, target_x: float, target_y: float, now: int) -> bool:
            if bool(node.blackboard.get("COMBAT_ACTIVE", False)) and not pause_on_combat:
                last_move_command_ms = state["last_move_command_ms"]
                if last_move_command_ms is not None:
                    cooldown_ms = _get_combat_move_issue_cooldown_ms()
                    elapsed_ms = now - last_move_command_ms
                    if elapsed_ms < cooldown_ms:
                        _set_blackboard(node, "running", "waiting_attack_window")
                        return False

            _issue_move(target_x, target_y)
            return True

        def _stop_strafe() -> None:
            if not state["strafe_active"]:
                return

            if state["strafe_side"] == "left":
                UIManager.Keyup(ControlAction.ControlAction_StrafeLeft.value, 0)
            elif state["strafe_side"] == "right":
                UIManager.Keyup(ControlAction.ControlAction_StrafeRight.value, 0)

            state["strafe_active"] = False
            state["strafe_started_ms"] = None
            state["strafe_duration_ms"] = 500

        def _start_strafe(side: str, now: int) -> None:
            _stop_strafe()

            if side == "left":
                UIManager.Keydown(ControlAction.ControlAction_StrafeLeft.value, 0)
            else:
                UIManager.Keydown(ControlAction.ControlAction_StrafeRight.value, 0)

            state["strafe_side"] = side
            state["strafe_active"] = True
            state["strafe_started_ms"] = now
            state["strafe_duration_ms"] = random.randint(500, 1000)

        def _tick_strafe(now: int) -> bool:
            if not state["strafe_active"]:
                return False

            started_ms = state["strafe_started_ms"]
            if started_ms is None:
                _stop_strafe()
                return False

            if now - started_ms < state["strafe_duration_ms"]:
                return True

            _stop_strafe()
            return False

        def _move(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            """
            Drive the main movement execution loop.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Move Executor Helper
                Purpose: Resolve or consume path points, handle progress, pauses, retries, and completion for the movement routine.
                UserDescription: Internal support routine.
                Notes: Returns running while pathing continues, success on completion, and failure on unrecoverable movement errors.
            """
            from ...Pathing import AutoPathing
            from ...Py4GWcorelib import Utils

            now: int = Utils.GetBaseTimestamp()
            effective_tolerance: float = max(float(tolerance), 125.0) if not pause_on_combat else float(tolerance)
            if state["completed"] and state["result_state"] == "finished":
                if log:
                    _log("Move", f"Movement already finished ({state['result_reason']}).", message_type=Console.MessageType.Info, log=log)
                return BehaviorTree.NodeState.SUCCESS

            if state["completed"] and state["result_state"] == "failed":
                if log:
                    _log("Move", f"Movement already failed ({state['result_reason']}).", message_type=Console.MessageType.Warning, log=log)
                return BehaviorTree.NodeState.FAILURE

            if state["path_gen"] is None and state["path_points"] is None:
                _reset_result()
                state["initial_map_id"] = Map.GetMapID()
                if path_points_override is not None:
                    state["path_gen"] = None
                    state["path_points"] = [
                        (float(path_x), float(path_y))
                        for path_x, path_y in path_points_override
                    ]
                    state["path_index"] = 0
                    state["move_issued"] = False
                    state["last_distance"] = None
                    state["last_progress_ms"] = now
                    state["pause_logged"] = False
                    state["last_logged_waypoint_index"] = -1
                    if _debug_enabled(node):
                        _log(
                            "MoveDirect",
                            f"Starting direct move with {len(state['path_points'])} supplied points to ({x}, {y}).",
                            message_type=Console.MessageType.Info,
                            log=True,
                        )
                    _set_blackboard(node, "running")
                else:
                    state["path_gen"] = AutoPathing().get_path_to(x, y, margin=250)
                    if _debug_enabled(node):
                        _log("Move", f"Starting autopath to ({x}, {y}).", message_type=Console.MessageType.Info, log=True)
                    _set_blackboard(node, "running")

            if state["path_gen"] is not None:
                try:
                    next(state["path_gen"])
                    _set_blackboard(node, "running")
                    return BehaviorTree.NodeState.RUNNING
                except StopIteration as path_result:
                    state["path_points"] = list(path_result.value or [])
                    state["path_gen"] = None
                    state["path_index"] = 0
                    state["move_issued"] = False
                    state["last_distance"] = None
                    state["last_progress_ms"] = now
                    state["pause_logged"] = False
                    state["last_logged_waypoint_index"] = -1

                    if _debug_enabled(node):
                        _log(
                            "Move",
                            f"Autopath resolved with {len(state['path_points'])} points to ({x}, {y}).",
                            message_type=Console.MessageType.Info,
                            log=True,
                        )

                    current_pos: Point2D = Player.GetXY()
                    if Utils.Distance(current_pos, (x, y)) <= effective_tolerance:
                        if _debug_enabled(node):
                            _log("Move", "Already within tolerance of destination.", message_type=Console.MessageType.Success, log=True)
                        _finalize_move(node, "finished")
                        return BehaviorTree.NodeState.SUCCESS

                    if len(state["path_points"]) == 0:
                        if _debug_enabled(node):
                            _fail_log("Move", "Autopath returned no path points; failing because there is no path to follow.")
                        _finalize_move(node, "failed", "autopath_failed")
                        return BehaviorTree.NodeState.FAILURE

            if Checks.Player.IsDead():
                _stop_strafe()
                if log:
                    _log("Move", "Player is dead; movement remains active and waiting.", message_type=Console.MessageType.Warning, log=log)
                state["was_paused"] = True
                state["current_pause_reason"] = "player_dead"
                state["last_progress_ms"] = None
                state["last_distance"] = None
                state["move_issued"] = False
                state["last_move_point"] = None
                state["resume_recovery_active"] = False
                state["resume_recovery_reason"] = ""
                state["stall_retry_count"] = 0
                state["strafe_side"] = ""
                state["strafe_phase"] = 0
                # FIX 6a: cancel any active nudge so it never resumes after revive.
                state["nudge_until_ms"] = None
                state["nudge_point"] = None
                _set_blackboard(node, "paused", "player_dead")
                return BehaviorTree.NodeState.RUNNING

            pause_reason: str = _get_pause_reason(node)
            if pause_reason:
                _stop_strafe()
                if not state["pause_logged"] and log:
                        _log("Move", f"Movement paused due to {pause_reason}.", message_type=Console.MessageType.Info, log=log)
                if pause_reason == "combat" and not state["pause_logged"]:
                    _try_nudge_combat_target(node)
                state["pause_logged"] = True
                state["was_paused"] = True
                state["current_pause_reason"] = pause_reason
                state["last_progress_ms"] = None
                state["last_distance"] = None
                state["move_issued"] = False
                state["last_move_point"] = None
                state["resume_recovery_active"] = False
                state["resume_recovery_reason"] = ""
                state["stall_retry_count"] = 0
                state["strafe_side"] = ""
                state["strafe_phase"] = 0
                # FIX 6a: cancel any active nudge on pause so it never resumes
                # after the pause lifts (stale nudge direction is meaningless
                # post-combat since the player may have moved far during the fight).
                state["nudge_until_ms"] = None
                state["nudge_point"] = None
                _set_blackboard(node, "paused", pause_reason)
                return BehaviorTree.NodeState.RUNNING
            elif state["pause_logged"]:
                if log:
                    _log("Move", "Movement resumed.", message_type=Console.MessageType.Info, log=log)
                state["pause_logged"] = False
            if state["was_paused"]:
                state["was_paused"] = False
                state["resume_recovery_active"] = True
                state["resume_recovery_reason"] = state["current_pause_reason"]
                state["resume_recovery_restart_pending"] = True
                state["current_pause_reason"] = ""
                state["move_issued"] = False
                state["last_distance"] = None
                state["last_progress_ms"] = now
                state["last_move_point"] = None

            # GATED, default OFF: when the timeout watcher set a nudge point
            # (retry_count==2 escalation), walk toward it until nudge_until_ms
            # expires, then clear and resume normal waypoint pursuit.  The nudge
            # is honored HERE — before normal waypoint tracking — so the executor
            # doesn't stomp it by re-issuing toward the current waypoint.  When
            # the nudge expires we set move_issued=False so the executor naturally
            # re-issues toward the waypoint on the next frame (which re-seeds GW
            # pathfinding from the nudged position).  With nudge_until_ms=None
            # this entire block is skipped, leaving every existing Move caller
            # byte-for-byte unchanged.  Fully guarded so a fault never breaks
            # movement.
            if state.get("nudge_until_ms") is not None:
                try:
                    # FIX 3: if the player has already reached the current waypoint
                    # while nudging, cancel the nudge immediately and fall through to
                    # normal waypoint logic (which will advance path_index).  Guards
                    # against the nudge pulling the player back off an already-reached
                    # waypoint.  Fully guarded: a missing path / bad index leaves
                    # nudge_active=True, so we proceed to the deadline check below.
                    nudge_active: bool = True
                    try:
                        pp_chk = state["path_points"]
                        pi_chk: int = state["path_index"]
                        if pp_chk is not None and 0 <= pi_chk < len(pp_chk):
                            wp_x, wp_y = float(pp_chk[pi_chk][0]), float(pp_chk[pi_chk][1])
                            cur_p: Point2D = Player.GetXY()
                            if Utils.Distance(cur_p, (wp_x, wp_y)) <= effective_tolerance:
                                state["nudge_until_ms"] = None
                                state["nudge_point"] = None
                                nudge_active = False
                    except Exception:
                        pass
                    if nudge_active:
                        nudge_deadline: int = int(state["nudge_until_ms"])
                        if now < nudge_deadline:
                            nudge_pt: Point2D | None = state.get("nudge_point")
                            if nudge_pt is not None:
                                nx, ny = float(nudge_pt[0]), float(nudge_pt[1])
                                _issue_move(nx, ny)
                                # FIX 4: clear target during nudge (mirrors the
                                # clear_target block below that this branch bypasses).
                                if clear_target:
                                    try:
                                        if not bool(node.blackboard.get("COMBAT_ACTIVE", False)):
                                            Player.ChangeTarget(0)
                                    except Exception:
                                        pass
                                _set_blackboard(node, "running", "nudge_recovery")
                                return BehaviorTree.NodeState.RUNNING
                        # Nudge window expired: clear it and fall through to normal
                        # waypoint pursuit so the executor issues a fresh Player.Move
                        # toward the current waypoint from the new position.
                        state["nudge_until_ms"] = None
                        state["nudge_point"] = None
                        state["move_issued"] = False
                        state["last_distance"] = None
                        state["last_progress_ms"] = now
                        # FIX 6b: clear last_move_point on expiry so the next waypoint
                        # command is not jitter-suppressed by the recovery nudge point.
                        state["last_move_point"] = None
                except Exception:
                    state["nudge_until_ms"] = None
                    state["nudge_point"] = None

            # GATED, default OFF: when clear_target is set (MoveAndExitMap opts in
            # so the bot reaches a map portal with NO target), keep the player's
            # target cleared on every tick where the node is actively walking and
            # NOT in combat. Reaching this point means _get_pause_reason returned
            # "" this tick, so with pause_on_combat=True we are already out of
            # combat; the explicit COMBAT_ACTIVE guard also covers the
            # pause_on_combat=False case so HeroAI can still fight near the portal.
            # ChangeTarget(0) is always assertion-safe (target 0 is never a stale
            # agent), preventing the AvSelect crash when old-map agents despawn
            # mid-zone (Python does not tick during the loading screen, so the
            # stale target MUST be cleared before the bot touches the portal).
            # With clear_target=False this whole block is skipped, leaving every
            # existing Move caller byte-for-byte unchanged. Fully guarded so a
            # fault can never break movement.
            if clear_target:
                try:
                    if not bool(node.blackboard.get("COMBAT_ACTIVE", False)):
                        Player.ChangeTarget(0)
                except Exception:
                    pass

            if state["path_points"] is None or state["path_index"] >= len(state["path_points"]):
                if log:
                    _log("Move", "Movement finished with no remaining path points.", message_type=Console.MessageType.Success, log=log)
                _finalize_move(node, "finished")
                return BehaviorTree.NodeState.SUCCESS

            target_x, target_y = state["path_points"][state["path_index"]]
            if state["last_logged_waypoint_index"] != state["path_index"] and log:
                _log(
                    "Move",
                    f"Tracking waypoint {state['path_index'] + 1}/{len(state['path_points'])} at ({target_x}, {target_y}).",
                    message_type=Console.MessageType.Info,
                    log=log,
                )
                state["last_logged_waypoint_index"] = state["path_index"]
            current_pos: Point2D = Player.GetXY()
            current_distance: float = Utils.Distance(current_pos, (target_x, target_y))

            if pause_on_combat and _tick_strafe(now):
                _set_blackboard(node, "running", f"strafing_{state['strafe_side']}")
                return BehaviorTree.NodeState.RUNNING

            if current_distance <= effective_tolerance:
                _stop_strafe()
                state["path_index"] += 1
                state["move_issued"] = False
                state["last_distance"] = None
                state["last_progress_ms"] = now
                state["resume_recovery_active"] = False
                state["resume_recovery_reason"] = ""
                state["resume_recovery_restart_pending"] = True
                state["stall_retry_count"] = 0
                state["strafe_side"] = ""
                state["strafe_phase"] = 0
                if log:
                    _log("Move", f"Reached waypoint, advancing to index {state['path_index']}.", message_type=Console.MessageType.Info, log=log)

                if state["path_index"] >= len(state["path_points"]):
                    if log:
                        _log("Move", "Reached final destination.", message_type=Console.MessageType.Success, log=log)
                    _finalize_move(node, "finished")
                    return BehaviorTree.NodeState.SUCCESS

                target_x, target_y = state["path_points"][state["path_index"]]
                if not _try_issue_move(node, target_x, target_y, now):
                    return BehaviorTree.NodeState.RUNNING
                state["move_issued"] = True
                state["last_distance"] = Utils.Distance(Player.GetXY(), (target_x, target_y))
                state["last_progress_ms"] = now
                _set_blackboard(node, "running")
                return BehaviorTree.NodeState.RUNNING

            if not state["move_issued"]:
                _stop_strafe()
                if not _try_issue_move(node, target_x, target_y, now):
                    return BehaviorTree.NodeState.RUNNING
                state["move_issued"] = True
                state["last_distance"] = current_distance
                state["last_progress_ms"] = now
                _set_blackboard(node, "running")
                return BehaviorTree.NodeState.RUNNING

            if state["last_distance"] is None or current_distance < state["last_distance"] - 1.0:
                _stop_strafe()
                state["last_distance"] = current_distance
                state["last_progress_ms"] = now
                state["stall_retry_count"] = 0
            elif state["last_progress_ms"] is not None and now - state["last_progress_ms"] >= stall_threshold_ms:
                state["stall_retry_count"] += 1
                if log:
                    _log(
                        "Move",
                        f"No progress for {stall_threshold_ms}ms, nudging waypoint ({target_x}, {target_y}); retry {state['stall_retry_count']}.",
                        message_type=Console.MessageType.Warning,
                        log=log,
                    )
                if pause_on_combat and state["stall_retry_count"] >= 4:
                    if state["strafe_phase"] == 0:
                        chosen_side = random.choice(("left", "right"))
                        state["strafe_phase"] = 1
                        _start_strafe(chosen_side, now)
                        if log:
                            _log(
                                "Move",
                                f"Retry threshold reached; strafing {chosen_side} for {state['strafe_duration_ms']}ms before reattempting movement.",
                                message_type=Console.MessageType.Warning,
                                log=log,
                            )
                        state["stall_retry_count"] = 0
                        state["last_progress_ms"] = now
                        _set_blackboard(node, "running", f"strafing_{chosen_side}")
                        return BehaviorTree.NodeState.RUNNING
                    if state["strafe_phase"] == 1:
                        opposite_side = "right" if state["strafe_side"] == "left" else "left"
                        state["strafe_phase"] = 2
                        _start_strafe(opposite_side, now)
                        if log:
                            _log(
                                "Move",
                                f"Still stalled after post-strafe retries; strafing {opposite_side} for {state['strafe_duration_ms']}ms.",
                                message_type=Console.MessageType.Warning,
                                log=log,
                            )
                        state["stall_retry_count"] = 0
                        state["last_progress_ms"] = now
                        _set_blackboard(node, "running", f"strafing_{opposite_side}")
                        return BehaviorTree.NodeState.RUNNING
                if not _try_issue_move(node, target_x, target_y, now):
                    return BehaviorTree.NodeState.RUNNING
                state["last_progress_ms"] = now
                state["last_distance"] = current_distance

            _set_blackboard(node, "running")
            return BehaviorTree.NodeState.RUNNING

        timeout_state: BTMovement._TimeoutState = {
            "started_ms": None,
            "waypoint_index": None,
            "paused_since_ms": None,
            "paused_total_ms": 0,
            "retry_count": 0,
            "retry_waypoint": None,
        }

        # Per-move net-displacement stuck detector (configured per-frame from the
        # blackboard; disabled until options.stuck_restart_ms > 0). Survives per-waypoint
        # timeout resets (it is path_index-independent); only the fresh-execution
        # _reset_retry_budget() clears it.
        stuck_detector = _StuckDetector(0, 150.0)

        def _reset_timeout() -> None:
            """
            Reset timeout watcher state for the current waypoint.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Reset Timeout Helper
                Purpose: Clear timeout-tracking timestamps and waypoint bookkeeping for the movement timeout watcher.
                UserDescription: Internal support routine.
                Notes: Called when movement pauses, finishes, fails, or restarts from a new waypoint.
                  Does NOT touch retry_count / retry_waypoint — those survive pause frames
                  intentionally (see _reset_retry_budget for the fresh-execution reset).
            """
            timeout_state["started_ms"] = None
            timeout_state["waypoint_index"] = None
            timeout_state["paused_since_ms"] = None
            timeout_state["paused_total_ms"] = 0

        def _reset_retry_budget() -> None:
            """
            Reset the per-node retry budget for a fresh execution of the Move node.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Reset Retry Budget Helper
                Purpose: Clear retry_count and retry_waypoint so a re-run of the same Move
                  node (e.g. after loop_to_step restarts the recipe) starts with a full
                  retry budget rather than the exhausted one from the previous lap.
                UserDescription: Internal support routine.
                Notes: Called ONLY from _MoveParallelNode.reset() — the node-level reset
                  triggered when the BT infrastructure resets the node for a new execution.
                  It is NOT called from _reset_timeout(), which fires every pause frame
                  (intentional — the budget must survive pause/resume within a single
                  waypoint attempt). A mid-stall retry returns RUNNING, which does not
                  trigger node.reset(), so this function is never called during a retry.
            """
            timeout_state["retry_count"] = 0
            timeout_state["retry_waypoint"] = None
            stuck_detector.reset()

        def _timeout(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            """
            Watch the active waypoint for movement timeout conditions.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Timeout Helper
                Purpose: Fail the movement routine when waypoint progress exceeds the configured timeout budget.
                UserDescription: Internal support routine.
                Notes: Extends the timeout budget during resume recovery and ignores time spent while movement is paused.
            """
            from ...Py4GWcorelib import Utils

            if state["completed"] and state["result_state"] == "finished":
                if log:
                    _log("Move", f"Timeout watcher finished because movement succeeded ({state['result_reason']}).", message_type=Console.MessageType.Info, log=log)
                _reset_timeout()
                return BehaviorTree.NodeState.SUCCESS

            if state["completed"] and state["result_state"] == "failed":
                if log:
                    _log("Move", f"Timeout watcher finished because movement failed: {state['result_reason']}.", message_type=Console.MessageType.Info, log=log)
                _reset_timeout()
                return BehaviorTree.NodeState.SUCCESS

            # --- Net-displacement stuck-restart (GATED, default OFF) ----------------
            # Independent of the per-waypoint timeout (which resets whenever path_index
            # advances, so a crawl/jitter that churns path_index while covering no real
            # ground never trips it). Measures actual ground covered via a dist-sized
            # bounding box; after options.stuck_restart_ms of box-held time it restarts the
            # active planner step (the same restart_step_name_request endpoint as the
            # tier-3 re-path), capped per step via the module-level counter — once capped
            # it falls through to the normal hard-fail so the watchdog re-laps. Placed
            # BEFORE the pause_on_combat gate so it runs for every move. COMBAT is excluded
            # (revised 2026-06-10): a mode:kill step legitimately parks the char on a
            # waypoint to fight a pack for well over the window, and restarting can't help
            # a fight — it just re-engages the same pack, caps, and forces an expensive
            # re-lap (live: 8/8 cap-outs were current_pause_reason=combat, all normal
            # fights). So the window only accrues while the char is NOT fighting/dead/
            # knocked — i.e. a true movement/pathing wedge. Genuine combat-pins fall to
            # the 300s watchdog backstop. Fully guarded.
            try:
                _stuck_ms: int = int(node.blackboard.get("stuck_restart_ms", 0) or 0)
                if (_stuck_ms > 0 and not state["completed"]
                        and state["path_points"] is not None
                        and 0 <= state["path_index"] < len(state["path_points"])):
                    _stuck_dist: float = float(node.blackboard.get("stuck_restart_dist", 150.0) or 150.0)
                    stuck_detector.configure(_stuck_ms, _stuck_dist)
                    _snow: int = Utils.GetBaseTimestamp()
                    _spos = Player.GetXY()
                    _cant_move: bool = False
                    try:
                        _cant_move = (bool(node.blackboard.get("COMBAT_ACTIVE", False))
                                      or bool(Checks.Player.IsDead())
                                      or bool(Checks.Player.IsKnockedDown()))
                    except Exception:
                        _cant_move = False
                    if stuck_detector.update(float(_spos[0]), float(_spos[1]), int(_snow), _cant_move):
                        stuck_detector.reset()
                        _sname: str = str(node.blackboard.get("current_step_name", "") or "")
                        STUCK_CAP: int = 2
                        _scount: int = _stuck_count_get(_sname, _snow) if _sname else STUCK_CAP
                        if _sname and _scount < STUCK_CAP:
                            _snew: int = _stuck_count_increment(_sname, _snow)
                            node.blackboard["restart_step_name_request"] = _sname
                            try:
                                _fail_log(
                                    "Move",
                                    f"Stuck-restart: no net progress (< {int(_stuck_dist)}u in "
                                    f"{_stuck_ms}ms) on step '{_sname}'; restarting step "
                                    f"(attempt {_snew}/{STUCK_CAP}).",
                                )
                            except Exception:
                                pass
                            _reset_timeout()
                            return BehaviorTree.NodeState.RUNNING
                        # Cap hit (or no step name): hand off by HARD-FAILING the move now,
                        # so the planner step fails and the watchdog re-laps. Must not fall
                        # through to the `if not pause_on_combat` RUNNING gate below (and the
                        # path_index-resetting timeout never fires on a crawl), or a dead spot
                        # would re-detect every window forever instead of handing off.
                        try:
                            _fail_log(
                                "Move",
                                f"Stuck-restart: cap {_scount}/{STUCK_CAP} reached on step "
                                f"'{_sname}' (or no step name); hard-failing the step.",
                            )
                        except Exception:
                            pass
                        _finalize_move(node, "failed", "stuck_restart_cap")
                        _reset_timeout()
                        return BehaviorTree.NodeState.FAILURE
            except Exception:
                pass

            if not pause_on_combat:
                _reset_timeout()
                return BehaviorTree.NodeState.RUNNING

            pause_reason: str = _get_pause_reason(node)
            is_paused: bool = bool(pause_reason)

            # GATED, default OFF: when the recipe sets
            # options.pause_timeouts_in_combat == true (mirrored onto the shared
            # blackboard by the runner), also treat the frame as PAUSED for
            # timeout purposes whenever the player CANNOT move — COMBAT_ACTIVE,
            # knocked down, or dead. The existing _get_pause_reason only pauses on
            # combat (and only with pause_on_combat) and on death; a knockdown
            # gauntlet that flickers COMBAT_ACTIVE false would otherwise keep
            # accruing the budget and time the step out mid-fight. With the gate
            # absent/false this whole block is skipped, leaving the default path
            # byte-for-byte unchanged. Fully guarded so a fault can never break
            # the timeout watcher.
            if not is_paused:
                try:
                    if bool(node.blackboard.get("pause_timeouts_in_combat", False)) and (
                        bool(node.blackboard.get("COMBAT_ACTIVE", False))
                        or Checks.Player.IsKnockedDown()
                        or Checks.Player.IsDead()
                    ):
                        is_paused = True
                except Exception:
                    pass

            now: int = Utils.GetBaseTimestamp()

            if is_paused:
                _reset_timeout()
                return BehaviorTree.NodeState.RUNNING

            if state["path_points"] is None or state["path_index"] >= len(state["path_points"]):
                return BehaviorTree.NodeState.RUNNING

            if timeout_state["waypoint_index"] != state["path_index"]:
                timeout_state["started_ms"] = now
                timeout_state["waypoint_index"] = state["path_index"]
                timeout_state["paused_since_ms"] = None
                timeout_state["paused_total_ms"] = 0
                return BehaviorTree.NodeState.RUNNING

            if timeout_state["started_ms"] is None:
                timeout_state["started_ms"] = now
                timeout_state["waypoint_index"] = state["path_index"]
                return BehaviorTree.NodeState.RUNNING

            if state["resume_recovery_restart_pending"]:
                timeout_state["started_ms"] = now
                timeout_state["waypoint_index"] = state["path_index"]
                timeout_state["paused_since_ms"] = None
                timeout_state["paused_total_ms"] = 0
                state["resume_recovery_restart_pending"] = False
                return BehaviorTree.NodeState.RUNNING

            RECOVERY_FACTOR: int = 3
            elapsed_ms: int = now - cast(int, timeout_state["started_ms"]) - timeout_state["paused_total_ms"]
            effective_timeout_ms: int = timeout_ms * RECOVERY_FACTOR if state["resume_recovery_active"] else timeout_ms
            if effective_timeout_ms > 0 and elapsed_ms >= effective_timeout_ms:
                # GATED, default OFF: when the recipe sets options.move_timeout_retries > 0
                # (mirrored onto the shared blackboard by the runner), grant a bounded
                # number of fresh timeout budgets per waypoint before falling through to
                # the hard-fail path below. With the key absent/0, this entire block is
                # skipped and behavior is BYTE-FOR-BYTE the existing hard-fail.
                # retry_count / retry_waypoint live in timeout_state but are NOT touched by
                # _reset_timeout() (which only writes started_ms / waypoint_index /
                # paused_since_ms / paused_total_ms), so the per-waypoint budget survives
                # the pause calls that fire every frame while is_paused is True.
                try:
                    max_retries: int = 0
                    try:
                        max_retries = int(node.blackboard.get("move_timeout_retries", 0) or 0)
                    except Exception:
                        max_retries = 0
                    if max_retries > 0:
                        # Per-waypoint budget keyed on path_index; resets only on genuine
                        # forward progress (path_index advancing), not on pause/resume.
                        if timeout_state.get("retry_waypoint") != state["path_index"]:
                            timeout_state["retry_count"] = 0
                            timeout_state["retry_waypoint"] = state["path_index"]
                        if timeout_state["retry_count"] < max_retries:
                            timeout_state["retry_count"] += 1
                            rc: int = timeout_state["retry_count"]
                            # --- Tier 1: passive clear (original behavior) ---------
                            # Clear a possible HeroAI corpse/stale-target lock.
                            # ChangeTarget(0) is assertion-safe per GW AvSelect notes.
                            try:
                                Player.ChangeTarget(0)
                            except Exception:
                                pass

                            # --- Tier 2: active nudge back along the path ----------
                            # GATED: only when rc == 2 AND max_retries >= 2.
                            # Computes a nudge point ~200 units BACK along the path
                            # (toward the previous waypoint, or away from the current
                            # waypoint if there is none) and arms the executor-honored
                            # nudge mechanism for up to 2 500 ms so the player actually
                            # walks there before resuming the waypoint.  The nudge point
                            # is stored in state so _move handles it directly; fire-and-
                            # forget Player.Move alone would be stomped by the next
                            # executor frame.  With rc != 2 or max_retries < 2 the
                            # entire nudge block is a no-op, leaving tier-1 behaviour
                            # unchanged.  Fully guarded so a fault can never break
                            # movement.
                            if rc == 2 and max_retries >= 2:
                                try:
                                    NUDGE_DIST: float = 200.0
                                    NUDGE_MS: int = 2500
                                    cur_pos: Point2D = Player.GetXY()
                                    cur_x, cur_y = float(cur_pos[0]), float(cur_pos[1])
                                    nudge_x: float = cur_x
                                    nudge_y: float = cur_y
                                    pi: int = state["path_index"]
                                    pp = state["path_points"]
                                    # FIX 5: only nudge when there IS a previous waypoint
                                    # (pi > 0).  With pi == 0 there is no meaningful
                                    # "back along the path" direction, so a blind
                                    # away-from-target nudge could walk the player further
                                    # from the goal.  Fall back to tier-1 (passive retry)
                                    # instead.
                                    if pp is not None and pi > 0 and pi - 1 < len(pp):
                                        # Walk back toward previous waypoint.
                                        prev_x, prev_y = float(pp[pi - 1][0]), float(pp[pi - 1][1])
                                        dx, dy = prev_x - cur_x, prev_y - cur_y
                                        dist = (dx * dx + dy * dy) ** 0.5
                                        if dist > 1.0:
                                            scale = NUDGE_DIST / dist
                                            nudge_x = cur_x + dx * scale
                                            nudge_y = cur_y + dy * scale
                                        else:
                                            nudge_x, nudge_y = prev_x, prev_y
                                        state["nudge_until_ms"] = now + NUDGE_MS
                                        state["nudge_point"] = (nudge_x, nudge_y)
                                        try:
                                            _fail_log(
                                                "Move",
                                                f"Movement timeout recovery {rc}/{max_retries} on "
                                                f"path_index={state['path_index']} "
                                                f"(nudge to ({nudge_x:.0f}, {nudge_y:.0f}) "
                                                f"for {NUDGE_MS}ms, then resuming waypoint).",
                                            )
                                        except Exception:
                                            pass
                                    else:
                                        # pi == 0 or no path: no previous waypoint;
                                        # treat as tier-1 (passive retry only).
                                        try:
                                            _fail_log(
                                                "Move",
                                                f"Movement timeout recovery {rc}/{max_retries} on "
                                                f"path_index={state['path_index']} "
                                                f"(recovery 2/{max_retries}: no previous waypoint; passive retry).",
                                            )
                                        except Exception:
                                            pass
                                except Exception:
                                    # Nudge computation failed: fall back to tier-1 log.
                                    try:
                                        _fail_log(
                                            "Move",
                                            f"Movement timeout recovery {rc}/{max_retries} on "
                                            f"path_index={state['path_index']} "
                                            f"(nudge compute failed, cleared target, extending budget {timeout_ms}ms).",
                                        )
                                    except Exception:
                                        pass

                            # --- Tier 3: full re-path (restart the same recipe step) -
                            # GATED: only when rc >= 3 AND rc == max_retries (last
                            # chance before the budget is exhausted).  Writing
                            # restart_step_name_request causes the planner to re-enter
                            # the SAME step from scratch via AutoPathing from the
                            # current position — effectively a fresh path solve.
                            #
                            # Infinite-loop guard: the planner restart calls
                            # _MoveParallelNode.reset() which calls _reset_retry_budget(),
                            # so retry_count resets to 0 and the step WOULD re-escalate
                            # again on the next wedge.  We cap this with a blackboard
                            # counter keyed by step name: "move_repath_count_<step>"
                            # (survives the node reset because it lives on the shared
                            # blackboard, not in timeout_state).  Cap = 2 re-paths per
                            # step per run. A re-pathed step that wedges again on retry
                            # 3 finds the cap hit and falls through to hard-fail instead
                            # of looping forever.  The counter is never cleared within
                            # a run; it only resets when the recipe restarts via
                            # loop_to_step (which rebuilds the runner and resets the
                            # blackboard) or on a new run.
                            _tier3_hard_fail: bool = False
                            if rc >= 3 and max_retries >= 3 and rc == max_retries:
                                try:
                                    step_name: str = str(node.blackboard.get("current_step_name", "") or "")
                                    # FIX 2: use module-level dict instead of blackboard so
                                    # the cap survives RestartFromNamedPlannerStep clears.
                                    REPATH_CAP: int = 2
                                    repath_count: int = _repath_count_get(step_name, now) if step_name else REPATH_CAP
                                    if step_name and repath_count < REPATH_CAP:
                                        new_count = _repath_count_increment(step_name, now)
                                        node.blackboard["restart_step_name_request"] = step_name
                                        try:
                                            _fail_log(
                                                "Move",
                                                f"Movement timeout recovery {rc}/{max_retries} on "
                                                f"path_index={state['path_index']} "
                                                f"(re-pathing step '{step_name}', "
                                                f"repath attempt {new_count}/{REPATH_CAP}).",
                                            )
                                        except Exception:
                                            pass
                                        # Grant a fresh budget; the node reset from the
                                        # planner restart will also call _reset_retry_budget.
                                        timeout_state["started_ms"] = now
                                        timeout_state["paused_total_ms"] = 0
                                        timeout_state["paused_since_ms"] = None
                                        return BehaviorTree.NodeState.RUNNING
                                    # Cap hit or no step name: mark for hard-fail below.
                                    try:
                                        _fail_log(
                                            "Move",
                                            f"Movement timeout recovery {rc}/{max_retries} on "
                                            f"path_index={state['path_index']} "
                                            f"(re-path cap reached ({repath_count}/{REPATH_CAP}) or "
                                            f"no step name; hard-failing).",
                                        )
                                    except Exception:
                                        pass
                                    _tier3_hard_fail = True
                                except Exception:
                                    _tier3_hard_fail = True

                            # Tiers 1 and 2 always get a fresh budget and return RUNNING.
                            # Tier-3 that successfully re-pathed already returned above.
                            # Only reach here for rc<3 (tiers 1/2) or rc>=3 but rc<
                            # max_retries (intermediate beyond-3 retries that act like
                            # tier-1) — all get a fresh budget unless tier-3 hit its cap.
                            if not _tier3_hard_fail:
                                # Emit tier-1 log only when no tier-2 nudge was already
                                # logged above (tier-2 logs inside its own block).
                                if not (rc == 2 and max_retries >= 2):
                                    try:
                                        _fail_log(
                                            "Move",
                                            f"Movement timeout recovery {rc}/{max_retries} on "
                                            f"path_index={state['path_index']} "
                                            f"(cleared target, extending budget {timeout_ms}ms).",
                                        )
                                    except Exception:
                                        pass
                                # Grant a fresh budget for this waypoint and keep going.
                                timeout_state["started_ms"] = now
                                timeout_state["paused_total_ms"] = 0
                                timeout_state["paused_since_ms"] = None
                                return BehaviorTree.NodeState.RUNNING
                            # _tier3_hard_fail=True: budget exhausted — fall through.
                    # max_retries == 0 or budget exhausted — fall through to hard-fail below.
                except Exception:
                    pass
                # (hard-fail path — unchanged when disabled or budget exhausted)
                current_pos: Point2D = Player.GetXY()
                waypoint: Point2D | None = None
                distance_to_waypoint: float | None = None
                if state["path_points"] is not None and 0 <= state["path_index"] < len(state["path_points"]):
                    waypoint = state["path_points"][state["path_index"]]
                    distance_to_waypoint = Utils.Distance(current_pos, waypoint)
                state["failure_details"] = {
                    "timeout_elapsed_ms": int(elapsed_ms),
                    "timeout_budget_ms": int(effective_timeout_ms),
                    "base_timeout_ms": int(timeout_ms),
                    "paused_total_ms": int(timeout_state["paused_total_ms"]),
                    "paused_since_ms": timeout_state["paused_since_ms"],
                    "resume_recovery_active": bool(state["resume_recovery_active"]),
                    "resume_recovery_reason": state["resume_recovery_reason"],
                    "current_pause_reason": state["current_pause_reason"],
                    "current_pos": current_pos,
                    "current_waypoint": waypoint,
                    "distance_to_waypoint": distance_to_waypoint,
                }
                _fail_log(
                    "Move",
                    (
                        f"Movement timed out after {elapsed_ms}ms on path_index={state['path_index']} "
                        f"(budget={effective_timeout_ms}ms, base_timeout={timeout_ms}ms, "
                        f"paused_total={timeout_state['paused_total_ms']}ms, "
                        f"resume_recovery_active={state['resume_recovery_active']}, "
                        f"resume_recovery_reason='{state['resume_recovery_reason']}', "
                        f"current_pause_reason='{state['current_pause_reason']}', "
                        f"current_pos={current_pos}, "
                        f"waypoint={waypoint}, distance_to_waypoint={distance_to_waypoint})."
                    ),
                )
                _finalize_move(node, "failed", "timeout")
                _reset_timeout()
                return BehaviorTree.NodeState.FAILURE

            return BehaviorTree.NodeState.RUNNING

        def _map_transition(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            """
            Detect successful completion through map loading or map change.

            Meta:
                Expose: false
                Audience: advanced
                Display: Internal Map Transition Helper
                Purpose: Finish the movement routine when map loading begins or the map id changes after movement starts.
                UserDescription: Internal support routine.
                Notes: Treats temporary map invalidity as a wait condition rather than an immediate failure.
            """
            if state["completed"] and state["result_state"] == "finished":
                return BehaviorTree.NodeState.SUCCESS

            if state["completed"] and state["result_state"] == "failed":
                return BehaviorTree.NodeState.SUCCESS

            current_map_id: int = Map.GetMapID()
            initial_map_id: int = int(state["initial_map_id"] or 0)
            map_loading: bool = Map.IsMapLoading()
            map_changed: bool = (
                initial_map_id != 0
                and current_map_id != 0
                and current_map_id != initial_map_id
            )

            if map_loading or map_changed:
                reason = "map_loading" if map_loading else "map_changed"
                if _debug_enabled(node):
                    _log(
                        "Move",
                        f"Movement finished successfully due to {reason}.",
                        message_type=Console.MessageType.Info,
                        log=True,
                    )
                _finalize_move(node, "finished", reason)
                return BehaviorTree.NodeState.SUCCESS

            if not Checks.Map.MapValid():
                if _debug_enabled(node):
                    _log(
                        "Move",
                        "Map is temporarily invalid during movement; waiting without finalizing move.",
                        message_type=Console.MessageType.Info,
                        log=True,
                    )
                return BehaviorTree.NodeState.RUNNING

            return BehaviorTree.NodeState.RUNNING

        move_node = BehaviorTree.ConditionNode(
            name="MoveExecutor",
            condition_fn=lambda node: _move(node),
        )
        timeout_node = BehaviorTree.ConditionNode(
            name="MoveTimeout",
            condition_fn=lambda node: _timeout(node),
        )
        map_transition_node = BehaviorTree.ConditionNode(
            name="MoveMapTransition",
            condition_fn=lambda node: _map_transition(node),
        )
        class _MoveParallelNode(BehaviorTree.ParallelNode):
            def reset(self) -> None:
                super().reset()
                _reset_runtime()
                _reset_result()
                _reset_timeout()
                _reset_retry_budget()

        tree: _MoveParallelNode = _MoveParallelNode(
            name="Move",
            children=[move_node, timeout_node, map_transition_node],
        )
        return BehaviorTree(tree)

    @staticmethod
    def MoveDirect(
        path_points: list[Vec2f],
        tolerance: float = 50.0,
        timeout_ms: int = 15000,
        stall_threshold_ms: int = 500,
        pause_on_combat: bool = True,
        pause_flag_key: str = "PAUSE_MOVEMENT",
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that follows caller-supplied waypoints using the same movement runtime as `Move`.

        Meta:
            Expose: true
            Audience: advanced
            Display: Move Direct
            Purpose: Follow a supplied waypoint list using the same movement runtime as `Move`.
            UserDescription: Use this when you already have a path and want the BT mover to follow it directly.
            Notes: Fails immediately on an empty waypoint list and otherwise forwards to `Move` with `path_points_override`.
        """
        if not path_points:
            return BehaviorTree(
                BehaviorTree.FailerNode(
                    name="MoveDirectEmptyPath",
                )
            )

        final_x, final_y = path_points[-1].x, path_points[-1].y
        return BTMovement.Move(
            x=float(final_x),
            y=float(final_y),
            tolerance=tolerance,
            timeout_ms=timeout_ms,
            stall_threshold_ms=stall_threshold_ms,
            pause_on_combat=pause_on_combat,
            pause_flag_key=pause_flag_key,
            flag_heroes_to_waypoint=flag_heroes_to_waypoint,
            log=log,
            path_points_override=[
                (float(path_point.x), float(path_point.y))
                for path_point in path_points
            ],
        )
        
    @staticmethod
    def MoveAndKill(
        coords: Vec2f,
        clear_area_radius: float = Range.Spirit.value,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        timeout_ms: int = 0,
    ) -> BehaviorTree:
        from .agents import BTAgents

        effective_timeout: int = int(timeout_ms) if timeout_ms and timeout_ms > 0 else 15000
        return BTComposite.Sequence(
            BTMovement.Move(
                x=coords.x,
                y=coords.y,
                timeout_ms=effective_timeout,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
            ),
            BTAgents.ClearEnemiesInArea(x=coords.x, y=coords.y, radius=clear_area_radius),
            name="MoveAndKill",
        )

        

    @staticmethod
    def _move_to_model_id(
        modelID_or_encStr: int | str,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build an internal support tree that resolves an agent by model id and moves to its coordinates.

        Meta:
          Expose: false
          Audience: advanced
          Display: Internal Move To Model ID Helper
          Purpose: Resolve an agent by model id and compose the movement subtree used by public movement routines.
          UserDescription: Internal support routine.
          Notes: Stores the resolved agent id and coordinates on the blackboard before delegating to `BTPlayer.Move`.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        def _move_to_resolved_agent(node: BehaviorTree.Node):
            """
            Convert the resolved model-id lookup result into a concrete move subtree.

            Meta:
              Expose: false
              Audience: advanced
              Display: Internal Move To Resolved Agent Helper
              Purpose: Read the resolved agent id from the blackboard, store coordinates, and build the move subtree.
              UserDescription: Internal support routine.
              Notes: Returns a failing tree when no agent id has been resolved yet.
            """
            agent_id = int(node.blackboard.get("result", 0) or 0)
            if agent_id == 0:
                return BehaviorTree(BehaviorTree.FailerNode(name="MoveToModelIDMissingAgent"))

            agent_x, agent_y = Agent.GetXY(agent_id)
            node.blackboard["resolved_agent_id"] = agent_id
            node.blackboard["resolved_agent_xy"] = (agent_x, agent_y)
            return BTMovement.Move(
                x=agent_x,
                y=agent_y,
                tolerance=Range.Adjacent.value,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            )

        return BehaviorTree(
            BehaviorTree.SequenceNode(
                name="MoveToModelID",
                children=[
                    BehaviorTree.SubtreeNode(
                        name="GetAgentIDByModelIDSubtree",
                        subtree_fn=lambda node: BTAgents.GetAgentIDByModelID(modelID_or_encStr, log=log),
                    ),
                    BehaviorTree.SubtreeNode(
                        name="MoveToResolvedAgentXYSubtree",
                        subtree_fn=_move_to_resolved_agent,
                    ),
                ],
            )
        )

    @staticmethod
    def MoveAndTarget(
        x: float,
        y: float,
        target_distance: float = Range.Adjacent.value,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that moves to coordinates and then targets the nearest NPC.

        Meta:
          Expose: true
          Audience: beginner
          Display: Move And Target
          Purpose: Move to a location and then target a nearby NPC.
          UserDescription: Use this when you want to walk somewhere first and then acquire a nearby NPC target.
          Notes: Combines the player move routine with the nearest-NPC targeting routine.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        return BTCompositeHelpers.move_and_target(
            move_tree=BTMovement.Move(
                x=x,
                y=y,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetNearestNPC(distance=target_distance, log=log),
        )

    @staticmethod
    def MovePath(
        pos: PointOrPath,
        pause_on_combat: bool = True,
        tolerance: float = DEFAULT_MOVE_TOLERANCE,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
        timeout_ms: int = 0,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path of one or more points.

        Meta:
          Expose: true
          Audience: beginner
          Display: Move Path
          Purpose: Move through a path of world coordinates in order.
          UserDescription: Use this when you want to walk through multiple points instead of a single destination.
          Notes: A single point collapses to one move step; an empty path succeeds immediately.
            When timeout_ms > 0 it overrides the default 15 000 ms per-waypoint budget.
        """
        from .player import BTPlayer

        effective_timeout: int = int(timeout_ms) if timeout_ms and timeout_ms > 0 else 15000
        return BTMovement._build_path_tree(
            "MovePath",
            pos,
            lambda point: BTMovement.Move(
                x=point.x,
                y=point.y,
                tolerance=tolerance,
                timeout_ms=effective_timeout,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
        )

    @staticmethod
    def MoveTargetAndInteract(
        x: float,
        y: float,
        target_distance: float = Range.Nearby.value,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that moves to coordinates, targets a nearby NPC, and interacts.

        Meta:
          Expose: true
          Audience: beginner
          Display: Move Target And Interact
          Purpose: Move to a location, target a nearby NPC, and interact with it.
          UserDescription: Use this when you want to travel to an area and immediately interact with a nearby NPC.
          Notes: Uses the nearest-NPC target search after movement before calling player interaction.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        return BTCompositeHelpers.move_target_and_interact(
            move_tree=BTMovement.Move(
                x=x,
                y=y,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetNearestNPC(distance=target_distance, log=log),
            log=log,
        )

    @staticmethod
    def MoveAndKillPath(
        pos: PointOrPath,
        clear_area_radius: float = Range.Spirit.value,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        until_clear: bool = False,
        until_clear_range: float = 1200.0,
        until_clear_settle_ms: int = 2000,
        timeout_ms: int = 0,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path and clears enemies around each point.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move And Kill Path
          Purpose: Walk through path points and clear enemies around each point.
          UserDescription: Use this when a route should advance point by point while clearing nearby enemies.
          Notes: A single point collapses to the existing move-and-kill routine. When until_clear is set the whole path short-circuits to SUCCESS once combat has been engaged and no live enemies remain within range for a settle window.
            When timeout_ms > 0 it overrides the default 15 000 ms per-waypoint budget.
        """
        from .player import BTPlayer

        effective_timeout: int = int(timeout_ms) if timeout_ms and timeout_ms > 0 else 0
        kill_path = BTMovement._build_path_tree(
            "MoveAndKillPath",
            pos,
            lambda point: BTMovement.MoveAndKill(
                coords=point,
                clear_area_radius=clear_area_radius,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                timeout_ms=effective_timeout,
            ),
        )

        if not until_clear:
            return kill_path

        # Early-exit wrapper that spans the WHOLE path. A Selector ticks the
        # guard before the kill-path each tick: while the guard FAILs the path
        # keeps advancing, and the moment the guard returns SUCCESS the Selector
        # short-circuits SUCCESS (the remaining waypoints / "victory laps" are
        # skipped). The guard only succeeds once combat has been ENGAGED at
        # least once during this route AND zero live enemies remain within
        # range, sustained for a settle window so a mid-fight lull won't trip it.
        guard_state: dict[str, Any] = {"engaged": False, "clear_since_ms": None}

        def _until_clear_guard(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            try:
                from ...Py4GWcorelib import Utils
                from ...AgentArray import AgentArray

                # (a) track that combat has started at some point on this route.
                if bool(node.blackboard.get("COMBAT_ACTIVE", False)):
                    guard_state["engaged"] = True

                if not guard_state["engaged"]:
                    guard_state["clear_since_ms"] = None
                    return BehaviorTree.NodeState.FAILURE

                # (b) count LIVE enemies (hp > 0, not a corpse) within range.
                live_near = 0
                try:
                    enemies = AgentArray.GetEnemyArray()
                    if enemies:
                        enemies = AgentArray.Filter.ByDistance(
                            enemies, Player.GetXY(), until_clear_range
                        )
                        for eid in enemies:
                            try:
                                if Agent.IsAlive(eid) and not Agent.IsDead(eid):
                                    live_near += 1
                            except Exception:
                                pass
                except Exception:
                    # On any enemy-scan fault, treat as "not clear" so we never
                    # exit the route early on bad data.
                    guard_state["clear_since_ms"] = None
                    return BehaviorTree.NodeState.FAILURE

                now = int(Utils.GetBaseTimestamp())
                if live_near > 0:
                    guard_state["clear_since_ms"] = None
                    return BehaviorTree.NodeState.FAILURE

                # Zero live enemies: start / continue the settle timer.
                if guard_state["clear_since_ms"] is None:
                    guard_state["clear_since_ms"] = now
                    return BehaviorTree.NodeState.FAILURE

                if now - int(guard_state["clear_since_ms"]) >= int(until_clear_settle_ms):
                    return BehaviorTree.NodeState.SUCCESS
                return BehaviorTree.NodeState.FAILURE
            except Exception:
                # Any unexpected fault must not break movement: fall through to
                # the kill-path by reporting "not yet clear".
                return BehaviorTree.NodeState.FAILURE

        return BehaviorTree(
            BehaviorTree.SelectorNode(
                name="MoveAndKillPathUntilClear",
                children=[
                    BehaviorTree.ActionNode(
                        action_fn=_until_clear_guard,
                        name="MoveAndKillPathUntilClearGuard",
                    ),
                    kill_path,
                ],
            )
        )

    @staticmethod
    def MoveAndTargetPath(
        pos: PointOrPath,
        target_distance: float = Range.Adjacent.value,
        move_tolerance: float = DEFAULT_MOVE_TOLERANCE,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path and targets the nearest NPC at the final point.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move And Target Path
          Purpose: Walk through path points and then target a nearby NPC at the final point.
          UserDescription: Use this when you want multi-point movement before targeting an NPC near the destination.
          Notes: Intermediate points only move; targeting happens at the final point.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        points = BTMovement._as_path(pos)
        if not points:
            return BehaviorTree(BehaviorTree.SucceederNode(name="MoveAndTargetPathEmptyPath"))
        final_point = points[-1]
        return BTComposite.Sequence(
            *[
                BTMovement.Move(
                    x=point.x,
                    y=point.y,
                    tolerance=move_tolerance,
                    pause_on_combat=pause_on_combat,
                    flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                    log=False,
                )
                for point in points
            ],
            BTAgents.TargetNearestNPCXY(
                x=final_point.x,
                y=final_point.y,
                distance=target_distance,
                log=log,
            ),
            name="MoveAndTargetPath",
        )

    @staticmethod
    def MoveAndTargetGadgetPath(
        pos: PointOrPath,
        target_distance: float = Range.Adjacent.value,
        move_tolerance: float = DEFAULT_MOVE_TOLERANCE,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path and targets the nearest gadget at the final point.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move And Target Gadget Path
          Purpose: Walk through path points and then target a nearby gadget at the final point.
          UserDescription: Use this when you want multi-point movement before targeting a gadget near the destination.
          Notes: Intermediate points only move; gadget targeting happens at the final point.
        """
        from .agents import BTAgents

        points = BTMovement._as_path(pos)
        if not points:
            return BehaviorTree(BehaviorTree.SucceederNode(name="MoveAndTargetGadgetPathEmptyPath"))
        final_point = points[-1]
        return BTComposite.Sequence(
            *[
                BTMovement.Move(
                    x=point.x,
                    y=point.y,
                    tolerance=move_tolerance,
                    pause_on_combat=pause_on_combat,
                    flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                    log=False,
                )
                for point in points
            ],
            BTAgents.TargetNearestGadgetXY(
                x=final_point.x,
                y=final_point.y,
                distance=target_distance,
                log=log,
            ),
            name="MoveAndTargetGadgetPath",
        )

    @staticmethod
    def MoveTargetAndInteractPath(
        pos: PointOrPath,
        target_distance: float = Range.Area.value,
        move_tolerance: float = DEFAULT_MOVE_TOLERANCE,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path, targets a nearby NPC at the final point, and interacts.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target And Interact Path
          Purpose: Walk through path points and then target and interact with a nearby NPC at the destination.
          UserDescription: Use this when an NPC interaction requires moving through multiple points first.
          Notes: Intermediate points only move; targeting and interaction happen at the final point.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        points = BTMovement._as_path(pos)
        if not points:
            return BehaviorTree(BehaviorTree.SucceederNode(name="MoveTargetAndInteractPathEmptyPath"))
        final_point = points[-1]
        return BTComposite.Sequence(
            *[
                BTMovement.Move(
                    x=point.x,
                    y=point.y,
                    tolerance=move_tolerance,
                    pause_on_combat=pause_on_combat,
                    flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                    log=False,
                )
                for point in points
            ],
            BTAgents.TargetNearestNPCXY(
                x=final_point.x,
                y=final_point.y,
                distance=target_distance,
                log=log,
            ),
            BTPlayer.InteractTarget(log=log),
            BTPlayer.Wait(250, log=False),
            name="MoveTargetAndInteractPath",
        )

    @staticmethod
    def MoveTargetInteractAndDialog(
        x: float,
        y: float,
        target_distance: float = Range.Nearby.value,
        dialog_id: str | int = 0,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that moves, targets, interacts, and sends a dialog id.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target Interact And Dialog
          Purpose: Move to a location, interact with a nearby NPC, and send a dialog id.
          UserDescription: Use this when an interaction flow needs both travel and a follow-up dialog selection.
          Notes: Sends a manual dialog id after the interaction succeeds.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        return BTCompositeHelpers.move_target_interact_and_dialog(
            move_tree=BTMovement.Move(
                x=x,
                y=y,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetNearestNPC(distance=target_distance, log=log),
            dialog_id=dialog_id,
            log=log,
        )

    @staticmethod
    def MoveTargetInteractAndDialogPath(
        pos: PointOrPath,
        dialog_id: str | int,
        target_distance: float = Range.Nearby.value,
        move_tolerance: float = DEFAULT_MOVE_TOLERANCE,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path, targets a nearby NPC at the final point, interacts, and sends a dialog id.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target Interact And Dialog Path
          Purpose: Walk through path points and then interact with a nearby NPC using a dialog id.
          UserDescription: Use this when an NPC dialog interaction needs multi-point movement first.
          Notes: Intermediate points only move; targeting, interaction, and dialog happen at the final point.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        points = BTMovement._as_path(pos)
        if not points:
            return BehaviorTree(BehaviorTree.SucceederNode(name="MoveTargetInteractAndDialogPathEmptyPath"))
        final_point = points[-1]
        return BTComposite.Sequence(
            *[
                BTMovement.Move(
                    x=point.x,
                    y=point.y,
                    tolerance=move_tolerance,
                    pause_on_combat=pause_on_combat,
                    flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                    log=False,
                )
                for point in points
            ],
            BTAgents.TargetNearestNPCXY(
                x=final_point.x,
                y=final_point.y,
                distance=target_distance,
                log=log,
            ),
            BTPlayer.InteractTarget(log=log),
            BTPlayer.Wait(250, log=False),
            BTPlayer.SendDialog(dialog_id=dialog_id, log=log),
            name="MoveTargetInteractAndDialogPath",
        )

    @staticmethod
    def MoveTargetInteractAndAutomaticDialog(
        x: float,
        y: float,
        target_distance: float = Range.Nearby.value,
        button_number: int = 0,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that moves, targets, interacts, and sends an automatic dialog button.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target Interact And Automatic Dialog
          Purpose: Move to a location, interact with a nearby NPC, and press an automatic dialog button.
          UserDescription: Use this when an interaction flow requires choosing a visible dialog button after traveling.
          Notes: Waits for the dialog state and then sends the requested button index.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        return BTCompositeHelpers._interact_and_automatic_dialog(
            move_tree=BTMovement.Move(
                x=x,
                y=y,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetNearestNPC(distance=target_distance, log=log),
            button_number=button_number,
            log=log,
        )

    @staticmethod
    def MoveTargetInteractAndAutomaticDialogPath(
        pos: PointOrPath,
        button_number: int = 0,
        target_distance: float = Range.Nearby.value,
        move_tolerance: float = DEFAULT_MOVE_TOLERANCE,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that walks a path, targets a nearby NPC at the final point, interacts, and presses an automatic dialog button.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target Interact And Automatic Dialog Path
          Purpose: Walk through path points and then interact with a nearby NPC using an automatic dialog choice.
          UserDescription: Use this when a visible dialog button selection needs multi-point movement first.
          Notes: Intermediate points only move; targeting, interaction, and automatic dialog happen at the final point.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        points = BTMovement._as_path(pos)
        if not points:
            return BehaviorTree(BehaviorTree.SucceederNode(name="MoveTargetInteractAndAutomaticDialogPathEmptyPath"))
        final_point = points[-1]
        return BTComposite.Sequence(
            *[
                BTMovement.Move(
                    x=point.x,
                    y=point.y,
                    tolerance=move_tolerance,
                    pause_on_combat=pause_on_combat,
                    flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                    log=False,
                )
                for point in points
            ],
            BTAgents.TargetNearestNPCXY(
                x=final_point.x,
                y=final_point.y,
                distance=target_distance,
                log=log,
            ),
            BTPlayer.InteractTarget(log=log),
            BTPlayer.Wait(250, log=False),
            BTPlayer.SendAutomaticDialog(button_number=button_number, log=log),
            name="MoveTargetInteractAndAutomaticDialogPath",
        )

    @staticmethod
    def DialogAtXY(
        x: float,
        y: float,
        dialog_id: int | str,
        target_distance: float = 200.0,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that targets the nearest NPC around coordinates, interacts, and sends a dialog id.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Dialog At XY
          Purpose: Interact with the nearest NPC around coordinates and send a dialog id.
          UserDescription: Use this when you are already in place and only need to target, interact, and send dialog.
          Notes: This does not include movement.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        return BTComposite.Sequence(
            BTAgents.TargetNearestNPCXY(x=x, y=y, distance=target_distance, log=log),
            BTPlayer.InteractTarget(log=log),
            BTPlayer.Wait(250, log=False),
            BTPlayer.SendDialog(dialog_id=dialog_id, log=log),
            name="DialogAtXY",
        )

    @staticmethod
    def InteractWithGadgetAtXY(
        x: float,
        y: float,
        target_distance: float = 200.0,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that targets the nearest gadget around coordinates and interacts.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Interact With Gadget At XY
          Purpose: Interact with the nearest gadget around coordinates.
          UserDescription: Use this when you are already in place and only need to target and interact with a gadget.
          Notes: This does not include movement.
        """
        from .agents import BTAgents
        from .player import BTPlayer

        return BTComposite.Sequence(
            BTAgents.TargetNearestGadgetXY(x=x, y=y, distance=target_distance, log=log),
            BTPlayer.InteractTarget(log=log),
            BTPlayer.Wait(250, log=False),
            name="InteractWithGadgetAtXY",
        )

    @staticmethod
    def MoveAndExitMap(
        x: float,
        y: float,
        target_map_id: int = 0,
        target_map_name: str = "",
        move_tolerance: float = DEFAULT_MOVE_TOLERANCE,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that moves to coordinates and waits until the requested map loads.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move And Exit Map
          Purpose: Move to an exit point and wait for the target map to load.
          UserDescription: Use this when crossing a portal or zone line should transition into a known map.
          Notes: Accepts either a target map id or a target map name.
        """
        from .map import BTMap
        from .player import BTPlayer

        resolved_map_id = BTMap._resolve_map_id(target_map_id, target_map_name)
        # GUARD (fork edit): if the party is ALREADY on the target map when this
        # exit step begins, skip the Move entirely. This happens when HeroAI or
        # combat drags the player through the portal during the preceding
        # kill-path / wait, so the exit step starts in the destination instance.
        # The Move would then chase a source-map coordinate that doesn't exist
        # here and wedge forever: exit routes run with pause_on_combat=False,
        # which DISABLES the move timeout (Move._timeout short-circuits), so the
        # step can never self-recover. WaitforMapLoad already returns SUCCESS
        # immediately when on the target map, so jumping straight to it is the
        # correct outcome ("exit to map X while already on X" == done).
        move_or_already_arrived = BehaviorTree.SelectorNode(
            name="MoveToExitOrAlreadyArrived",
            children=[
                BehaviorTree.ConditionNode(
                    name="AlreadyOnTargetMap",
                    condition_fn=lambda node, mid=resolved_map_id: bool(
                        mid != 0 and Map.IsMapIDMatch(Map.GetMapID(), mid)
                    ),
                ),
                BehaviorTree.SubtreeNode(
                    name="MoveToExitPoint",
                    subtree_fn=lambda node: BTMovement.Move(
                        x=x,
                        y=y,
                        tolerance=move_tolerance,
                        pause_on_combat=pause_on_combat,
                        flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                        log=log,
                        clear_target=True,
                    ),
                ),
            ],
        )
        return BTComposite.Sequence(
            move_or_already_arrived,
            BTMap.WaitforMapLoad(
                map_id=resolved_map_id,
            ),
            name="MoveAndExitMap",
        )

    @staticmethod
    def MoveAndTargetByModelID(
        modelID_or_encStr: int | str,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that resolves an agent by model id, moves to it, and targets it.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move And Target By Model ID
          Purpose: Resolve an agent by model id, move to its position, and target it.
          UserDescription: Use this when you know the model id of the agent you want to approach and target.
          Notes: Resolves the current agent id dynamically before movement and targeting.
        """
        from .agents import BTAgents

        return BTCompositeHelpers.move_and_target(
            move_tree=BTMovement._move_to_model_id(
                modelID_or_encStr=modelID_or_encStr,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetAgentByModelID(modelID_or_encStr=modelID_or_encStr, log=log),
        )

    @staticmethod
    def MoveTargetAndInteractByModelID(
        modelID_or_encStr: int | str,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that resolves an agent by model id, moves to it, and interacts.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target And Interact By Model ID
          Purpose: Resolve an agent by model id, move to it, target it, and interact.
          UserDescription: Use this when you want a direct approach-and-interact flow for a known model id.
          Notes: Uses the shared model-id resolver before running the interaction sequence.
        """
        from .agents import BTAgents

        return BTCompositeHelpers.move_target_and_interact(
            move_tree=BTMovement._move_to_model_id(
                modelID_or_encStr=modelID_or_encStr,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetAgentByModelID(modelID_or_encStr=modelID_or_encStr, log=log),
            log=log,
        )

    @staticmethod
    def MoveTargetInteractAndDialogByModelID(
        modelID_or_encStr: int | str,
        dialog_id: str | int = 0,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that resolves an agent by model id, moves to it, interacts, and sends a dialog id.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target Interact And Dialog By Model ID
          Purpose: Resolve an agent by model id, approach it, and send a dialog id after interaction.
          UserDescription: Use this when a known model id requires a move, interaction, and a dialog response.
          Notes: Sends the manual dialog id after the interaction succeeds.
        """
        from .agents import BTAgents

        return BTCompositeHelpers.move_target_interact_and_dialog(
            move_tree=BTMovement._move_to_model_id(
                modelID_or_encStr=modelID_or_encStr,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetAgentByModelID(modelID_or_encStr=modelID_or_encStr, log=log),
            dialog_id=dialog_id,
            log=log,
        )

    @staticmethod
    def MoveTargetInteractAndAutomaticDialogByModelID(
        modelID_or_encStr: int | str,
        button_number: int = 0,
        pause_on_combat: bool = True,
        flag_heroes_to_waypoint: bool = False,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a tree that resolves an agent by model id, moves to it, interacts, and presses an automatic dialog button.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Move Target Interact And Automatic Dialog By Model ID
          Purpose: Resolve an agent by model id, approach it, and send an automatic dialog choice.
          UserDescription: Use this when a known model id requires a move, interaction, and a visible dialog button selection.
          Notes: Uses the automatic dialog routine after the interaction succeeds.
        """
        from .agents import BTAgents

        return BTCompositeHelpers._interact_and_automatic_dialog(
            move_tree=BTMovement._move_to_model_id(
                modelID_or_encStr=modelID_or_encStr,
                pause_on_combat=pause_on_combat,
                flag_heroes_to_waypoint=flag_heroes_to_waypoint,
                log=log,
            ),
            target_tree=BTAgents.TargetAgentByModelID(modelID_or_encStr=modelID_or_encStr, log=log),
            button_number=button_number,
            log=log,
        )
