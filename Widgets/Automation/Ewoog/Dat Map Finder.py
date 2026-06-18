"""Thin widget stub — real code lives in py4gw/scripts/ecto_bot (pull-safe).

This folder (and its .widget marker) is untracked in the fresh fork, so
`git -C fresh pull` never touches it. Recovers gw.dat file_ids for captured
maps (Frostmaw 630-634) by geometry fingerprint, so their terrain art can be
exported from GWMB (gwmb_map_<file_id>). Reads the dat, not instance memory —
safe on an idle client; don't run it on a live farm just to be tidy.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules keeps the cached modules;
# purge just our finder modules so a reload picks up fresh code (narrow on
# purpose — ecto_bot is shared by other tools loaded in the same client).
for _mod_name in ("ecto_bot.dat_map_finder", "ecto_bot.dat_fingerprint", "ecto_bot.pmap"):
    sys.modules.pop(_mod_name, None)

from ecto_bot.dat_map_finder import main

if __name__ == "__main__":
    main()
