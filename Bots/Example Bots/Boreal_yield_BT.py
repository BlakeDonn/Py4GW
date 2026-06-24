"""
Boreal Yield Chest Runner -- BehaviorTree rewrite.

A faithful port of "Boreal Bot 3.0 YIELD" (Bots/Example Bots/Boreal_yield.py) from the legacy
coroutine/FSM stack to the current BottingTree + RoutinesBT (`BT`) behavior-tree stack.

Each lap:
  1. Travel to Boreal Station.
  2. Load the profession-appropriate A/x runner skillbar.
  3. Pre-run checks: A/x (or x/A) build, >= 1 free inventory slot, >= 1 lockpick. Any miss -> stop.
  4. Run out into Ice Cliff Chasms.
  5. Sweep the search path until a chest comes into range, open it (lockpick dialog), and loot it.
  6. Repeat.

A parallel "Speed Buffs" service keeps Dwarven Stability + Dash up and casts I Am Unstoppable near
Frozen Aloes (snare break). That service is the BT equivalent of the legacy parallel SkillHandler
coroutine.

Headless HeroAI is kept DISABLED on purpose: this is a solo speed-runner that runs PAST everything,
so movement uses pause_on_combat=False and the chest drop is looted explicitly.
"""

import os
import json
import time

import Py4GW
from Py4GWCoreLib import *
from Py4GWCoreLib.BottingTree import BottingTree
from Py4GWCoreLib.py4gwcorelib_src.BehaviorTree import BehaviorTree
from Py4GWCoreLib.routines_src.BehaviourTrees import BT

MODULE_NAME = "Boreal Bot BT (YIELD)"

# region config (verbatim from the legacy bot)
PATH_EXIT_OUTPOST = [(8180.0, -27084.0), (4790.0, -27870.0)]
PATH_SEARCH_CHEST = [
    (2928, -24873), (2724, -22040), (-371, -20086), (-3294, -18164),
    (-5267, -14941), (-5297, -11045), (-1969, -12627), (1165, -14245), (4565, -15956),
]
CHEST_SCAN_RANGE = 2500
LOOT_SCAN_RANGE = 1320.0  # ~Spellcast; covers chest drops (LootItems also auto-walks to each)
ALOE_PLAYER_NUMBER = 6489  # Frozen Aloe -> cast I Am Unstoppable to break its snare
USE_HARD_MODE = True  # switch the party to Hard Mode in the outpost before each run

# A/x runner templates keyed by PRIMARY profession (verbatim from the legacy bot).
SKILL_TEMPLATES = {
    "Warrior":      "OQcAQ3lTQ0kAAAAAAAAAAA",
    "Ranger":       "OgcAQ3lTQ0kAAAAAAAAAAA",
    "Monk":         "OwcAQ3lTQ0kAAAAAAAAAAA",
    "Necromancer":  "OAdAQ3lTQ0kAAAAAAAAAAA",
    "Mesmer":       "OQdAQ3lTQ0kAAAAAAAAAAA",
    "Elementalist": "OgdAQ3lTQ0kAAAAAAAAAAA",
    "Assassin":     "OwBAQ3lTQ0kAAAAAAAAAAA",
    "Ritualist":    "OAeAQ3lTQ0kAAAAAAAAAAA",
    "Paragon":      "OQeAQ3lTQ0kAAAAAAAAAAA",
    "Dervish":      "OgeAQ3lTQ0kAAAAAAAAAAA",
}
# endregion


# region logging
def _log(message, message_type=None):
    try:
        ConsoleLog(MODULE_NAME, message, message_type or Console.MessageType.Info, log=True)
    except Exception:
        pass


def _log_node(message):
    def _fn():
        _log(message)
        return BehaviorTree.NodeState.SUCCESS

    return BehaviorTree.ActionNode(name=f"Log: {message}", action_fn=_fn, aftercast_ms=0)


# Durable per-account JSONL flight log so this run can be read back offline (the in-game console
# is not persisted). One JSON record per event; flushed+fsynced each line so a hard crash still
# leaves the last event on disk. File: <projects>/Logs/boreal_bot/<ts>_<account>.jsonl
_log_file_path = None


def _account_tag():
    try:
        email = Player.GetAccountEmail() or "unknown"
    except Exception:
        email = "unknown"
    return "".join(ch if ch.isalnum() else "_" for ch in email)


def _ensure_log_file():
    global _log_file_path
    if _log_file_path is None:
        try:
            log_dir = os.path.join(Py4GW.Console.get_projects_path(), "Logs", "boreal_bot")
            os.makedirs(log_dir, exist_ok=True)
            _log_file_path = os.path.join(log_dir, f"{time.strftime('%Y%m%d_%H%M%S')}_{_account_tag()}.jsonl")
            _log(f"Flight log: {_log_file_path}")
        except Exception:
            _log_file_path = ""  # disable file logging if the path can't be created
    return _log_file_path


def _event(event, msg=None, to_console=True, **fields):
    """Write one event to the flight log (and, by default, the console)."""
    if to_console:
        _log(msg if msg else (f"{event}: {fields}" if fields else event))
    path = _ensure_log_file()
    if not path:
        return
    try:
        record = {"t": time.strftime("%H:%M:%S"), "lap": _lap_count, "event": event}
        if msg:
            record["msg"] = msg
        record.update(fields)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        pass


def _event_node(event, msg=None, **fields):
    def _fn():
        _event(event, msg=msg, **fields)
        return BehaviorTree.NodeState.SUCCESS

    return BehaviorTree.ActionNode(name=f"Event: {event}", action_fn=_fn, aftercast_ms=0)
# endregion


# region lap / loot observability + rarity control
_lap_count = 0
_rarity_setup_logged = False
_stop_requested = ""   # set to a reason string to cleanly Stop the bot after the current tick
_was_dead = False      # edge-detect player death for the flight log


def _lap_marker(node=None):
    global _lap_count
    _lap_count += 1
    _event("lap_start", msg=f"===== Lap {_lap_count} =====")
    return BehaviorTree.NodeState.SUCCESS


def _rarity_of(item_id):
    try:
        if Item.Rarity.IsGreen(item_id):
            return "Green"
        if Item.Rarity.IsGold(item_id):
            return "Gold"
        if Item.Rarity.IsPurple(item_id):
            return "Purple"
        if Item.Rarity.IsBlue(item_id):
            return "Blue"
        if Item.Rarity.IsWhite(item_id):
            return "White"
    except Exception:
        pass
    return "?"


def _scan_ground_items(radius=LOOT_SCAN_RANGE):
    found = []
    if not Routines.Checks.Map.MapValid():
        return found
    try:
        items = AgentArray.Filter.ByDistance(AgentArray.GetItemArray(), Player.GetXY(), radius)
        for agent_id in items:
            data = Agent.GetItemAgentByID(agent_id)
            if data is None:
                continue
            found.append((agent_id, data.item_id, _rarity_of(data.item_id)))
    except Exception:
        pass
    return found


def _rarity_counts(items):
    counts = {}
    for _agent_id, _item_id, rarity in items:
        counts[rarity] = counts.get(rarity, 0) + 1
    return counts


def _rarity_summary(items):
    counts = _rarity_counts(items)
    return " ".join(f"{rarity}:{count}" for rarity, count in counts.items()) or "none"


def _ensure_loot_rarities(node=None):
    """Force the valuable rarities ON so the bot grabs them regardless of the base loot filter."""
    global _rarity_setup_logged
    try:
        loot_config = LootConfig()
        for attr in ("loot_purples", "loot_golds", "loot_greens", "loot_gold_coins"):
            if hasattr(loot_config, attr):
                setattr(loot_config, attr, True)
        if not _rarity_setup_logged:
            _log("Loot filter: forcing purple/gold/green/coin pickup for this bot.")
            _rarity_setup_logged = True
    except Exception:
        pass
    return BehaviorTree.NodeState.SUCCESS


def _log_drops(node):
    items = _scan_ground_items()
    node.blackboard["boreal_drops_before"] = len(items)
    _event(
        "chest_opened",
        msg=f"Chest opened - {len(items)} drop(s): {_rarity_summary(items)}",
        drops=len(items),
        rarities=_rarity_counts(items),
    )
    return BehaviorTree.NodeState.SUCCESS


def _log_loot_result(node):
    remaining = _scan_ground_items()
    before = int(node.blackboard.get("boreal_drops_before", 0) or 0)
    free_slots = GLOBAL_CACHE.Inventory.GetFreeSlotCount()
    grabbed = max(0, before - len(remaining))
    if remaining:
        msg = f"Loot done - grabbed {grabbed}, LEFT {len(remaining)} ({_rarity_summary(remaining)}); free slots {free_slots}"
        _log(msg, Console.MessageType.Warning)  # warning colour in-game
        _event("loot_done", msg=msg, to_console=False,
               grabbed=grabbed, left=len(remaining), remaining=_rarity_counts(remaining), free_slots=free_slots)
    else:
        _event("loot_done",
               msg=f"Loot done - grabbed {grabbed}; nothing left behind; free slots {free_slots}",
               grabbed=grabbed, left=0, free_slots=free_slots)
    return BehaviorTree.NodeState.SUCCESS
# endregion


# region predicates (safe every frame; native agent/gadget reads are gated on MapValid)
def _map_ready():
    return Routines.Checks.Map.MapValid()


def _in_explorable():
    # Run/Open steps must only act in Ice Cliff Chasms. If a restart lands us in the outpost, this
    # fails fast (-> step skips) instead of letting MoveDirect hang on out-of-map waypoints.
    return Routines.Checks.Map.MapValid() and Routines.Checks.Map.IsExplorable()


def _chest_in_range():
    if not Routines.Checks.Map.MapValid():
        return False
    return Routines.Agents.GetNearestChest(CHEST_SCAN_RANGE) != 0


def _aloe_near():
    if not Routines.Checks.Map.MapValid():
        return False
    for enemy_id in (AgentArray.GetEnemyArray() or []):
        if Agent.GetPlayerNumber(enemy_id) == ALOE_PLAYER_NUMBER:
            return True
    return False


def _pre_run_checks(node=None):
    global _stop_requested
    primary, secondary = Agent.GetProfessionNames(Player.GetAgentID())
    if primary != "Assassin" and secondary != "Assassin":
        _log("This bot requires an A/x or x/A build (needs the Assassin skills). Halting.", Console.MessageType.Error)
        _event("pre_check_fail", reason="not_assassin", to_console=False)
        _stop_requested = "not_assassin"
        return BehaviorTree.NodeState.FAILURE
    if GLOBAL_CACHE.Inventory.GetFreeSlotCount() < 1:
        _log("No free inventory slots. Halting.", Console.MessageType.Error)
        _event("pre_check_fail", reason="inventory_full", to_console=False)
        _stop_requested = "inventory_full"
        return BehaviorTree.NodeState.FAILURE
    if GLOBAL_CACHE.Inventory.GetModelCount(ModelID.Lockpick) < 1:
        _log("No lockpicks in inventory. Halting.", Console.MessageType.Error)
        _event("pre_check_fail", reason="no_lockpicks", to_console=False)
        _stop_requested = "no_lockpicks"
        return BehaviorTree.NodeState.FAILURE
    _log("Pre-run checks passed.")
    return BehaviorTree.NodeState.SUCCESS
# endregion


# region small composition helpers
def _move_path(points, **kwargs):
    """BT.Movement.Move over an explicit (x, y) waypoint list (no autopath, plain tuples)."""
    last_x, last_y = points[-1]
    return BT.Movement.Move(
        x=float(last_x),
        y=float(last_y),
        path_points_override=[(float(x), float(y)) for x, y in points],
        **kwargs,
    )


def _skip_on_fail(child, name):
    """Wrap a tree so FAILURE -> SUCCESS (RUNNING/SUCCESS pass through). Keeps a soft step from
    failing the whole lap (only the pre-run checks are allowed to stop the bot)."""
    return BehaviorTree(
        BehaviorTree.SelectorNode(
            name=name,
            children=[child, BehaviorTree.SucceederNode(name=f"{name}: skip")],
        )
    )
# endregion


# region chest open
def _move_to_chest(node):
    chest_id = int(node.blackboard.get("nearest_chest_id", 0) or 0)
    if chest_id == 0 or not Agent.IsValid(chest_id):
        return BehaviorTree(BehaviorTree.FailerNode(name="ChestGone"))
    chest_x, chest_y = Agent.GetXY(chest_id)
    return BT.Movement.Move(x=float(chest_x), y=float(chest_y), tolerance=150.0, pause_on_combat=False)


def _interact_chest(node):
    chest_id = int(node.blackboard.get("nearest_chest_id", 0) or 0)
    if chest_id == 0:
        return BehaviorTree.NodeState.FAILURE
    Player.Interact(chest_id, False)
    return BehaviorTree.NodeState.SUCCESS


def _send_lockpick_dialog(node=None):
    Player.SendDialog(2)  # locked-chest "use a lockpick" option
    return BehaviorTree.NodeState.SUCCESS
# endregion


# region phase trees
def _request_hard_mode(node=None):
    try:
        GLOBAL_CACHE.Party.SetHardMode()  # leader-only, outpost-only; no-op if already HM / not unlocked
        _event("hard_mode", state="requesting", msg="Requesting Hard Mode...")
    except Exception:
        pass
    return BehaviorTree.NodeState.SUCCESS


def _ensure_hard_mode_tree():
    # In the outpost: switch to Hard Mode before exiting. Always ends SUCCESS so it never blocks the
    # lap: already-HM short-circuits; if HM is not unlocked we log it and run Normal Mode instead.
    return BehaviorTree(BehaviorTree.SelectorNode(name="EnsureHardMode", children=[
        BehaviorTree.ConditionNode(name="AlreadyHardMode", condition_fn=lambda: GLOBAL_CACHE.Party.IsHardMode()),
        BehaviorTree.SequenceNode(name="SwitchToHardMode", children=[
            BehaviorTree.ConditionNode(name="HardModeUnlocked", condition_fn=lambda: GLOBAL_CACHE.Party.IsHardModeUnlocked()),
            BehaviorTree.ActionNode(name="RequestHardMode", action_fn=_request_hard_mode, aftercast_ms=750),
            BehaviorTree.WaitUntilNode(
                name="WaitHardMode",
                condition_fn=lambda: GLOBAL_CACHE.Party.IsHardMode(),
                throttle_interval_ms=200,
                timeout_ms=8000,
            ),
            _event_node("hard_mode", state="active", msg="Hard Mode active"),
        ]),
        _event_node("hard_mode", state="unavailable", msg="Hard Mode unavailable - running Normal Mode"),
    ]))


def _setup_tree():
    children = [
        BottingTree.DisableHeroAITree(),  # solo speed-runner: keep headless HeroAI off
        _log_node("Traveling to Boreal Station"),
        BT.Map.TravelToOutpost(outpost_id=outpost_name_to_id["Boreal Station"]),
    ]
    if USE_HARD_MODE:
        children.append(_ensure_hard_mode_tree())  # swap to Hard Mode while still in the outpost
    children.extend([
        BT.Skills.LoadSkillbarFromMap(
            {profession: [(None, template)] for profession, template in SKILL_TEMPLATES.items()},
            default_template="",
        ),
        BehaviorTree.ActionNode(name="PreRunChecks", action_fn=_pre_run_checks, aftercast_ms=0),
    ])
    return BehaviorTree(BehaviorTree.SequenceNode(name="Setup", children=children))


def _exit_tree():
    return _skip_on_fail(
        BehaviorTree(BehaviorTree.SequenceNode(name="ExitOutpost", children=[
            _log_node("Exiting outpost"),
            _move_path(PATH_EXIT_OUTPOST, pause_on_combat=False),
            BT.Map.WaitforMapLoad(map_id=explorable_name_to_id["Ice Cliff Chasms"], timeout=30000),
            _event_node("entered_explorable", msg="Entered Ice Cliff Chasms"),
        ])),
        name="ExitOutpostSafe",
    )


def _run_to_chest_tree():
    # ChoiceNode re-evaluates from the top every tick, so ChestInRange is re-checked each frame
    # while MoveDirect resumes -- i.e. "follow the search path until a chest is in range".
    return _skip_on_fail(
        BehaviorTree(BehaviorTree.SequenceNode(name="RunToChest", children=[
            BehaviorTree.ConditionNode(name="InExplorable", condition_fn=_in_explorable),
            _log_node("Searching for chest"),
            BehaviorTree.ChoiceNode(name="WalkUntilChest", children=[
                BehaviorTree.ConditionNode(name="ChestInRange", condition_fn=_chest_in_range),
                _move_path(PATH_SEARCH_CHEST, pause_on_combat=False),
            ]),
        ])),
        name="RunToChestSafe",
    )


def _open_chest_tree():
    return _skip_on_fail(
        BehaviorTree(BehaviorTree.SequenceNode(name="OpenChest", children=[
            BehaviorTree.ConditionNode(name="InExplorable", condition_fn=_in_explorable),
            BehaviorTree.ConditionNode(name="ChestInRange", condition_fn=_chest_in_range),
            _event_node("chest_found", msg="Chest found - moving in to open it"),
            BT.Agents.TargetNearestChest(CHEST_SCAN_RANGE),
            BehaviorTree.SubtreeNode(name="MoveToChest", subtree_fn=_move_to_chest),
            BehaviorTree.ActionNode(name="InteractChest", action_fn=_interact_chest, aftercast_ms=700),
            BehaviorTree.ActionNode(name="UseLockpickDialog", action_fn=_send_lockpick_dialog, aftercast_ms=700),
            BehaviorTree.WaitForTimeNode(duration_ms=1200, name="WaitForDrops"),
            BehaviorTree.ActionNode(name="EnsureLootRarities", action_fn=_ensure_loot_rarities, aftercast_ms=0),
            BehaviorTree.ActionNode(name="LogDrops", action_fn=_log_drops, aftercast_ms=0),
            # LootItems blocks (RUNNING) until drops are picked up / gone / 8s timeout, so the lap
            # can't teleport back to town mid-pickup; it walks to each item and is DC-safe-throttled.
            BT.Items.LootItems(distance=LOOT_SCAN_RANGE, timeout_ms=8000),
            BehaviorTree.ActionNode(name="LogLootResult", action_fn=_log_loot_result, aftercast_ms=0),
        ])),
        name="OpenChestSafe",
    )
# endregion


# region main routine + parallel buff service
def _lap_start_tree():
    return BehaviorTree(BehaviorTree.ActionNode(name="LapMarker", action_fn=_lap_marker, aftercast_ms=0))


def _cooldown_tree():
    return BehaviorTree(BehaviorTree.WaitForTimeNode(duration_ms=1000, name="Lap Cooldown"))


def _get_steps():
    # Named planner steps + repeat=True. SetNamedPlannerSteps auto-attaches the built-in
    # PartyWipeRecoveryService, but we SUPPRESS it (see _death_recovery_service) because it restarts
    # from the step the player DIED on, which then hangs in the outpost. Our own Death Recovery service
    # gets us home (return-to-outpost or shrine-res travel) and restarts cleanly from the first step
    # ("Lap Start"). Naming the steps is what makes that restart-by-name possible; it also matters
    # because a Move node only PAUSES (never aborts) on player-dead, so a death needs an explicit rescue.
    return [
        ("Lap Start", _lap_start_tree),
        ("Setup", _setup_tree),
        ("Exit Outpost", _exit_tree),
        ("Run To Chest", _run_to_chest_tree),
        ("Open Chest", _open_chest_tree),
        ("Cooldown", _cooldown_tree),
    ]


def _speed_buff_service():
    dwarven_stability = GLOBAL_CACHE.Skill.GetID("Dwarven_Stability")
    dash = GLOBAL_CACHE.Skill.GetID("Dash")
    i_am_unstoppable = GLOBAL_CACHE.Skill.GetID("I_Am_Unstoppable")
    # A Sequence of skip-wrapped casts attempts all three each pass (the skip turns a not-ready
    # cast's FAILURE into SUCCESS so the next cast is still tried), with the cast aftercast acting
    # as the inter-skill delay -- a 1:1 of the legacy parallel SkillHandler.
    upkeep = BehaviorTree.SequenceNode(name="Speed Buff Upkeep", children=[
        _skip_on_fail(BT.Skills.CastSkillID(dwarven_stability, aftercast_delay=250), "CastDwarvenStability"),
        _skip_on_fail(BT.Skills.CastSkillID(dash, aftercast_delay=100), "CastDash"),
        _skip_on_fail(
            BehaviorTree(BehaviorTree.SequenceNode(name="AloeSnareBreak", children=[
                BehaviorTree.ConditionNode(name="AloeNear", condition_fn=_aloe_near),
                BT.Skills.CastSkillID(i_am_unstoppable, aftercast_delay=100),
            ])),
            name="CastIAmUnstoppable",
        ),
    ])
    # THE LOG-SPAM FIX: BottingTree logs "Upkeep tree '<name>' returned SUCCESS." on every terminal
    # return. The buff Sequence completed (SUCCESS) every single frame -> console flood. Wrapping it
    # in RepeaterForever still ticks the casts each frame but keeps the service node RUNNING (no log).
    return BehaviorTree(BehaviorTree.RepeaterForeverNode(child=upkeep, name="Speed Buff Service"))


def _death_recovery_service():
    # Our own death recovery. It must cover BOTH ways a death ends in this farm:
    #   1. A true party-defeat (whole party dead, "Return to Outpost" available) -> Party.ReturnToOutpost().
    #   2. A solo death that the area RESURRECTS at a resurrection shrine -- which is what Ice Cliff Chasms
    #      actually does (LIVE 2026-06-22): the player comes back ALIVE deep in the explorable. There is no
    #      "defeat", so ReturnToOutpost is a no-op; the only way home is to TRAVEL (Map.Travel -- the same
    #      call Setup's TravelToOutpost uses under the hood).
    # THE BUG this fixes: the old version stood down the instant the player stopped being dead
    # (IsDead -> False). On a shrine res that fired immediately, leaving the bot alive at the shrine,
    # stuck ("sitting at the res shrine after dying"). FIX: once recovery is armed, stay active until we
    # are ACTUALLY back in the outpost -- a resurrection does not cancel recovery, it just switches the
    # escape action from ReturnToOutpost (still dead) to Travel (alive again). Then restart the planner
    # cleanly from "Lap Start". Every stage is logged so a failed recovery stays diagnosable.
    # (We also suppress the built-in PartyWipeRecoveryService, which restarts from the died-on step and
    # then hangs in the outpost.)
    state = {"dead_since_ms": 0.0, "last_action_ms": 0.0, "active": False,
             "returns": 0, "was_dead": False, "outpost_id": None}

    def _tick(node):
        node.blackboard["party_wipe_recovery_suppressed"] = True  # we own death recovery
        try:
            if not Routines.Checks.Map.MapValid():
                return BehaviorTree.NodeState.RUNNING
            if state["outpost_id"] is None:
                try:
                    state["outpost_id"] = int(outpost_name_to_id["Boreal Station"])
                except Exception:
                    state["outpost_id"] = 0
            now = time.monotonic() * 1000.0
            if Routines.Checks.Map.IsOutpost():
                if state["active"]:
                    _event("recovery_done", returns=state["returns"],
                           msg=f"Back in outpost after {state['returns']} attempt(s); restarting lap")
                    node.blackboard["restart_step_name_request"] = "Lap Start"
                    state.update({"active": False, "dead_since_ms": 0.0, "returns": 0, "was_dead": False})
                return BehaviorTree.NodeState.RUNNING
            # --- in an explorable ---
            dead = bool(Routines.Checks.Player.IsDead())
            if not state["active"]:
                # Not recovering yet: arm only on a confirmed death that has had 3s to settle (lets a
                # res scroll / instant shrine-res resolve before we abandon the lap).
                if not dead:
                    state["dead_since_ms"] = 0.0
                    return BehaviorTree.NodeState.RUNNING
                if state["dead_since_ms"] == 0.0:
                    state["dead_since_ms"] = now
                    return BehaviorTree.NodeState.RUNNING
                if now - state["dead_since_ms"] < 3000:
                    return BehaviorTree.NodeState.RUNNING
                state["active"] = True
                state["was_dead"] = True
                _event("recovery", msg="Died in explorable -> heading back to outpost")
            # Recovery is ACTIVE and we are still out in the explorable. Drive home every ~2.5s until
            # IsOutpost. A shrine resurrection (dead -> False) must NOT stand us down; it just means we
            # switch from ReturnToOutpost to Travel -- and we fire that travel immediately, not after a
            # full interval, so we leave before re-aggroing and dying again.
            if state["was_dead"] and not dead:
                state["last_action_ms"] = 0.0  # just resurrected -> travel home this tick
            state["was_dead"] = dead
            if now - state["last_action_ms"] >= 2500:
                state["last_action_ms"] = now
                state["returns"] += 1
                if dead:
                    GLOBAL_CACHE.Party.ReturnToOutpost()  # true defeat: accept the return-to-outpost
                    action = "return_to_outpost"
                elif state["outpost_id"] > 0:
                    Map.Travel(state["outpost_id"])  # resurrected at a shrine: travel home
                    action = "travel"
                else:
                    action = "no_outpost_id"
                _event("recovery_attempt", to_console=False,
                       attempt=state["returns"], action=action, dead=dead)
            return BehaviorTree.NodeState.RUNNING
        except Exception:
            return BehaviorTree.NodeState.RUNNING

    return BehaviorTree(BehaviorTree.ConditionNode(name="DeathRecovery", condition_fn=_tick))
# endregion


# region runtime + window
bot = None
window_module = ImGui.WindowModule(
    MODULE_NAME,
    window_name=MODULE_NAME,
    window_size=(320, 150),
    window_flags=PyImGui.WindowFlags.AlwaysAutoResize,
)


def _ensure_bot():
    global bot
    if bot is None:
        bot = BottingTree.Create(bot_name=MODULE_NAME, pause_on_combat=False, auto_loot=False)
        bot.SetHeroAIStateLogging(False)  # silence the periodic "Headless HeroAI is disabled." console line
        bot.SetServiceTrees([  # set BEFORE named steps so the built-in wipe-recovery appends, not replaces
            ("Speed Buffs", _speed_buff_service),
            ("Death Recovery", _death_recovery_service),
        ])
        bot.SetNamedPlannerSteps(_get_steps(), name="Boreal Yield Run", repeat=True)
    return bot


def _draw_window():
    if window_module.first_run:
        PyImGui.set_next_window_size(window_module.window_size[0], window_module.window_size[1])
        PyImGui.set_next_window_pos(window_module.window_pos[0], window_module.window_pos[1])
        window_module.first_run = False

    if PyImGui.begin(window_module.window_name, window_module.window_flags):
        running = bot.IsStarted()
        if PyImGui.button("Stop script" if running else "Start script"):
            if running:
                bot.Stop()
            else:
                bot.Start()
        try:
            PyImGui.text(f"Status: {'Running' if running else 'Stopped'}")
            PyImGui.text(f"Mode: {'Hard' if GLOBAL_CACHE.Party.IsHardMode() else 'Normal'}")
            PyImGui.text(f"Lap: {_lap_count}")
            PyImGui.text(f"Lockpicks: {GLOBAL_CACHE.Inventory.GetModelCount(ModelID.Lockpick)}")
            PyImGui.text(f"Free slots: {GLOBAL_CACHE.Inventory.GetFreeSlotCount()}")
            PyImGui.text_wrapped(f"Planner: {bot.GetBlackboardValue('PLANNER_STATUS', '-')}")
        except Exception:
            pass
    PyImGui.end()


def _poll_death():
    # Edge-detect death for the flight log; the Death Recovery service does the actual recovery.
    global _was_dead
    try:
        if not (bot and bot.IsStarted() and Routines.Checks.Map.MapValid()):
            _was_dead = False
            return
        dead = bool(Routines.Checks.Player.IsDead())
        if dead and not _was_dead:
            try:
                px, py = Player.GetXY()
            except Exception:
                px, py = 0.0, 0.0
            _event("death", msg="Player died - Death Recovery will head back to outpost and restart the lap",
                   x=round(px, 1), y=round(py, 1))
        _was_dead = dead
    except Exception:
        pass


def _maybe_stop():
    # Clean stop on terminal pre-run conditions (no lockpicks / inventory full / wrong build). The
    # repeat=True planner loop would otherwise ignore a failed lap and busy-loop retrying it.
    global _stop_requested
    if _stop_requested and bot and bot.IsStarted():
        _event("stopped", reason=_stop_requested, msg=f"Stopping bot ({_stop_requested})")
        bot.Stop()
    _stop_requested = ""


def main():
    _ensure_bot()
    bot.tick()
    _poll_death()
    _maybe_stop()
    _draw_window()


if __name__ == "__main__":
    main()
# endregion
