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
      Display: Outpost Imp Service
      Purpose: Build a tree that runs an upkeep or service routine.
      UserDescription: Use this when you want a background upkeep tree beside the main planner.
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

import json
import os
import time

from ...Agent import Agent
from ...AgentArray import AgentArray
from ...GlobalCache import GLOBAL_CACHE
from ...Map import Map
from ...Player import Player
from ...Py4GWcorelib import ConsoleLog, Console
from ...UIManager import UIManager
from ...Item import Bag
from ...Item import Item
from ...enums import CONSUMABLE_MODELID_TO_EFFECT_NAME
from ...enums import SharedCommandType
from ...enums_src.GameData_enums import Range
from ...enums_src.Model_enums import GadgetModelID
from ...enums_src.Model_enums import ModelID
from ...py4gwcorelib_src.BehaviorTree import BehaviorTree
from ..Checks import Checks
from .composite import BTComposite
from .items import BTItems


def _log(source: str, message: str, *, log: bool = False, message_type=Console.MessageType.Info) -> None:
    ConsoleLog(source, message, message_type, log=log)


def _fail_log(source: str, message: str, message_type=Console.MessageType.Warning) -> None:
    ConsoleLog(source, message, message_type, log=True)


_CHEST_SERVICE_LOG_DIR = r"C:\Users\17274\code\py4gw\fresh\Logs\modular_bot"
_CHEST_SERVICE_LOG_PATH = os.path.join(_CHEST_SERVICE_LOG_DIR, "chest_service.jsonl")

# Account email is stable per GW process; cache the first non-empty read so each
# log line costs no native call after the first. Each GW client is its own Python
# process, so this module global is per-account and safe to cache.
_chest_log_account: str = ""


def _chest_account() -> str:
    global _chest_log_account
    if _chest_log_account:
        return _chest_log_account
    try:
        acct = str(Player.GetAccountEmail() or "")
    except Exception:
        acct = ""
    if acct:
        _chest_log_account = acct
    return acct


def _chest_log(event: str, **fields) -> None:
    """Append one JSON line per significant chest-service event (for offline analytics).

    Runs regardless of the routine's ``log`` flag; wrapped fully in try/except so a logging
    failure can never disturb the BT tick. Each line is stamped with a full ISO ``ts`` (so the
    log survives midnight and sorts across sessions) and the ``account`` email (so a multibox
    session -- every client appends to this one global file -- attributes per character).
    ``t`` (HH:MM:SS) stays for back-compat with the pre-stamp reader.
    """
    try:
        os.makedirs(_CHEST_SERVICE_LOG_DIR, exist_ok=True)
        obj = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "t": time.strftime("%H:%M:%S"),
            "event": event,
            "account": _chest_account(),
        }
        obj.update(fields)
        with open(_CHEST_SERVICE_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")
            fh.flush()
    except Exception:
        pass


class BTUpkeepers:
    """
    Public BT helper group for upkeep and background service routines.

    Meta:
      Expose: true
      Audience: advanced
      Display: Upkeepers
      Purpose: Group public BT routines related to upkeep services and background support flows.
      UserDescription: Built-in BT helper group for upkeep and service-style routines.
      Notes: Public `PascalCase` methods in this class are discovery candidates when marked exposed.
    """
    SUGAR_RUSH_SHORT_EFFECT_ID = 1860
    SUGAR_RUSH_MEDIUM_EFFECT_ID = 1323
    SUGAR_RUSH_LONG_EFFECT_ID = 1612
    SUGAR_RUSH_MAD_KING_EFFECT_ID = 3070
    SUGAR_JOLT_SHORT_EFFECT_ID = 1916
    SUGAR_JOLT_LONG_EFFECT_ID = 1933
    SUGAR_RUSH_SHORT_MS = 1 * 60 * 1000
    SUGAR_RUSH_MEDIUM_MS = 3 * 60 * 1000
    SUGAR_RUSH_LONG_MS = 5 * 60 * 1000
    SUGAR_JOLT_SHORT_MS = 2 * 60 * 1000
    SUGAR_JOLT_LONG_MS = 5 * 60 * 1000
    TONIC_TIPSINESS_EFFECT_ID = 3402
    TONIC_TIPSINESS_FALLBACK_MS = 5000
    PARTY_ITEM_DEFAULT_COOLDOWN_MS = 1000
    CRATE_FIREWORKS_DISPLAY_MS = 10 * 60 * 1000
    DISCO_BALL_DISPLAY_MS = 3 * 60 * 1000

    CONSUMABLE_UPKEEP_PRESETS = {
        "armor_of_salvation": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Armor_Of_Salvation.value,
            "effect_name": "Armor_of_Salvation_item_effect",
        },
        "essence_of_celerity": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Essence_Of_Celerity.value,
            "effect_name": "Essence_of_Celerity_item_effect",
        },
        "grail_of_might": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Grail_Of_Might.value,
            "effect_name": "Grail_of_Might_item_effect",
        },
        "blue_rock_candy": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Blue_Rock_Candy.value,
            "effect_name": "Blue_Rock_Candy_Rush",
            "require_effect_id": True,
        },
        "green_rock_candy": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Green_Rock_Candy.value,
            "effect_name": "Green_Rock_Candy_Rush",
            "require_effect_id": True,
        },
        "red_rock_candy": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Red_Rock_Candy.value,
            "effect_name": "Red_Rock_Candy_Rush",
            "require_effect_id": True,
        },
        "birthday_cupcake": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Birthday_Cupcake.value,
            "effect_name": "Birthday_Cupcake_skill",
        },
        "bowl_of_skalefin_soup": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Bowl_Of_Skalefin_Soup.value,
            "effect_name": "Skale_Vigor",
        },
        "candy_apple": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Candy_Apple.value,
            "effect_name": "Candy_Apple_skill",
        },
        "candy_corn": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Candy_Corn.value,
            "effect_name": "Candy_Corn_skill",
        },
        "drake_kabob": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Drake_Kabob.value,
            "effect_name": "Drake_Skin",
        },
        "golden_egg": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Golden_Egg.value,
            "effect_name": "Golden_Egg_skill",
        },
        "pahnai_salad": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Pahnai_Salad.value,
            "effect_name": "Pahnai_Salad_item_effect",
        },
        "slice_of_pumpkin_pie": {
            "rule": "effect_upkeep",
            "model_id": ModelID.Slice_Of_Pumpkin_Pie.value,
            "effect_name": "Pie_Induced_Ecstasy",
        },
        "war_supplies": {
            "rule": "effect_upkeep",
            "model_id": ModelID.War_Supplies.value,
            "effect_name": "Well_Supplied",
        },
        "honeycomb": {
            "rule": "party_morale",
            "model_id": ModelID.Honeycomb.value,
            "target_morale": 110,
            "party_wide_morale": True,
            "aftercast_ms": 750,
        },
        "rainbow_candy_cane": {
            "rule": "party_morale",
            "model_id": ModelID.Rainbow_Candy_Cane.value,
            "target_morale": 110,
            "party_wide_morale": True,
            "aftercast_ms": 750,
        },
        "elixir_of_valor": {
            "rule": "party_morale",
            "model_id": ModelID.Elixir_Of_Valor.value,
            "target_morale": 110,
            "party_wide_morale": True,
            "aftercast_ms": 750,
        },
        "powerstone_of_courage": {
            "rule": "party_morale",
            "model_id": ModelID.Powerstone_Of_Courage.value,
            "target_morale": 110,
            "party_wide_morale": True,
            "aftercast_ms": 750,
        },
        "four_leaf_clover": {
            "rule": "party_morale",
            "model_id": ModelID.Four_Leaf_Clover.value,
            "target_morale": 100,
            "party_wide_morale": True,
            "aftercast_ms": 750,
        },
        "oath_of_purity": {
            "rule": "party_morale",
            "model_id": ModelID.Oath_Of_Purity.value,
            "target_morale": 100,
            "party_wide_morale": True,
            "aftercast_ms": 750,
        },
        "pumpkin_cookie": {
            "rule": "self_morale",
            "model_id": ModelID.Pumpkin_Cookie.value,
            "target_morale": 110,
            "aftercast_ms": 750,
        },
        "seal_of_the_dragon_empire": {
            "rule": "self_morale",
            "model_id": ModelID.Seal_Of_The_Dragon_Empire.value,
            "target_morale": 110,
            "aftercast_ms": 750,
        },
        "shining_blade_ration": {
            "rule": "self_morale",
            "model_id": ModelID.Shining_Blade_Ration.value,
            "target_morale": 100,
            "aftercast_ms": 750,
        },
        "refined_jelly": {
            "rule": "self_morale",
            "model_id": ModelID.Refined_Jelly.value,
            "target_morale": 100,
            "aftercast_ms": 750,
        },
        "wintergreen_candy_cane": {
            "rule": "self_morale",
            "model_id": ModelID.Wintergreen_Candy_Cane.value,
            "target_morale": 100,
            "aftercast_ms": 750,
        },
        "peppermint_candy_cane": {
            "rule": "self_morale",
            "model_id": ModelID.Peppermint_Candy_Cane.value,
            "target_morale": 100,
            "aftercast_ms": 750,
        },
        "chocolate_bunny": {
            "rule": "city_speed",
            "model_id": ModelID.Chocolate_Bunny.value,
            "use_where": "outpost",
            "effect_id": SUGAR_JOLT_LONG_EFFECT_ID,
            "require_effect_id": True,
            "fallback_duration_ms": SUGAR_JOLT_LONG_MS,
        },
        "creme_brulee": {
            "rule": "city_speed",
            "model_id": ModelID.Creme_Brulee.value,
            "use_where": "outpost",
            "effect_id": SUGAR_JOLT_LONG_EFFECT_ID,
            "require_effect_id": True,
            "fallback_duration_ms": SUGAR_JOLT_LONG_MS,
        },
        "fruitcake": {
            "rule": "city_speed",
            "model_id": ModelID.Fruitcake.value,
            "use_where": "outpost",
            "effect_id": SUGAR_RUSH_MEDIUM_EFFECT_ID,
            "require_effect_id": True,
            "fallback_duration_ms": SUGAR_RUSH_MEDIUM_MS,
        },
        "jar_of_honey": {
            "rule": "city_speed",
            "model_id": ModelID.Jar_Of_Honey.value,
            "use_where": "outpost",
            "effect_id": SUGAR_RUSH_LONG_EFFECT_ID,
            "fallback_duration_ms": SUGAR_RUSH_LONG_MS,
        },
        "krytan_lokum": {
            "rule": "city_speed",
            "model_id": ModelID.Krytan_Lokum.value,
            "use_where": "outpost",
            "effect_ids": [
                SUGAR_RUSH_SHORT_EFFECT_ID,
                SUGAR_RUSH_MEDIUM_EFFECT_ID,
                SUGAR_RUSH_LONG_EFFECT_ID,
                SUGAR_RUSH_MAD_KING_EFFECT_ID,
            ],
            "fallback_duration_ms": SUGAR_RUSH_MEDIUM_MS,
        },
        "mandragor_root_cake": {
            "rule": "city_speed",
            "model_id": ModelID.Mandragor_Root_Cake.value,
            "use_where": "outpost",
            "effect_ids": [
                SUGAR_RUSH_SHORT_EFFECT_ID,
                SUGAR_RUSH_MEDIUM_EFFECT_ID,
                SUGAR_RUSH_LONG_EFFECT_ID,
                SUGAR_RUSH_MAD_KING_EFFECT_ID,
            ],
            "fallback_duration_ms": SUGAR_RUSH_MEDIUM_MS,
        },
        "delicious_cake": {
            "rule": "city_speed",
            "model_id": ModelID.Delicious_Cake.value,
            "use_where": "outpost",
            "effect_ids": [
                SUGAR_RUSH_SHORT_EFFECT_ID,
                SUGAR_RUSH_MEDIUM_EFFECT_ID,
                SUGAR_RUSH_LONG_EFFECT_ID,
                SUGAR_RUSH_MAD_KING_EFFECT_ID,
            ],
            "fallback_duration_ms": SUGAR_RUSH_MEDIUM_MS,
        },
        "minitreat_of_purity": {
            "rule": "city_speed",
            "model_id": ModelID.Minitreat_Of_Purity.value,
            "use_where": "outpost",
            "effect_ids": [
                SUGAR_RUSH_SHORT_EFFECT_ID,
                SUGAR_RUSH_MEDIUM_EFFECT_ID,
                SUGAR_RUSH_LONG_EFFECT_ID,
                SUGAR_RUSH_MAD_KING_EFFECT_ID,
            ],
            "fallback_duration_ms": SUGAR_RUSH_MEDIUM_MS,
        },
        "red_bean_cake": {
            "rule": "city_speed",
            "model_id": ModelID.Red_Bean_Cake.value,
            "use_where": "outpost",
            "effect_id": SUGAR_RUSH_MEDIUM_EFFECT_ID,
            "require_effect_id": True,
            "fallback_duration_ms": SUGAR_RUSH_MEDIUM_MS,
        },
        "sugary_blue_drink": {
            "rule": "city_speed",
            "model_id": ModelID.Sugary_Blue_Drink.value,
            "use_where": "outpost",
            "effect_id": SUGAR_JOLT_SHORT_EFFECT_ID,
            "fallback_duration_ms": SUGAR_JOLT_SHORT_MS,
        },
        "aged_dwarven_ale": {
            "rule": "alcohol",
            "model_id": ModelID.Aged_Dwarven_Ale.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "aged_hunters_ale": {
            "rule": "alcohol",
            "model_id": ModelID.Aged_Hunters_Ale.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "bottle_of_grog": {
            "rule": "alcohol",
            "model_id": ModelID.Bottle_Of_Grog.value,
            "effect_name": "Yo_Ho_Ho_and_a_Bottle_of_Grog",
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "flask_of_firewater": {
            "rule": "alcohol",
            "model_id": ModelID.Flask_Of_Firewater.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "keg_of_aged_hunters_ale": {
            "rule": "alcohol",
            "model_id": ModelID.Keg_Of_Aged_Hunters_Ale.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "krytan_brandy": {
            "rule": "alcohol",
            "model_id": ModelID.Krytan_Brandy.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "spiked_eggnog": {
            "rule": "alcohol",
            "model_id": ModelID.Spiked_Eggnog.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "bottle_of_rice_wine": {
            "rule": "alcohol",
            "model_id": ModelID.Bottle_Of_Rice_Wine.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "eggnog": {
            "rule": "alcohol",
            "model_id": ModelID.Eggnog.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "dwarven_ale": {
            "rule": "alcohol",
            "model_id": ModelID.Dwarven_Ale.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "hard_apple_cider": {
            "rule": "alcohol",
            "model_id": ModelID.Hard_Apple_Cider.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "hunters_ale": {
            "rule": "alcohol",
            "model_id": ModelID.Hunters_Ale.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "bottle_of_juniberry_gin": {
            "rule": "alcohol",
            "model_id": ModelID.Bottle_Of_Juniberry_Gin.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "shamrock_ale": {
            "rule": "alcohol",
            "model_id": ModelID.Shamrock_Ale.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "bottle_of_vabbian_wine": {
            "rule": "alcohol",
            "model_id": ModelID.Bottle_Of_Vabbian_Wine.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "vial_of_absinthe": {
            "rule": "alcohol",
            "model_id": ModelID.Vial_Of_Absinthe.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "witchs_brew": {
            "rule": "alcohol",
            "model_id": ModelID.Witchs_Brew.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "zehtukas_jug": {
            "rule": "alcohol",
            "model_id": ModelID.Zehtukas_Jug.value,
            "use_where": "both",
            "target_alcohol_level": 2,
        },
        "bottle_rocket": {
            "rule": "party_item",
            "model_id": ModelID.Bottle_Rocket.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
        "champagne_popper": {
            "rule": "party_item",
            "model_id": ModelID.Champagne_Popper.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
        "ghost_in_the_box": {
            "rule": "party_item",
            "model_id": ModelID.Ghost_In_The_Box.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
        "snowman_summoner": {
            "rule": "party_item",
            "model_id": ModelID.Snowman_Summoner.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
        "sparkler": {
            "rule": "party_item",
            "model_id": ModelID.Sparkler.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
        "squash_serum": {
            "rule": "party_item",
            "model_id": ModelID.Squash_Serum.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
        "beetle_juice_tonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Beetle_Juice_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "cottontail_tonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Cottontail_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "frosty_tonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Frosty_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "mischievous_tonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Mischievious_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "sinister_automatonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Sinister_Automatonic_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "transmogrifier_tonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Transmogrifier_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "yuletide_tonic": {
            "rule": "party_tonic",
            "model_id": ModelID.Yuletide_Tonic.value,
            "use_where": "party_items",
            "blocked_effect_id": TONIC_TIPSINESS_EFFECT_ID,
            "fallback_duration_ms": TONIC_TIPSINESS_FALLBACK_MS,
        },
        "crate_of_fireworks": {
            "rule": "party_item",
            "model_id": ModelID.Crate_Of_Fireworks.value,
            "use_where": "party_items",
            "fallback_duration_ms": CRATE_FIREWORKS_DISPLAY_MS,
        },
        "disco_ball": {
            "rule": "party_item",
            "model_id": ModelID.Disco_Ball.value,
            "use_where": "party_items",
            "fallback_duration_ms": DISCO_BALL_DISPLAY_MS,
        },
        "party_beacon": {
            "rule": "party_item",
            "model_id": ModelID.Party_Beacon.value,
            "use_where": "party_items",
            "fallback_duration_ms": PARTY_ITEM_DEFAULT_COOLDOWN_MS,
        },
    }
    def _service_tick_due(node: BehaviorTree.Node, state_key: str, check_interval_ms: int) -> bool:
        from ...Py4GWcorelib import Utils

        state = node.blackboard.setdefault(
            state_key,
            {
                "last_attempt_ms": 0,
            },
        )
        now = int(Utils.GetBaseTimestamp())
        if now - int(state["last_attempt_ms"]) < max(0, int(check_interval_ms)):
            return False
        state["last_attempt_ms"] = now
        return True

    @staticmethod
    def _can_run_local_consumable_service() -> bool:
        if Map.IsMapLoading() or not Checks.Map.MapValid() or not Map.IsMapReady():
            return False
        if Agent.IsDead(Player.GetAgentID()):
            return False
        return True

    @staticmethod
    def _can_use_consumable_here(use_where: str) -> bool:
        use_where = str(use_where or "explorable").strip().lower()
        if use_where == "both":
            return Map.IsExplorable() or Map.IsOutpost()
        if use_where in ("outpost", "city", "town"):
            return Map.IsOutpost()
        if use_where in ("party_items", "any"):
            return Map.IsExplorable() or Map.IsOutpost()
        return Map.IsExplorable()

    @staticmethod
    def _min_party_morale() -> int | None:
        try:
            entries = GLOBAL_CACHE.ShMem.GetSharedPartyMorale() or []
            valid_morale = [int(morale) for _, morale in entries if int(morale or 0) > 0]
            if not valid_morale:
                return None
            return min(valid_morale)
        except Exception:
            return None

    @staticmethod
    def _party_morale_debug_rows() -> list[dict[str, object]]:
        current_party_id = int(GLOBAL_CACHE.Party.GetPartyID() or 0)
        current_map_signature = (
            int(Map.GetMapID() or 0),
            int(Map.GetRegion()[0] or 0),
            int(Map.GetDistrict() or 0),
            int(Map.GetLanguage()[0] or 0),
        )
        rows: list[dict[str, object]] = []
        for account in GLOBAL_CACHE.ShMem.GetAllActiveSlotsData() or []:
            if not account or not bool(getattr(account, 'IsSlotActive', False)):
                continue
            if bool(getattr(account, 'IsPet', False)) or bool(getattr(account, 'IsNPC', False)):
                continue
            if not (bool(getattr(account, 'IsAccount', False)) or bool(getattr(account, 'IsHero', False))):
                continue
            if int(getattr(getattr(account, 'AgentPartyData', None), 'PartyID', 0) or 0) != current_party_id:
                continue
            account_map_signature = (
                int(getattr(getattr(getattr(account, 'AgentData', None), 'Map', None), 'MapID', 0) or 0),
                int(getattr(getattr(getattr(account, 'AgentData', None), 'Map', None), 'Region', 0) or 0),
                int(getattr(getattr(getattr(account, 'AgentData', None), 'Map', None), 'District', 0) or 0),
                int(getattr(getattr(getattr(account, 'AgentData', None), 'Map', None), 'Language', 0) or 0),
            )
            if account_map_signature != current_map_signature:
                continue
            morale = int(getattr(getattr(account, 'AgentData', None), 'Morale', 0) or 0)
            if morale <= 0:
                continue
            rows.append(
                {
                    'name': str(getattr(getattr(account, 'AgentData', None), 'CharacterName', '') or '<unnamed>'),
                    'agent_id': int(getattr(getattr(account, 'AgentData', None), 'AgentID', 0) or 0),
                    'party_position': int(getattr(getattr(account, 'AgentPartyData', None), 'PartyPosition', -1) or -1),
                    'party_id': int(getattr(getattr(account, 'AgentPartyData', None), 'PartyID', 0) or 0),
                    'morale': morale,
                    'kind': 'hero' if bool(getattr(account, 'IsHero', False)) else 'account',
                }
            )
        rows.sort(key=lambda row: (int(row['party_position']), str(row['kind']), int(row['agent_id'])))
        return rows

    @staticmethod
    def _get_party_morale_debug_snapshot() -> dict[str, object]:
        raw_entries: list[tuple[int, int]] = []
        shared_error = ''
        try:
            raw_entries = list(GLOBAL_CACHE.ShMem.GetSharedPartyMorale() or [])
        except Exception as exc:
            shared_error = str(exc)

        valid_morale = [int(morale) for _, morale in raw_entries if int(morale or 0) > 0]
        player_agent_id = int(Player.GetAgentID() or 0)
        shared_player_morale = next(
            (int(morale) for agent_id, morale in raw_entries if int(agent_id or 0) == player_agent_id and int(morale or 0) > 0),
            None,
        )
        return {
            'party_id': int(GLOBAL_CACHE.Party.GetPartyID() or 0),
            'player_agent_id': player_agent_id,
            'player_morale': shared_player_morale,
            'map_id': int(Map.GetMapID() or 0),
            'region': int(Map.GetRegion()[0] or 0),
            'district': int(Map.GetDistrict() or 0),
            'language': int(Map.GetLanguage()[0] or 0),
            'shared_entries': raw_entries,
            'shared_rows': BTUpkeepers._party_morale_debug_rows(),
            'shared_min_morale': min(valid_morale) if valid_morale else None,
            'shared_error': shared_error,
        }

    @staticmethod
    def _format_party_morale_snapshot(
        snapshot: dict[str, object],
        *,
        target_morale: int | None,
    ) -> str:
        shared_rows = list(snapshot.get('shared_rows', []) or [])
        shared_entries = list(snapshot.get('shared_entries', []) or [])
        target_value = int(target_morale or 0)
        below_target_rows = [
            row for row in shared_rows if target_morale is not None and int(row.get('morale', 0) or 0) < target_value
        ]
        rows_summary = ", ".join(
            (
                f"pos={int(row['party_position'])} agent={int(row['agent_id'])} morale={int(row['morale'])} "
                f"kind={row['kind']} name={row['name']}"
            )
            for row in shared_rows
        ) or "<no valid shared rows>"
        below_target_summary = ", ".join(
            (
                f"pos={int(row['party_position'])} agent={int(row['agent_id'])} morale={int(row['morale'])} "
                f"kind={row['kind']} name={row['name']}"
            )
            for row in below_target_rows
        ) or "<none>"
        raw_entries_summary = ", ".join(
            f"agent={int(agent_id)} morale={int(morale)}" for agent_id, morale in shared_entries
        ) or "<no shared entries>"
        return (
            f"target={target_value} player_agent={int(snapshot['player_agent_id'])} "
            f"player_morale={int(snapshot['player_morale'])} party_id={int(snapshot['party_id'])} "
            f"map={int(snapshot['map_id'])}/{int(snapshot['region'])}/{int(snapshot['district'])}/{int(snapshot['language'])} "
            f"shared_min={snapshot['shared_min_morale']} shared_error={snapshot['shared_error'] or '<none>'} "
            f"shared_entries=[{raw_entries_summary}] below_target=[{below_target_summary}] rows=[{rows_summary}]"
        )

    @staticmethod
    def _log_party_morale_event(
        source: str,
        event: str,
        target_morale: int | None,
        resolved_model_id: int,
        *,
        message_type=Console.MessageType.Warning,
        extra: str = '',
    ) -> None:
        snapshot = BTUpkeepers._get_party_morale_debug_snapshot()
        suffix = f" {extra}" if extra else ''
        ConsoleLog(
            source,
            (
                f"MORALE EVENT [{event}]: model={int(resolved_model_id)} "
                f"{BTUpkeepers._format_party_morale_snapshot(snapshot, target_morale=target_morale)}{suffix}"
            ),
            message_type,
            log=True,
        )

    @staticmethod
    def _log_debug(source: str, message: str, *, enabled: bool) -> None:
        if not enabled:
            return
        ConsoleLog(source, message, Console.MessageType.Debug, log=True)

    @staticmethod
    def _log_party_morale_debug(
        source: str,
        target_morale: int | None,
        resolved_model_id: int,
        *,
        enabled: bool = True,
        prefix: str = '',
    ) -> None:
        if not enabled:
            return
        snapshot = BTUpkeepers._get_party_morale_debug_snapshot()
        summary = ", ".join(
            (
                f"pos={int(row['party_position'])} agent={int(row['agent_id'])} morale={int(row['morale'])} "
                f"kind={row['kind']} name={row['name']}"
            )
            for row in snapshot['shared_rows']
        ) or "<no valid shared rows>"
        raw_entries = ", ".join(
            f"agent={int(agent_id)} morale={int(morale)}" for agent_id, morale in snapshot['shared_entries']
        ) or "<no shared entries>"
        ConsoleLog(
            source,
            (
                f"{prefix}Morale debug: model={int(resolved_model_id)} target={int(target_morale or 0)} "
                f"player_agent={int(snapshot['player_agent_id'])} player_morale={int(snapshot['player_morale'])} "
                f"party_id={int(snapshot['party_id'])} map={int(snapshot['map_id'])}/"
                f"{int(snapshot['region'])}/{int(snapshot['district'])}/{int(snapshot['language'])} "
                f"shared_min={snapshot['shared_min_morale']} shared_error={snapshot['shared_error'] or '<none>'} "
                f"shared_entries=[{raw_entries}] rows=[{summary}]"
            ),
            Console.MessageType.Debug,
            log=True,
        )

    @staticmethod
    def _log_party_morale_consume_event(
        source: str,
        target_morale: int | None,
        resolved_model_id: int,
        *,
        item_id: int,
    ) -> None:
        BTUpkeepers._log_party_morale_event(
            source,
            'ITEM_CONSUMED',
            target_morale,
            resolved_model_id,
            message_type=Console.MessageType.Warning,
            extra=f"item_id={int(item_id)}",
        )

    @staticmethod
    def _get_shared_effect_ids_for_agent(agent_id: int, headless_cached_data=None) -> set[int]:
        resolved_agent_id = int(agent_id or 0)
        if resolved_agent_id <= 0:
            return set()

        accounts = []
        if headless_cached_data is not None:
            accounts = list(getattr(getattr(headless_cached_data, "party", None), "accounts", {}).values())
        if not accounts:
            accounts = list(GLOBAL_CACHE.ShMem.GetAllAccountData() or [])

        for account in accounts:
            account_agent_id = int(getattr(getattr(account, "AgentData", None), "AgentID", 0) or 0)
            if account_agent_id != resolved_agent_id:
                continue
            buffs = getattr(getattr(getattr(account, "AgentData", None), "Buffs", None), "Buffs", [])
            return {
                int(getattr(buff, "SkillId", 0) or 0)
                for buff in buffs
                if int(getattr(buff, "SkillId", 0) or 0) > 0
            }
        return set()

    @staticmethod
    def _has_any_shared_effect_for_agent(agent_id: int, effect_ids: list[int], headless_cached_data=None) -> bool:
        shared_effect_ids = BTUpkeepers._get_shared_effect_ids_for_agent(agent_id, headless_cached_data=headless_cached_data)
        return any(int(effect_id) > 0 and int(effect_id) in shared_effect_ids for effect_id in effect_ids)

    @staticmethod
    def _get_alcohol_level() -> int:
        try:
            import PyEffects

            return int(PyEffects.PyEffects.GetAlcoholLevel() or 0)
        except Exception:
            return 0

    @staticmethod
    def _find_inventory_item_by_model_id(model_id: int) -> int:
        return int(GLOBAL_CACHE.Inventory.GetFirstModelID(int(model_id)) or 0)

    @staticmethod
    def _tick_service_subtree(
        node: BehaviorTree.Node,
        *,
        state_key: str,
        subtree_factory,
    ) -> BehaviorTree.NodeState:
        state = node.blackboard.setdefault(
            state_key,
            {
                "subtree": None,
            },
        )
        subtree = state.get("subtree")
        if subtree is None:
            subtree = subtree_factory()
            state["subtree"] = subtree

        subtree.blackboard = node.blackboard
        result = BehaviorTree.Node._normalize_state(subtree.tick())
        if result in (BehaviorTree.NodeState.SUCCESS, BehaviorTree.NodeState.FAILURE):
            subtree.reset()
            state["subtree"] = None
        return BehaviorTree.NodeState.RUNNING

    @staticmethod
    def SpawnImp(
        target_bag: int = 1,
        slot: int = 0,
        exclude_list: list[int] | None = None,
        log: bool = False,
        spawn_settle_ms: int = 300,
        move_to_slot: bool = True,
    ) -> BehaviorTree:
        """
        Build a tree that spawns bonus items, prunes extras, and stores the imp stone in a target bag slot.

        Meta:
          Expose: true
          Audience: intermediate
          Display: Spawn Imp
          Purpose: Prepare an imp summoning stone from the bonus item flow.
          UserDescription: Use this when you want to create and organize the imp stone item before using it.
          Notes: Spawns bonus items, destroys other bonus models except exclusions, and moves the imp stone to the target bag slot.
        """
        imp_model_id = ModelID.Igneous_Summoning_Stone.value
        effective_exclude_list = list(exclude_list or [
            imp_model_id,
        ])

        if imp_model_id not in effective_exclude_list:
            effective_exclude_list.append(imp_model_id)

        children: list[BehaviorTree | BehaviorTree.Node] = [
            BTItems.SpawnBonusItems(log=log, aftercast_ms=spawn_settle_ms),
            BTItems.DestroyBonusItems(exclude_list=effective_exclude_list, log=log, aftercast_ms=35),
        ]

        if move_to_slot:
            children.append(
                BTItems.MoveModelToBagSlot(
                    modelID_or_encStr=imp_model_id,
                    target_bag=target_bag,
                    slot=slot,
                    log=log,
                    required=True,
                    aftercast_ms=spawn_settle_ms,
                )
            )

        return BTComposite.Sequence(*children, name="SpawnImp")

    @staticmethod
    def OutpostImpService(
        exclude_list: list[int] | None = None,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a service tree that prepares the imp stone once per outpost map.

        Meta:
          Expose: true
          Audience: advanced
          Display: Outpost Imp Service
          Purpose: Run a background outpost service that prepares the imp stone when needed.
          UserDescription: Use this as a service tree when you want imp preparation to happen automatically in outposts.
          Notes: Runs once per ready outpost map and idles until the next relevant map change.
        """
        state = {
            "outpost_visit_signature": None,
            "map_processed": False,
            "spawn_tree": None,
            "last_stage_log": "",
        }

        imp_model_id = ModelID.Igneous_Summoning_Stone.value
        effective_exclude_list = list(exclude_list or [
            imp_model_id,
        ])

        def _get_imp_item_id() -> int:
            return BTUpkeepers._find_inventory_item_by_model_id(imp_model_id)
        

        def _reset_cache_data():
            """
            Reset runtime cache state for the outpost imp service.

            Meta:
              Expose: false
              Audience: advanced
              Display: Internal Reset Imp Service Cache Helper
              Purpose: Clear cached map-processing state and reset any active spawn tree.
            UserDescription: Internal support routine.
            Notes: Resets the cached spawn subtree when map readiness changes.
            """
            state["outpost_visit_signature"] = None
            state["map_processed"] = False
            state["last_stage_log"] = ""
            if state["spawn_tree"] is not None:
                state["spawn_tree"].reset()
                state["spawn_tree"] = None


        def _tick_outpost_imp_service(node: BehaviorTree.Node):
            """
            Drive the outpost imp preparation service loop.

            Meta:
              Expose: false
              Audience: advanced
              Display: Internal Outpost Imp Service Tick Helper
              Purpose: Manage per-map imp preparation in outposts and reuse the spawn subtree when needed.
            UserDescription: Internal support routine.
            Notes: Resets state on loading changes and keeps running until the next eligible map change.
            """
            if (
                Map.IsMapLoading()
                or not Checks.Map.MapValid()
                or not Map.IsMapReady()
                or Map.IsExplorable()
            ):
                _reset_cache_data()
                return BehaviorTree.NodeState.RUNNING

            if not Map.IsOutpost():
                _reset_cache_data()
                return BehaviorTree.NodeState.RUNNING

            current_map_id = Map.GetMapID()
            if current_map_id == 0:
                _reset_cache_data()
                return BehaviorTree.NodeState.RUNNING

            current_instance_uptime = Map.GetInstanceUptime()
            current_visit_signature = state["outpost_visit_signature"]
            if (
                current_visit_signature is None
                or current_visit_signature[0] != current_map_id
            ):
                state["outpost_visit_signature"] = (current_map_id, current_instance_uptime)
                state["map_processed"] = False
                if state["spawn_tree"] is not None:
                    state["spawn_tree"].reset()
                    state["spawn_tree"] = None

            if state["map_processed"]:
                return BehaviorTree.NodeState.RUNNING

            if state["spawn_tree"] is None:
                if _get_imp_item_id() != 0:
                    state["map_processed"] = True
                    if log:
                        _log(
                            "OutpostImpService",
                            f"Imp model {imp_model_id} already present in bags for map {current_map_id}.",
                            message_type=Console.MessageType.Info,
                            log=log,
                        )
                    return BehaviorTree.NodeState.RUNNING

                state["spawn_tree"] = BTUpkeepers.SpawnImp(
                    exclude_list=effective_exclude_list,
                    log=log,
                    move_to_slot=False,
                )

            state["spawn_tree"].blackboard = node.blackboard
            spawn_result = BehaviorTree.Node._normalize_state(state["spawn_tree"].tick())
            if spawn_result is None:
                raise TypeError("OutpostImpService spawn tree returned a non-NodeState result.")

            if spawn_result == BehaviorTree.NodeState.SUCCESS:
                if log:
                    _log(
                        "OutpostImpService",
                        f"Prepared imp model {imp_model_id} in outpost map {current_map_id}.",
                        message_type=Console.MessageType.Success,
                        log=log,
                    )
                state["map_processed"] = True
                state["spawn_tree"].reset()
                state["spawn_tree"] = None
            elif spawn_result == BehaviorTree.NodeState.FAILURE:
                _fail_log(
                    "OutpostImpService",
                    f"Failed to prepare imp model {imp_model_id} in outpost map {current_map_id}; idling until next map change.",
                )
                state["map_processed"] = True
                state["spawn_tree"].reset()
                state["spawn_tree"] = None

            return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ConditionNode(
                name="OutpostImpService",
                condition_fn=_tick_outpost_imp_service,
            )
        )

    @staticmethod
    def ExplorableImpService(
        imp_model_id: int = ModelID.Igneous_Summoning_Stone.value,
        log: bool = False,
        check_interval_ms: int = 1000,
    ) -> BehaviorTree:
        """
        Build a service tree that uses the imp stone automatically in eligible explorable maps.

        Meta:
          Expose: true
          Audience: advanced
          Display: Explorable Imp Service
          Purpose: Run a background service that summons the imp in explorable areas when conditions allow.
          UserDescription: Use this as a service tree when you want the imp stone to be used automatically during leveling or farming flows.
          Notes: Skips use while loading, in outposts, when dead, at level 20, during summoning sickness, or when an imp is already alive.
        """
        state = {
            "last_attempt_ms": 0,
        }

        summoning_sickness_effect_id = 2886
        summon_creature_model_ids = {
            513,   # Fire Imp
            1726,  # Fire Imp variant
        }

        def _get_imp_item_id() -> int:
            return BTUpkeepers._find_inventory_item_by_model_id(imp_model_id)

        def _has_alive_imp() -> bool:
            """
            Check whether a summoned imp is already alive in the party.

            Meta:
              Expose: false
              Audience: advanced
              Display: Internal Has Alive Imp Helper
              Purpose: Detect an existing summoned imp before attempting to use the imp stone again.
              UserDescription: Internal support routine.
              Notes: Looks at other party members and filters out dead summons.
            """
            for other in GLOBAL_CACHE.Party.GetOthers():
                if Agent.GetModelID(other) in summon_creature_model_ids and not Agent.IsDead(other):
                    return True
            return False

        def _tick_explorable_imp_service(node: BehaviorTree.Node):
            """
            Drive the explorable imp-summon service loop.

            Meta:
              Expose: false
              Audience: advanced
              Display: Internal Explorable Imp Service Tick Helper
              Purpose: Decide when the imp stone can be used in explorable maps and trigger it when allowed.
              UserDescription: Internal support routine.
              Notes: Skips use when the player is dead, level-capped, loading, ineligible, or already protected by an active imp or summoning sickness.
            """
            if Map.IsMapLoading() or not Checks.Map.MapValid() or not Map.IsMapReady():
                return BehaviorTree.NodeState.RUNNING

            if not Map.IsExplorable():
                return BehaviorTree.NodeState.RUNNING

            if Agent.IsDead(Player.GetAgentID()):
                return BehaviorTree.NodeState.RUNNING

            if Player.GetLevel() >= 20:
                return BehaviorTree.NodeState.RUNNING

            item_id = _get_imp_item_id()
            if item_id == 0:
                return BehaviorTree.NodeState.RUNNING

            if GLOBAL_CACHE.Effects.HasEffect(Player.GetAgentID(), summoning_sickness_effect_id):
                return BehaviorTree.NodeState.RUNNING

            if _has_alive_imp():
                return BehaviorTree.NodeState.RUNNING

            from ...Py4GWcorelib import Utils
            now = Utils.GetBaseTimestamp()

            if now - int(state["last_attempt_ms"]) < check_interval_ms:
                return BehaviorTree.NodeState.RUNNING

            GLOBAL_CACHE.Inventory.UseItem(item_id)
            state["last_attempt_ms"] = int(now)
            if log:
                _log(
                    "ExplorableImpService",
                    f"Used imp stone model {imp_model_id} in explorable map {Map.GetMapID()}.",
                    message_type=Console.MessageType.Info,
                    log=log,
                )

            return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ConditionNode(
                name="ExplorableImpService",
                condition_fn=_tick_explorable_imp_service,
            )
        )

    @staticmethod
    def LockedChestOpenerService(
        key_model_ids=(22751, 25410),     # Lockpick, Dungeon_Key
        extra_chest_gadget_ids=(),
        scan_range: float = 1248.0,
        interact_range: float = 200.0,
        dialog_interval_ms: int = 1500,
        open_timeout_ms: int = 30000,
        loot_settle_ms: int = 4000,
        window_grace_ms: int = 2500,
        interact_retries: int = 1,
        commit_timeout_ms: int = 20000,
        hard_timeout_ms: int = 90000,
        stall_abort_ms: int = 6000,
        stall_progress_units: float = 30.0,
        pickup_min_rarity: int = 2,
        pickup_scan_range: float = Range.Spellcast.value,
        pickup_item_timeout_ms: int = 6000,
        log: bool = False,
    ) -> BehaviorTree:
        """
        Build a background service tree that auto-opens nearby locked chests when a key is held.

        When a CHEST_* gadget is in range and the inventory holds a Lockpick or Dungeon Key, the
        service takes ownership of the bot by setting blackboard ``PAUSE_MOVEMENT`` (which makes the
        planner's Move nodes self-pause), walks to the chest, interacts, answers the locked-chest
        dialog, then scans the drops: it LOGS every dropped item (name/model/rarity-color/dist) and
        explicitly PICKS UP any purple-or-rarer drop before releasing ownership so the HeroAI looter
        can grab whatever's left.

        Meta:
          Expose: true
          Audience: advanced
          Display: Locked Chest Opener Service
          Purpose: Run a background service that opens nearby locked chests using held keys.
          UserDescription: Use this as a service tree when you want chests opened automatically during farming or dungeon flows.
          Notes: Skips when no key is held, yields to combat, dedupes opened chests, and pauses route movement only while working a chest. After opening it logs every drop (rarity/color) and self-loots purple-or-rarer items (pickup_min_rarity, default 2=Purple), leaving white/blue to HeroAI. Chest of Burrows and other non-CHEST_* gadgets require extra_chest_gadget_ids. The commit timeout excludes time spent legitimately fighting the chest's enemy pack (so HeroAI can clear it first), with hard_timeout_ms as an absolute wall-clock backstop against endless spawns.
        """
        from ...Py4GWcorelib import Utils

        PHASE_IDLE, PHASE_MOVE, PHASE_INTERACT, PHASE_DIALOG, PHASE_PICKUP, PHASE_LOOT = range(6)
        # Rarity enum (Item_enums.Rarity): White=0, Blue=1, Purple=2, Gold=3, Green=4.
        # purple-or-rarer (the keep set) == rarity value >= pickup_min_rarity (default 2).
        keep_min_rarity = int(pickup_min_rarity)
        state = {
            "phase": PHASE_IDLE,
            "chest_id": 0,
            "opened_ids": set(),
            "phase_started_ms": 0,
            "committed_ms": 0,
            "combat_ms": 0,
            "last_tick_ms": 0,
            "last_window_log_ms": 0,
            "last_progress_log_ms": 0,
            "last_dialog_ms": 0,
            "last_move_ms": 0,
            "seen_window": False,
            "interacts": 0,
            "combat_hold_logged": False,
            # Loot-suppression bookkeeping: while moving to / opening a chest we ask the BottingTree
            # HeroAI host to stop auto-looting (so HeroAI's PickUpLoot can't hijack Player.Move toward
            # a corpse-pile drop and pin us); re-enabled when the chest opens (PHASE_PICKUP) and on
            # every exit path. None == "we never touched the flag" (don't restore something we didn't set).
            "loot_suppressed": False,
            # PHASE_MOVE pathfinding bookkeeping (uses the same AutoPathing planner the route Move node
            # uses). path_gen is the in-flight generator; path_points the resolved waypoint list.
            "path_gen": None,
            "path_points": None,
            "path_index": 0,
            "path_target": None,        # (cx, cy) the current path was planned to
            "path_replan_ms": 0,        # last time we kicked off a fresh plan
            # Stall-abort bookkeeping: smallest chest distance seen and when it last improved, so a
            # clearly-stuck approach (no progress for stall_abort_ms of NON-combat time) bails fast
            # instead of burning the whole commit_timeout.
            "best_dist": None,
            "best_dist_ms": 0,
            # PHASE_PICKUP bookkeeping (reset on each fresh chest commit):
            "pickup_queue": [],          # list of agent_ids of purple+ drops still to grab
            "pickup_scanned": False,     # have we enumerated drops for this chest yet?
            "pickup_target": 0,          # agent_id of the drop currently being walked-to
            "pickup_target_started_ms": 0,
            "pickup_last_move_ms": 0,
            # Drops seen at scan time ({item_id, model_id, rarity}), kept so loot_done can
            # re-read their (async) names after the settle delay -- see PHASE_LOOT.
            "drop_items": [],
        }
        chest_gadget_ids = {e.value for e in GadgetModelID if e.name.startswith("CHEST_")}
        chest_gadget_ids.update(int(g) for g in extra_chest_gadget_ids)

        def _has_key() -> bool:
            for mid in key_model_ids:
                try:
                    if GLOBAL_CACHE.Inventory.GetModelCount(int(mid)) > 0:
                        return True
                except Exception:
                    pass
            return False

        def _find_chest() -> int:
            try:
                gadgets = AgentArray.GetGadgetArray()
                gadgets = AgentArray.Filter.ByDistance(gadgets, Player.GetXY(), scan_range)
                gadgets = AgentArray.Sort.ByDistance(gadgets, Player.GetXY())
                for gid in gadgets:
                    if int(gid) in state["opened_ids"]:
                        continue
                    if Agent.GetGadgetID(gid) in chest_gadget_ids:
                        return int(gid)
            except Exception:
                pass
            return 0

        def _enemies_near() -> int:
            """Count enemies within scan_range of the player (best-effort; 0 on any error)."""
            try:
                enemies = AgentArray.GetEnemyArray()
                if not enemies:
                    return 0
                enemies = AgentArray.Filter.ByDistance(enemies, Player.GetXY(), scan_range)
                return int(len(enemies))
            except Exception:
                return 0

        def _enemies_detail() -> list:
            """Return [{model, hp}] for up to 10 nearby enemies (for offline analysis)."""
            try:
                enemies = AgentArray.GetEnemyArray()
                if not enemies:
                    return []
                enemies = AgentArray.Filter.ByDistance(enemies, Player.GetXY(), scan_range)
                out = []
                for eid in enemies[:10]:
                    try:
                        out.append({
                            "model": int(Agent.GetModelID(eid)),
                            "hp": round(float(Agent.GetHealth(eid)), 2),
                        })
                    except Exception:
                        pass
                return out
            except Exception:
                return []

        def _chest_dist() -> float:
            """Current player->chest distance (best-effort; -1.0 if it can't be computed)."""
            try:
                cid = int(state["chest_id"])
                if cid == 0 or not Agent.IsValid(cid):
                    return -1.0
                _cx, _cy = Agent.GetXY(cid)
                return round(float(Utils.Distance(Player.GetXY(), (_cx, _cy))), 1)
            except Exception:
                return -1.0

        def _chest_gadget_state(gid: int) -> dict:
            """Diagnostic capture of a chest gadget's raw state fields, to identify which one
            distinguishes CLOSED from OPENED. Compare a chest's ``found`` (closed) values to its
            ``opened`` values; the field that flips is the open/closed signal that ``_find_chest``
            can then filter on to skip already-opened chests. Best-effort: {} on any error so
            logging can never disturb the tick."""
            try:
                gid = int(gid)
                return {
                    "extra_type": int(Agent.GetGadgetAgentExtraType(gid)),
                    "h00C4": int(Agent.GetGadgetAgenth00C4(gid)),
                    "h00C8": int(Agent.GetGadgetAgenth00C8(gid)),
                    "h00D4": [int(v) for v in (Agent.GetGadgetAgenth00D4(gid) or [])],
                }
            except Exception:
                return {}

        def _own(node, owned: bool) -> None:
            node.blackboard["PAUSE_MOVEMENT"] = bool(owned)
            node.blackboard["locked_chest_service_active"] = bool(owned)

        def _enter(phase) -> None:
            state["phase"] = phase
            state["phase_started_ms"] = Utils.GetBaseTimestamp()

        def _set_loot_suppressed(node, suppress: bool) -> None:
            """Ask the BottingTree HeroAI host to stop/resume auto-looting while we work a chest.

            Verified lever (traced through the BT stack): a node writes ``looting_enabled_request``
            on the shared blackboard; ``BottingTreeTicksMixin._tick_heroai`` pops it and calls
            ``SetLootingEnabled`` -> ``headless_heroai.SetLootingEnabled`` -> ``_headless_looting_enabled``,
            which gates ``_handle_looting``/``_is_looting_routine_active`` in HeroAI's headless tree.
            With it False, HeroAI stops issuing PickUpLoot so its looter can't override our Player.Move.

            Idempotent and fully guarded; logs only on an actual transition so the log doesn't spam."""
            try:
                if bool(state["loot_suppressed"]) == bool(suppress):
                    return
                node.blackboard["looting_enabled_request"] = (not bool(suppress))
                state["loot_suppressed"] = bool(suppress)
                _chest_log(
                    "loot_suppressed" if suppress else "loot_restored",
                    chest_id=int(state["chest_id"]),
                    phase=int(state["phase"]),
                )
            except Exception:
                pass

        def _reset_pathing() -> None:
            """Clear the PHASE_MOVE pathfinding generator/waypoint state (best-effort)."""
            state["path_gen"] = None
            state["path_points"] = None
            state["path_index"] = 0
            state["path_target"] = None

        def _ground_item_agents() -> list[int]:
            """Item-agent ids of ground drops within pickup_scan_range of the player.

            Sorted nearest-first; best-effort (empty list on any error)."""
            try:
                items = AgentArray.GetItemArray()
                if not items:
                    return []
                items = AgentArray.Filter.ByDistance(items, Player.GetXY(), float(pickup_scan_range))
                items = AgentArray.Sort.ByDistance(items, Player.GetXY())
                return [int(a) for a in items]
            except Exception:
                return []

        def _item_id_for_agent(agent_id: int) -> int:
            """Resolve a ground item-agent id to its inventory-style item_id (0 on error)."""
            try:
                return int(Agent.GetItemAgentItemID(int(agent_id)) or 0)
            except Exception:
                return 0

        def _drop_info(agent_id: int) -> dict:
            """Best-effort descriptor for a ground drop: name/model_id/rarity value+color/dist/owner.

            Never raises -- any field that can't be read is left as a safe default so the `drop`
            log line is always emitted (with raw model_id/agent_id at minimum) per the brief."""
            info = {
                "agent_id": int(agent_id),
                "item_id": 0,
                "model_id": -1,
                "item_name": "",
                "rarity_value": -1,
                "rarity": "unknown",
                "owner_id": -1,
                "dist": -1.0,
            }
            try:
                _ax, _ay = Agent.GetXY(int(agent_id))
                info["dist"] = round(float(Utils.Distance(Player.GetXY(), (_ax, _ay))), 1)
            except Exception:
                pass
            try:
                info["owner_id"] = int(Agent.GetItemAgentOwnerID(int(agent_id)))
            except Exception:
                pass
            item_id = _item_id_for_agent(agent_id)
            info["item_id"] = int(item_id)
            if item_id <= 0:
                return info
            try:
                info["model_id"] = int(Item.GetModelID(item_id))
            except Exception:
                pass
            try:
                Item.RequestName(item_id)
                info["item_name"] = str(Item.GetName(item_id) or "")
            except Exception:
                pass
            try:
                rarity_value, rarity_name = Item.Rarity.GetRarity(item_id)
                info["rarity_value"] = int(rarity_value)
                info["rarity"] = str(rarity_name or "unknown").lower()
            except Exception:
                pass
            return info

        def _scan_and_queue_drops(chest_id: int) -> None:
            """Log every drop and queue the purple-or-rarer (and unowned/own) ones for pickup."""
            queue: list[int] = []
            drops: list[dict] = []
            for agent_id in _ground_item_agents():
                info = _drop_info(agent_id)
                _chest_log(
                    "drop",
                    chest_id=int(chest_id),
                    agent_id=int(info["agent_id"]),
                    item_id=int(info["item_id"]),
                    model_id=int(info["model_id"]),
                    item_name=info["item_name"],
                    rarity=info["rarity"],
                    rarity_value=int(info["rarity_value"]),
                    owner_id=int(info["owner_id"]),
                    dist=info["dist"],
                )
                # _drop_info already fired Item.RequestName; remember the drop so PHASE_LOOT can
                # re-read the (by-then-resolved) name and emit it in the loot_done items array.
                if int(info["item_id"]) > 0:
                    drops.append({
                        "item_id": int(info["item_id"]),
                        "model_id": int(info["model_id"]),
                        "rarity": info["rarity"],
                    })
                rarity_value = int(info["rarity_value"])
                # owner_id 0 == unowned (free to loot); -1 == couldn't read (don't risk grabbing
                # another player's drop). Matches the HeroAI looter's owner==0 lock rule.
                owner_ok = int(info["owner_id"]) == 0
                if rarity_value >= keep_min_rarity and owner_ok:
                    queue.append(int(info["agent_id"]))
                else:
                    _chest_log(
                        "drop_skipped",
                        chest_id=int(chest_id),
                        agent_id=int(info["agent_id"]),
                        item_name=info["item_name"],
                        rarity=info["rarity"],
                        owner_id=int(info["owner_id"]),
                    )
            state["pickup_queue"] = queue
            state["pickup_scanned"] = True
            state["drop_items"] = drops

        def _tick_locked_chest_opener_service(node: BehaviorTree.Node):
            try:
                # gate: only in a ready explorable, alive, and NOT while HeroAI owns combat
                if not Map.IsExplorable() or Map.IsMapLoading() or not Map.IsMapReady():
                    _set_loot_suppressed(node, False)
                    _reset_pathing()
                    _own(node, False)
                    _enter(PHASE_IDLE)
                    state["chest_id"] = 0
                    return BehaviorTree.NodeState.RUNNING
                if Agent.IsDead(Player.GetAgentID()):
                    _set_loot_suppressed(node, False)
                    _reset_pathing()
                    _own(node, False)
                    _enter(PHASE_IDLE)
                    return BehaviorTree.NodeState.RUNNING

                now = Utils.GetBaseTimestamp()
                combat_active = bool(node.blackboard.get("COMBAT_ACTIVE", False))
                committed = state["phase"] != PHASE_IDLE

                # Accumulate combat_ms: while committed and fighting, this tick's elapsed time is
                # "legitimate fight time" that must NOT count against the commit timeout. Clamp the
                # delta so a paused/stalled tick can't inject a huge jump.
                last_tick = int(state["last_tick_ms"])
                tick_delta = 0
                if last_tick > 0:
                    tick_delta = max(0, min(1000, int(now) - last_tick))
                if committed and combat_active:
                    state["combat_ms"] = int(state["combat_ms"]) + tick_delta
                state["last_tick_ms"] = int(now)

                wall_held_ms = int(now - int(state["committed_ms"]))
                noncombat_held_ms = wall_held_ms - int(state["combat_ms"])

                # Hard backstop: absolute wall-clock cap (incl. combat). Protects against an
                # endless-spawn pack holding the route forever. Fires in any committed phase that is
                # still trying to reach/open the chest (NOT the post-open PHASE_PICKUP/PHASE_LOOT).
                if (
                    committed
                    and state["phase"] not in (PHASE_PICKUP, PHASE_LOOT)
                    and wall_held_ms > hard_timeout_ms
                ):
                    state["opened_ids"].add(state["chest_id"])
                    _chest_log(
                        "hard_timeout",
                        chest_id=int(state["chest_id"]),
                        phase=int(state["phase"]),
                        held_ms=wall_held_ms,
                        combat_ms=int(state["combat_ms"]),
                        dist=_chest_dist(),
                        combat_active=combat_active,
                        enemies_near=_enemies_near(),
                    )
                    if log:
                        _fail_log(
                            "LockedChestOpenerService",
                            f"Hard timeout on chest agent {state['chest_id']}; giving up and releasing route.",
                        )
                    _set_loot_suppressed(node, False)
                    _reset_pathing()
                    _own(node, False)
                    _enter(PHASE_IDLE)
                    state["chest_id"] = 0
                    state["combat_hold_logged"] = False
                    return BehaviorTree.NodeState.RUNNING

                # Commit timeout: while committed to a chest (and not yet picking up / looting), never
                # hold the route paused forever -- give up on an unreachable or stuck chest. Combat
                # time is EXCLUDED (subtracted via combat_ms) so legitimately fighting the chest's
                # enemy pack never trips this; only a sustained NON-combat stall does. The post-open
                # PHASE_PICKUP/PHASE_LOOT have their own per-item bound and are excluded here. Checked
                # before the combat gate so the accounting stays consistent every tick.
                if (
                    committed
                    and state["phase"] not in (PHASE_PICKUP, PHASE_LOOT)
                    and noncombat_held_ms > commit_timeout_ms
                ):
                    state["opened_ids"].add(state["chest_id"])
                    _nearby = _enemies_detail()
                    _chest_log(
                        "commit_timeout",
                        chest_id=int(state["chest_id"]),
                        phase=int(state["phase"]),
                        held_ms=wall_held_ms,
                        noncombat_held_ms=noncombat_held_ms,
                        combat_ms=int(state["combat_ms"]),
                        dist=_chest_dist(),
                        combat_active=combat_active,
                        enemies_near=len(_nearby),
                        enemies=_nearby,
                    )
                    if log:
                        _fail_log(
                            "LockedChestOpenerService",
                            f"Commit timeout on chest agent {state['chest_id']}; giving up and releasing route.",
                        )
                    _set_loot_suppressed(node, False)
                    _reset_pathing()
                    _own(node, False)
                    _enter(PHASE_IDLE)
                    state["chest_id"] = 0
                    state["combat_hold_logged"] = False
                    return BehaviorTree.NodeState.RUNNING

                if combat_active:
                    if state["phase"] != PHASE_IDLE:
                        # Committed to a chest: KEEP the route paused so combat can't pull us
                        # toward the next waypoint. PAUSE_MOVEMENT only gates the route's Move
                        # node, not HeroAI's own combat movement, so HeroAI still fights in place.
                        # Do NOT advance MOVE/INTERACT/DIALOG while in combat; resume after it clears.
                        _own(node, True)
                        if not state["combat_hold_logged"]:
                            state["combat_hold_logged"] = True
                            _nearby = _enemies_detail()
                            _chest_log(
                                "combat_hold",
                                chest_id=int(state["chest_id"]),
                                phase=int(state["phase"]),
                                dist=_chest_dist(),
                                enemies_near=len(_nearby),
                                enemies=_nearby,
                            )
                    else:
                        # Not committed: leave the route free; don't grab a chest mid-combat.
                        _own(node, False)
                        state["combat_hold_logged"] = False
                    return BehaviorTree.NodeState.RUNNING

                # combat cleared this tick -> allow a fresh combat_hold log on the next episode
                state["combat_hold_logged"] = False

                if state["phase"] == PHASE_IDLE:
                    if not _has_key():
                        return BehaviorTree.NodeState.RUNNING
                    chest = _find_chest()
                    if chest == 0:
                        return BehaviorTree.NodeState.RUNNING
                    state["chest_id"] = chest
                    state["interacts"] = 0
                    state["seen_window"] = False
                    state["committed_ms"] = int(now)
                    state["combat_ms"] = 0
                    state["last_progress_log_ms"] = 0
                    state["last_window_log_ms"] = 0
                    state["combat_hold_logged"] = False
                    state["pickup_queue"] = []
                    state["pickup_scanned"] = False
                    state["pickup_target"] = 0
                    state["pickup_target_started_ms"] = 0
                    state["pickup_last_move_ms"] = 0
                    state["drop_items"] = []
                    _reset_pathing()
                    state["best_dist"] = None
                    state["best_dist_ms"] = int(now)
                    _own(node, True)
                    # Suppress HeroAI auto-loot for the whole reach/open phase so it can't hijack our
                    # Player.Move toward a corpse-pile drop and pin us; restored when the chest opens.
                    _set_loot_suppressed(node, True)
                    _enter(PHASE_MOVE)
                    try:
                        _fx, _fy = Agent.GetXY(chest)
                        _found_dist = Utils.Distance(Player.GetXY(), (_fx, _fy))
                    except Exception:
                        _found_dist = 0
                    _chest_log("found", chest_id=int(chest), dist=round(float(_found_dist), 1), **_chest_gadget_state(chest))
                    if log:
                        _log(
                            "LockedChestOpenerService",
                            f"Found locked chest agent {chest}; moving to open it.",
                            message_type=Console.MessageType.Info,
                            log=log,
                        )
                    return BehaviorTree.NodeState.RUNNING

                chest = state["chest_id"]
                # In the post-open phases (PICKUP/LOOT) the chest gadget may already be invalid; the
                # chest is open and we only care about the ground drops now, so don't abort on it.
                post_open = state["phase"] in (PHASE_PICKUP, PHASE_LOOT)
                if not post_open and not Agent.IsValid(chest):
                    _set_loot_suppressed(node, False)
                    _reset_pathing()
                    _own(node, False)
                    _enter(PHASE_IDLE)
                    return BehaviorTree.NodeState.RUNNING

                if post_open:
                    cx, cy = (0.0, 0.0)
                    dist = -1.0
                else:
                    cx, cy = Agent.GetXY(chest)
                    dist = Utils.Distance(Player.GetXY(), (cx, cy))

                if state["phase"] == PHASE_MOVE:
                    if now - int(state["last_progress_log_ms"]) >= 3000:
                        state["last_progress_log_ms"] = int(now)
                        _chest_log(
                            "progress",
                            chest_id=int(chest),
                            dist=round(float(dist), 1),
                            wp=int(state["path_index"]),
                            wp_count=int(len(state["path_points"]) if state["path_points"] else 0),
                        )

                    # --- fast stall-abort -----------------------------------------------------
                    # Track the smallest chest distance seen. PHASE_MOVE only runs when combat is
                    # clear (the combat gate above returns first while fighting), so elapsed here is
                    # genuine NON-combat time. If best distance hasn't improved by > stall_progress_units
                    # for stall_abort_ms, we're wedged against geometry the planner can't get us past --
                    # bail now instead of holding the route paused for the full commit_timeout.
                    try:
                        if state["best_dist"] is None or float(dist) < float(state["best_dist"]) - float(stall_progress_units):
                            state["best_dist"] = float(dist)
                            state["best_dist_ms"] = int(now)
                        elif (
                            stall_abort_ms > 0
                            and dist > interact_range
                            and (int(now) - int(state["best_dist_ms"])) > int(stall_abort_ms)
                        ):
                            state["opened_ids"].add(int(chest))
                            _chest_log(
                                "stall_abort",
                                chest_id=int(chest),
                                phase=int(state["phase"]),
                                dist=round(float(dist), 1),
                                best_dist=round(float(state["best_dist"]), 1),
                                stuck_ms=int(now) - int(state["best_dist_ms"]),
                                wp=int(state["path_index"]),
                                wp_count=int(len(state["path_points"]) if state["path_points"] else 0),
                            )
                            if log:
                                _fail_log(
                                    "LockedChestOpenerService",
                                    f"Stall abort on chest agent {chest} (stuck at dist {round(float(dist),1)}); releasing route.",
                                )
                            _set_loot_suppressed(node, False)
                            _reset_pathing()
                            _own(node, False)
                            _enter(PHASE_IDLE)
                            state["chest_id"] = 0
                            state["combat_hold_logged"] = False
                            return BehaviorTree.NodeState.RUNNING
                    except Exception:
                        pass

                    if dist <= interact_range:
                        _chest_log("move_done", chest_id=int(chest), dist=round(float(dist), 1))
                        _reset_pathing()
                        _enter(PHASE_INTERACT)
                        return BehaviorTree.NodeState.RUNNING

                    # --- pathfinding move -----------------------------------------------------
                    # Walk to the chest along a PATHFOUND route (the same AutoPathing planner the
                    # route's Move node uses) instead of a single raw Player.Move(cx, cy), which is a
                    # DIRECT move with no navigation and walks straight into walls after big fights.
                    try:
                        from ...Pathing import AutoPathing

                        target = state["path_target"]
                        chest_moved = (
                            target is None
                            or abs(float(cx) - float(target[0])) > float(interact_range)
                            or abs(float(cy) - float(target[1])) > float(interact_range)
                        )

                        # (Re)kick a plan if we have none, the chest drifted, or our waypoints ran out
                        # before reaching interact range. Throttle replans so a failing plan can't spin.
                        need_plan = (
                            state["path_gen"] is None
                            and state["path_points"] is None
                        ) or (
                            state["path_points"] is not None
                            and state["path_index"] >= len(state["path_points"])
                        ) or chest_moved
                        if need_plan and (int(now) - int(state["path_replan_ms"]) >= 1500 or state["path_target"] is None):
                            state["path_gen"] = AutoPathing().get_path_to(float(cx), float(cy), margin=250)
                            state["path_points"] = None
                            state["path_index"] = 0
                            state["path_target"] = (float(cx), float(cy))
                            state["path_replan_ms"] = int(now)
                            _chest_log("pathing", chest_id=int(chest), event="plan_start", dist=round(float(dist), 1))

                        # Drive the planner generator one step per tick; on StopIteration the .value is
                        # the resolved [(x, y), ...] waypoint list (empty on planner failure).
                        if state["path_gen"] is not None:
                            try:
                                next(state["path_gen"])
                            except StopIteration as path_result:
                                pts = list(path_result.value or [])
                                state["path_gen"] = None
                                state["path_points"] = pts
                                state["path_index"] = 0
                                _chest_log("pathing", chest_id=int(chest), event="plan_done", wp_count=int(len(pts)))
                            # still resolving the path this tick
                            if state["path_gen"] is not None:
                                return BehaviorTree.NodeState.RUNNING

                        pts = state["path_points"]
                        if pts:
                            # advance past waypoints we're already on top of
                            while state["path_index"] < len(pts):
                                wx, wy = pts[state["path_index"]]
                                if Utils.Distance(Player.GetXY(), (wx, wy)) <= interact_range:
                                    state["path_index"] += 1
                                else:
                                    break
                            if state["path_index"] < len(pts):
                                wx, wy = pts[state["path_index"]]
                                if int(now) - int(state["last_move_ms"]) >= 500:
                                    Player.Move(float(wx), float(wy))
                                    state["last_move_ms"] = int(now)
                                return BehaviorTree.NodeState.RUNNING
                            # waypoints exhausted but not yet in interact range -> fall through to
                            # re-plan next tick (need_plan picks it up); nudge straight meanwhile.

                        # No usable path yet (planner failed/empty) -> fall back to the direct move so
                        # near/LOS chests still work exactly as before.
                        if int(now) - int(state["last_move_ms"]) >= 500:
                            Player.Move(float(cx), float(cy))
                            state["last_move_ms"] = int(now)
                    except Exception:
                        # Pathing fault must never break the tick: fall back to the original direct move.
                        try:
                            if int(now) - int(state["last_move_ms"]) >= 500:
                                Player.Move(float(cx), float(cy))
                                state["last_move_ms"] = int(now)
                        except Exception:
                            pass
                    return BehaviorTree.NodeState.RUNNING

                if state["phase"] == PHASE_INTERACT:
                    Player.Interact(chest, False)
                    state["seen_window"] = False
                    state["interacts"] = int(state["interacts"]) + 1
                    _chest_log("interact", chest_id=int(chest), interacts=int(state["interacts"]))
                    _enter(PHASE_DIALOG)
                    state["last_dialog_ms"] = 0
                    return BehaviorTree.NodeState.RUNNING

                if state["phase"] == PHASE_DIALOG:
                    if now - int(state["last_window_log_ms"]) >= 2000:
                        state["last_window_log_ms"] = int(now)
                        try:
                            _win_visible = bool(UIManager.IsLockedChestWindowVisible())
                        except Exception:
                            _win_visible = False
                        _chest_log(
                            "window_check",
                            chest_id=int(chest),
                            phase=int(state["phase"]),
                            is_visible=_win_visible,
                        )
                    if now - int(state["phase_started_ms"]) > open_timeout_ms:
                        state["opened_ids"].add(chest)
                        _set_loot_suppressed(node, False)
                        _reset_pathing()
                        _own(node, False)
                        _enter(PHASE_IDLE)
                        _chest_log("timeout", chest_id=int(chest))
                        if log:
                            _fail_log(
                                "LockedChestOpenerService",
                                f"Timed out opening chest agent {chest}; skipping it.",
                            )
                        return BehaviorTree.NodeState.RUNNING
                    if UIManager.IsLockedChestWindowVisible():
                        if not state["seen_window"]:
                            state["seen_window"] = True
                            _chest_log("window_seen", chest_id=int(chest))
                        if now - int(state["last_dialog_ms"]) >= dialog_interval_ms:
                            Player.SendDialog(2)
                            state["last_dialog_ms"] = int(now)
                            _chest_log("dialog_sent", chest_id=int(chest))
                        return BehaviorTree.NodeState.RUNNING
                    # window not visible right now
                    if state["seen_window"]:
                        # window was up and is now gone -> chest opened. Re-enable HeroAI looting now
                        # so the chest's own drops get looted (we still self-loot purple+ in PHASE_PICKUP).
                        state["opened_ids"].add(chest)
                        _set_loot_suppressed(node, False)
                        _chest_log("opened", chest_id=int(chest), **_chest_gadget_state(chest))
                        _enter(PHASE_PICKUP)
                        return BehaviorTree.NodeState.RUNNING
                    if now - int(state["phase_started_ms"]) < window_grace_ms:
                        # keep waiting for the window to appear; do NOT assume opened yet
                        return BehaviorTree.NodeState.RUNNING
                    if int(state["interacts"]) <= interact_retries:
                        # retry the interact once -- handles a missed first interact
                        Player.Interact(chest, False)
                        state["interacts"] = int(state["interacts"]) + 1
                        _enter(PHASE_DIALOG)
                        _chest_log("interact", chest_id=int(chest), interacts=int(state["interacts"]))
                        return BehaviorTree.NodeState.RUNNING
                    # no window after grace + retry: treat as opened / not actually locked
                    state["opened_ids"].add(chest)
                    _set_loot_suppressed(node, False)
                    _chest_log("no_key_skip", chest_id=int(chest))
                    _enter(PHASE_PICKUP)
                    return BehaviorTree.NodeState.RUNNING

                if state["phase"] == PHASE_PICKUP:
                    # We still OWN the bot here (PAUSE_MOVEMENT held) so the route can't walk us off
                    # the drops while we self-loot the purple-or-rarer ones. Drops take a beat to hit
                    # the ground after the chest opens, so wait window_grace_ms before the first scan.
                    if not state["pickup_scanned"]:
                        if now - int(state["phase_started_ms"]) < window_grace_ms:
                            return BehaviorTree.NodeState.RUNNING
                        _scan_and_queue_drops(chest)
                        _chest_log(
                            "pickup_scan_done",
                            chest_id=int(chest),
                            keep_count=int(len(state["pickup_queue"])),
                        )
                        if not state["pickup_queue"]:
                            _enter(PHASE_LOOT)
                            return BehaviorTree.NodeState.RUNNING

                    # No active pickup target -> pop the next queued purple+ drop.
                    if int(state["pickup_target"]) == 0:
                        # drop any already-gone agents off the front of the queue
                        target = 0
                        while state["pickup_queue"]:
                            candidate = int(state["pickup_queue"].pop(0))
                            if candidate != 0 and Agent.IsValid(candidate):
                                target = candidate
                                break
                        if target == 0:
                            _chest_log("pickup_all_done", chest_id=int(chest))
                            _enter(PHASE_LOOT)
                            return BehaviorTree.NodeState.RUNNING
                        state["pickup_target"] = target
                        state["pickup_target_started_ms"] = int(now)
                        state["pickup_last_move_ms"] = 0
                        _pi = _drop_info(target)
                        _chest_log(
                            "pickup_attempt",
                            chest_id=int(chest),
                            agent_id=int(target),
                            item_name=_pi["item_name"],
                            rarity=_pi["rarity"],
                            dist=_pi["dist"],
                        )
                        return BehaviorTree.NodeState.RUNNING

                    target = int(state["pickup_target"])

                    # Gone from the ground item array -> we (or someone) grabbed it. Success.
                    try:
                        still_on_ground = target in AgentArray.GetItemArray()
                    except Exception:
                        still_on_ground = False
                    if not still_on_ground or not Agent.IsValid(target):
                        _pi = _drop_info(target)
                        _chest_log(
                            "pickup_done",
                            chest_id=int(chest),
                            agent_id=int(target),
                            item_name=_pi["item_name"],
                        )
                        state["pickup_target"] = 0
                        return BehaviorTree.NodeState.RUNNING

                    # Per-item timeout so a blocked/unreachable drop can't hang the service.
                    if now - int(state["pickup_target_started_ms"]) > pickup_item_timeout_ms:
                        _chest_log(
                            "pickup_failed",
                            chest_id=int(chest),
                            agent_id=int(target),
                            reason="timeout",
                            dist=round(float(Utils.Distance(Player.GetXY(), Agent.GetXY(target))), 1),
                        )
                        state["pickup_target"] = 0
                        return BehaviorTree.NodeState.RUNNING

                    # Walk to the drop, then interact to loot it (same primitives the chest move uses).
                    try:
                        ix, iy = Agent.GetXY(target)
                    except Exception:
                        _chest_log("pickup_failed", chest_id=int(chest), agent_id=int(target), reason="no_xy")
                        state["pickup_target"] = 0
                        return BehaviorTree.NodeState.RUNNING
                    idist = Utils.Distance(Player.GetXY(), (ix, iy))
                    if idist <= interact_range:
                        Player.Interact(target, False)
                    elif now - int(state["pickup_last_move_ms"]) >= 500:
                        Player.Move(ix, iy)
                        state["pickup_last_move_ms"] = int(now)
                    return BehaviorTree.NodeState.RUNNING

                if state["phase"] == PHASE_LOOT:
                    _set_loot_suppressed(node, False)   # ensure HeroAI looting is back on
                    _own(node, False)   # hand off drops to HeroAI looter
                    if now - int(state["phase_started_ms"]) >= loot_settle_ms:
                        # Names were RequestName'd at scan time (>= loot_settle_ms ago), so the async
                        # request has had time to land: re-read them now to de-blank the drop records.
                        # One resolved name per model_id de-blanks all of that model's history offline,
                        # so even partial resolution is a full win. Bounded by the drop count; guarded.
                        named = []
                        for d in (state.get("drop_items") or []):
                            iid = int(d.get("item_id") or 0)
                            try:
                                nm = str(Item.GetName(iid) or "") if iid > 0 else ""
                            except Exception:
                                nm = ""
                            named.append({
                                "item_id": iid,
                                "model_id": int(d.get("model_id") or -1),
                                "name": nm,
                                "rarity": d.get("rarity") or "unknown",
                            })
                        _chest_log("loot_done", chest_id=int(chest), items=named)
                        state["drop_items"] = []
                        state["chest_id"] = 0
                        _enter(PHASE_IDLE)
                    return BehaviorTree.NodeState.RUNNING
            except Exception:
                # A service fault must NEVER break the BT tick and must NEVER leave HeroAI looting
                # stuck off. Best-effort release ownership and restore looting.
                try:
                    _set_loot_suppressed(node, False)
                except Exception:
                    pass
                try:
                    _own(node, False)
                except Exception:
                    pass
            return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ConditionNode(
                name="LockedChestOpenerService",
                condition_fn=_tick_locked_chest_opener_service,
            )
        )

    @staticmethod
    def ConsumableService(
        modelID_or_encStr: int,
        effect_name: str = "",
        *,
        effect_id: int = 0,
        effect_ids: list[int] | None = None,
        require_effect_id: bool = False,
        use_where: str = "explorable",
        target_morale: int | None = None,
        party_wide_morale: bool = False,
        target_alcohol_level: int | None = None,
        blocked_effect_id: int = 0,
        fallback_duration_ms: int = 0,
        check_interval_ms: int = 5000,
        aftercast_ms: int = 500,
        debug: bool = False,
    ) -> BehaviorTree:
        """
        Build a background service tree that keeps one consumable effect active in explorable maps.

        Meta:
          Expose: true
          Audience: advanced
          Display: Consumable Service
          Purpose: Run a generic consumable upkeep service for any model/effect pair.
          UserDescription: Use this as a service tree when you want a consumable to be used automatically while exploring.
          Notes: Supports effect, morale, alcohol, outpost sweet, party item, and fallback-duration consumable guards.
        """
        preset = None
        resolved_numeric_model_id = int(modelID_or_encStr)
        for candidate in BTUpkeepers.CONSUMABLE_UPKEEP_PRESETS.values():
            candidate_model_id = candidate.get("model_id")
            if not isinstance(candidate_model_id, int):
                continue
            if int(candidate_model_id) != resolved_numeric_model_id:
                continue
            preset = candidate
            break
        if preset is not None:
            effect_name = effect_name or str(preset.get("effect_name", "") or "")
            effect_id = int(effect_id or preset.get("effect_id", 0) or 0)
            if effect_ids is None:
                effect_ids = list(preset.get("effect_ids", []) or [])
            require_effect_id = bool(require_effect_id or preset.get("require_effect_id", False))
            use_where = str(preset.get("use_where", use_where) or use_where)
            if target_morale is None and preset.get("target_morale") is not None:
                target_morale = int(preset["target_morale"])
            party_wide_morale = bool(party_wide_morale or preset.get("party_wide_morale", False))
            if target_alcohol_level is None and preset.get("target_alcohol_level") is not None:
                target_alcohol_level = int(preset["target_alcohol_level"])
            blocked_effect_id = int(blocked_effect_id or preset.get("blocked_effect_id", 0) or 0)
            fallback_duration_ms = int(fallback_duration_ms or preset.get("fallback_duration_ms", 0) or 0)
            check_interval_ms = int(preset.get("check_interval_ms", check_interval_ms) or check_interval_ms)
            aftercast_ms = int(preset.get("aftercast_ms", aftercast_ms) or aftercast_ms)

        resolved_model_id = BTItems._resolve_model_id_value(modelID_or_encStr)
        resolved_effect_name = effect_name or CONSUMABLE_MODELID_TO_EFFECT_NAME.get(int(resolved_model_id), "")
        configured_effect_ids = tuple(int(value) for value in (effect_ids or []) if int(value or 0) > 0)
        service_key = (
            f"upkeep_service:consumable:{resolved_model_id}:{resolved_effect_name}:{effect_id}:{configured_effect_ids}:"
            f"{use_where}:{target_morale}:{target_alcohol_level}:{blocked_effect_id}:{fallback_duration_ms}"
        )

        def _effect_upkeep_ids() -> list[int]:
            ids = [int(effect_id)] if int(effect_id or 0) > 0 else []
            ids.extend(configured_effect_ids)
            if resolved_effect_name:
                skill_id = int(GLOBAL_CACHE.Skill.GetID(resolved_effect_name) or 0)
                if skill_id > 0:
                    ids.append(skill_id)
            return ids

        def _base_runtime_blocks_use() -> bool:
            if not BTUpkeepers._can_run_local_consumable_service():
                return True
            if not BTUpkeepers._can_use_consumable_here(use_where):
                return True
            return False

        def _use_attempt_throttle_blocks_use(node: BehaviorTree.Node) -> bool:
            return not BTUpkeepers._service_tick_due(node, service_key, check_interval_ms)

        def _effect_upkeep_blocks_use(node: BehaviorTree.Node) -> bool:
            active_effect_ids = _effect_upkeep_ids()
            if require_effect_id and not active_effect_ids:
                return True
            headless_cached_data = node.blackboard.get("headless_heroai_cached_data")
            if active_effect_ids and BTUpkeepers._has_any_shared_effect_for_agent(
                Player.GetAgentID(),
                active_effect_ids,
                headless_cached_data=headless_cached_data,
            ):
                return True
            return False

        def _morale_blocks_use() -> bool:
            if target_morale is None:
                return False

            if not party_wide_morale:
                shared_player_morale = BTUpkeepers._get_party_morale_debug_snapshot().get('player_morale')
                if shared_player_morale is None:
                    return True
                return int(shared_player_morale) >= int(target_morale)

            party_morale = BTUpkeepers._min_party_morale()
            if party_morale is None:
                return True
            return party_morale >= int(target_morale)

        def _alcohol_blocks_use() -> bool:
            if target_alcohol_level is None:
                return False
            return BTUpkeepers._get_alcohol_level() >= int(target_alcohol_level)

        def _blocked_effect_blocks_use(node: BehaviorTree.Node) -> bool:
            if int(blocked_effect_id or 0) <= 0:
                return False
            headless_cached_data = node.blackboard.get("headless_heroai_cached_data")
            return BTUpkeepers._has_any_shared_effect_for_agent(
                Player.GetAgentID(),
                [int(blocked_effect_id)],
                headless_cached_data=headless_cached_data,
            )

        def _fallback_duration_blocks_use(node: BehaviorTree.Node) -> bool:
            if int(fallback_duration_ms or 0) <= 0:
                return False
            state = node.blackboard.setdefault(service_key, {})
            last_used_ms = int(state.get("last_used_ms", 0) or 0)
            if last_used_ms <= 0:
                return False
            from ...Py4GWcorelib import Utils

            return int(Utils.GetBaseTimestamp()) - last_used_ms < int(fallback_duration_ms)

        def _record_fallback_duration_start(node: BehaviorTree.Node) -> None:
            if int(fallback_duration_ms or 0) <= 0:
                return
            from ...Py4GWcorelib import Utils

            state = node.blackboard.setdefault(service_key, {})
            state["last_used_ms"] = int(Utils.GetBaseTimestamp())

        def _broadcast_consumable_message(node: BehaviorTree.Node) -> bool:
            sender_email = str(Player.GetAccountEmail() or "")
            if not sender_email:
                return False

            skill_id = int(GLOBAL_CACHE.Skill.GetID(resolved_effect_name) or 0)
            params = (int(resolved_model_id), skill_id, 0, 0)

            headless_cached_data = node.blackboard.get("headless_heroai_cached_data")
            if headless_cached_data is not None:
                targets = list(getattr(getattr(headless_cached_data, "party", None), "accounts", {}).values())
            else:
                targets = list(GLOBAL_CACHE.ShMem.GetAllAccountData() or [])

            if not targets:
                return False

            filter_effect_ids = tuple(effect_id for effect_id in _effect_upkeep_ids() if int(effect_id) > 0)
            sent_any = False
            target_debug_rows: list[str] = []
            for account in targets:
                account_email = str(getattr(account, "AccountEmail", "") or "")
                if not account_email:
                    continue
                agent_id = int(getattr(getattr(account, "AgentData", None), "AgentID", 0) or 0)
                account_morale = int(getattr(getattr(account, "AgentData", None), "Morale", 0) or 0)

                if target_morale is not None:
                    if account_morale <= 0:
                        target_debug_rows.append(
                            f"skip:{account_email}:agent={agent_id}:morale={account_morale}:reason=no_shared_morale"
                        )
                        continue
                    if account_morale >= int(target_morale):
                        target_debug_rows.append(
                            f"skip:{account_email}:agent={agent_id}:morale={account_morale}:reason=morale_capped"
                        )
                        continue

                account_effect_ids: set[int] = set()
                if filter_effect_ids and agent_id > 0:
                    try:
                        from HeroAI.utils import GetEffectAndBuffIds

                        account_effect_ids = {int(value) for value in GetEffectAndBuffIds(agent_id, cached_data=headless_cached_data) if int(value) > 0}
                    except Exception:
                        buffs = getattr(getattr(getattr(account, "AgentData", None), "Buffs", None), "Buffs", [])
                        account_effect_ids = {int(getattr(buff, "SkillId", 0) or 0) for buff in buffs if int(getattr(buff, "SkillId", 0) or 0) > 0}

                if filter_effect_ids and any(effect_id in account_effect_ids for effect_id in filter_effect_ids):
                    target_debug_rows.append(
                        f"skip:{account_email}:agent={agent_id}:effects={sorted(account_effect_ids)}"
                    )
                    continue
                GLOBAL_CACHE.ShMem.SendMessage(sender_email, account_email, SharedCommandType.PCon, params)
                target_debug_rows.append(
                    f"send:{account_email}:agent={agent_id}:effects={sorted(account_effect_ids)}"
                )
                sent_any = True
            BTUpkeepers._log_debug(
                "ConsumableService",
                (
                    f"Broadcast decision: model={int(resolved_model_id)} sender={sender_email} "
                    f"effect_name={resolved_effect_name or '<none>'} effect_ids={list(filter_effect_ids)} "
                    f"target_morale={target_morale} "
                    f"results=[{'; '.join(target_debug_rows) or '<none>'}]"
                ),
                enabled=debug,
            )
            return sent_any

        def _tick_consumable_service(node: BehaviorTree.Node) -> BehaviorTree.NodeState:
            if _base_runtime_blocks_use():
                BTUpkeepers._log_debug(
                    "ConsumableService",
                    (
                        f"Base runtime blocked: model={int(resolved_model_id)} map_loading={Map.IsMapLoading()} "
                        f"map_valid={Checks.Map.MapValid()} map_ready={Map.IsMapReady()} "
                        f"player_dead={Agent.IsDead(Player.GetAgentID())}"
                    ),
                    enabled=debug,
                )
                return BehaviorTree.NodeState.RUNNING

            if _use_attempt_throttle_blocks_use(node):
                return BehaviorTree.NodeState.RUNNING

            # Morale / death-penalty consumables: Honeycomb-style party morale and self-only morale.
            if _morale_blocks_use():
                return BehaviorTree.NodeState.RUNNING

            # Alcohol consumables: maintain drunk level instead of checking a normal skill effect.
            if _alcohol_blocks_use():
                BTUpkeepers._log_debug(
                    "ConsumableService",
                    (
                        f"Alcohol blocked use: model={int(resolved_model_id)} "
                        f"alcohol_level={BTUpkeepers._get_alcohol_level()} target={target_alcohol_level}"
                    ),
                    enabled=debug,
                )
                return BehaviorTree.NodeState.RUNNING

            # Party item / tonic lockouts: wait while the blocking effect is active.
            if _blocked_effect_blocks_use(node):
                BTUpkeepers._log_debug(
                    "ConsumableService",
                    f"Blocked-effect prevented use: model={int(resolved_model_id)} blocked_effect_id={int(blocked_effect_id)}",
                    enabled=debug,
                )
                return BehaviorTree.NodeState.RUNNING

            # Consumables without reliable effect visibility: local cooldown after a successful use attempt.
            if _fallback_duration_blocks_use(node):
                BTUpkeepers._log_debug(
                    "ConsumableService",
                    (
                        f"Fallback duration blocked use: model={int(resolved_model_id)} "
                        f"fallback_duration_ms={int(fallback_duration_ms)}"
                    ),
                    enabled=debug,
                )
                return BehaviorTree.NodeState.RUNNING

            if _broadcast_consumable_message(node):
                _record_fallback_duration_start(node)
                return BehaviorTree.NodeState.RUNNING

            return BehaviorTree.NodeState.RUNNING

        return BehaviorTree(
            BehaviorTree.ConditionNode(
                name=f"ConsumableService({resolved_model_id})",
                condition_fn=_tick_consumable_service,
            )
        )
