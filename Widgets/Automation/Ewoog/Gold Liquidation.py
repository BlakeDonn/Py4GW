"""Thin widget stub - real code lives in py4gw/scripts/gold_liquidation (pull-safe).

This folder (and its .widget marker) is untracked in the fresh fork, so
`git -C fresh pull` never touches it. Widget name = filename = "Gold Liquidation".
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules keeps the cached package;
# purge it so a widget reload always picks up fresh code from scripts/.
for _mod_name in [
    m for m in list(sys.modules)
    if m == "gold_liquidation" or m.startswith("gold_liquidation.")
]:
    del sys.modules[_mod_name]

from gold_liquidation.widget import main

if __name__ == "__main__":
    main()
