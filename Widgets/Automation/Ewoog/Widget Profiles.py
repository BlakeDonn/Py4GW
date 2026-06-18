"""Thin widget stub - real code lives in py4gw/scripts/widget_profiles (pull-safe).

This folder (and its .widget marker) is untracked in the fresh fork, so
`git -C fresh pull` never touches it. Widget name = filename = "Widget Profiles".

Per-account widget activation profiles: snapshot the enabled widget set per
account email and re-apply it on login, so each of your accounts loads with its
own set of activated widgets.
"""

import sys

SCRIPTS_DIR = r"C:\Users\17274\code\py4gw\scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# "Reload Widgets" re-execs this stub but sys.modules keeps the cached package;
# purge it so a widget reload always picks up fresh code from scripts/.
for _mod_name in [m for m in list(sys.modules) if m == "widget_profiles" or m.startswith("widget_profiles.")]:
    del sys.modules[_mod_name]

from widget_profiles.widget import main

if __name__ == "__main__":
    main()
