"""Thin widget stub — real code lives in py4gw/scripts/snowball_flag_test (pull-safe).

This folder is untracked in the fresh fork, so `git -C fresh pull` never touches
it. Manual hero-flag experiment for snowball-zone avoidance (notes/py4gw/
snowball-avoidance-plan.md, risk F1): flag the hero ball out of a boulder lane
mid-fight and watch whether it holds.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules keeps the cached modules;
# purge just our experiment module so a reload picks up fresh code.
sys.modules.pop("snowball_flag_test.experiment", None)

from snowball_flag_test.experiment import MODULE_ICON, MODULE_NAME, main  # noqa: E402,F401

if __name__ == "__main__":
    main()
