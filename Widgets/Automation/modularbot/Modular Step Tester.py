"""
Modular Step Tester widget entry point.

Thin wrapper that exposes Sources.modular_data.tools.step_tester inside the
Widgets tree so a single modular step can be run in isolation from Widget
Manager. Disposable launcher only (fresh/ is gitignored and pull-overwritten);
the real tool lives in Sources/modular_data/tools/step_tester.py. Mirrors the
sibling "Modular Tester.py" / "ModularBot Helper.py" wrappers.
"""

import PyImGui

from Sources.modular_data.tools import step_tester
from Py4GWCoreLib.modular.widget_runtime import guarded_widget_main


MODULE_NAME = "Modular Step Tester"
MODULE_TAGS = ["Automation", "modular_bot"]


def main():
    guarded_widget_main(
        MODULE_NAME,
        step_tester.main,
        get_bot=step_tester.get_bot,
    )


def tooltip():
    PyImGui.set_next_window_size((430, 0))
    PyImGui.begin_tooltip()
    PyImGui.text(MODULE_NAME)
    PyImGui.separator()
    PyImGui.text_wrapped(
        "Pick one registered modular step type, fill its params (Use Current "
        "grabs live XY / map / target), and run it in isolation through "
        "ModularBot. Best first smoke test of the JSON -> BT -> game pipeline."
    )
    PyImGui.text_wrapped("Wrapper for Sources/modular_data/tools/step_tester.py")
    PyImGui.end_tooltip()


if __name__ == "__main__":
    main()
