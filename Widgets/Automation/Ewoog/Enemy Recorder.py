"""Thin widget stub — real code lives in py4gw/scripts/ecto_bot (pull-safe).

This folder (and its .widget marker) is untracked in the fresh fork, so
`git -C fresh pull` never touches it. Always-on ~2 Hz enemy-position sampler;
writes enemy_positions_<pid>.jsonl for the dashboard's mob-map layers.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules keeps the cached modules;
# purge just our enemy modules so a reload picks up fresh code (narrow on purpose
# — ecto_bot is shared by other tools loaded in the same client).
for _mod_name in ("ecto_bot.enemy_recorder", "ecto_bot.enemy_map"):
    sys.modules.pop(_mod_name, None)

from ecto_bot.enemy_recorder import main

if __name__ == "__main__":
    main()
