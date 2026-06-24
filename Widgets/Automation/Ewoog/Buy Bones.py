"""Thin widget stub - real code lives in py4gw/scripts/buy_bones (pull-safe).

The Ewoog folder's shared .widget marker makes this file a widget; the widget name
is the filename = "Buy Bones". Stand your character at a Material Trader, set the
number of stacks (250 each), and click Buy — it buys Bone in trader batches until
the target is reached, then stops.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules keeps the cached package;
# purge it so a reload always picks up fresh code from scripts/.
for _mod_name in [m for m in list(sys.modules) if m == "buy_bones" or m.startswith("buy_bones.")]:
    del sys.modules[_mod_name]

from buy_bones.widget import main

if __name__ == "__main__":
    main()
