"""Thin widget stub — real code lives in py4gw/scripts/dragon_moss (pull-safe).

This folder (and its .widget marker) is untracked in the fresh fork, so
`git -C fresh pull` never touches it. Keep this the ONLY entry point — loading
a second stub would tick the tree twice per frame.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules would keep the cached
# dragon_moss package; purge it so a widget reload always picks up fresh code.
# Stop the bot before reloading - the running tree is discarded.
for _mod_name in [m for m in list(sys.modules) if m == "dragon_moss" or m.startswith("dragon_moss.")]:
    del sys.modules[_mod_name]

from dragon_moss.main import main

if __name__ == "__main__":
    main()
