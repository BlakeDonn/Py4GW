"""
Ecto Recipe Recorder + Workbench.

Two windows from one widget, sharing script_helper's recorded-steps list:

  * "Modular Coder Assistant"  — the stock recorder, unchanged (records dialogs,
    AutoPath, exit_map/travel, interacts). We just run it.
  * "Ecto Step Workbench"      — our addition: a readable list of the recorded
    steps with per-step Run / move up / move down / delete, plus Run All / Stop.
    "Run" builds a one-off inline ModularBot phase from that step (or the whole
    list) so you can test a piece, then keep it or delete + re-record.

The recorded recipe is also mirrored to notes/ecto-bot/recorder/ on every change
(ecto_bot.recipe_sink) so it can be read off disk with no copy/paste.

Enable THIS widget instead of the stock "Modular Coder Assistant" (don't run both
at once — they share module state). Disposable launcher in gitignored fresh/; the
real, tested logic lives in scripts/ecto_bot/{recipe_sink,recipe_editor}.py.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

# Bootstrap our umbrella scripts/ onto sys.path so `ecto_bot` is importable.
# fresh/Widgets/Automation/modularbot/<this> -> parents[4] == umbrella root.
_SCRIPTS = str(Path(__file__).resolve().parents[4] / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import PyImGui

from Sources.modular_data.tools import script_helper
from Py4GWCoreLib.modular.widget_runtime import guarded_widget_main
from Py4GWCoreLib.modular import ModularBot
from Py4GWCoreLib.modular.recipes.modular_block import build_inline_modular_phase
from Py4GWCoreLib.modular.paths import modular_data_root

from ecto_bot.recipe_sink import RecipeSink, default_output_dir
from ecto_bot import diag
from ecto_bot.recipe_editor import (
    delete_step,
    load_block_steps,
    make_auto_toggle_step,
    make_set_combat_engine_step,
    move_step,
    summarize_step,
)

MODULE_NAME = "Ecto Recipe Recorder"
MODULE_TAGS = ["Automation", "modular_bot"]

_sink = RecipeSink()

# Workbench test-run state (separate from script_helper's own replay bot).
_run_bot: "ModularBot | None" = None
_run_active = False
_run_status = ""

# Durable diagnostics the offline side (Claude / tests) can read:
# notes/ecto-bot/recorder/{errors.log, pyimgui_api.txt, widget_status.txt}.
_DIAG_DIR = default_output_dir()
_errlog = diag.ErrorLog(_DIAG_DIR)
_frame = 0

# One-time on import: dump the live PyImGui API surface so widget code is written
# against ground truth instead of guessing (both native crashes came from guesses).
try:
    diag.write_artifact(
        _DIAG_DIR,
        "pyimgui_api.txt",
        diag.format_module_api(
            PyImGui,
            enum_attrs=(
                "TableFlags", "TableColumnFlags", "TableRowFlags", "WindowFlags",
                "ImGuiCol", "ImGuiCond", "SelectableFlags", "InputTextFlags",
            ),
        ),
    )
    _errlog.write(f"import OK — {MODULE_NAME}; PyImGui API dumped")
except Exception as _exc:  # diagnostics must never break widget load
    try:
        _errlog.record(_exc, context="import probe")
    except Exception:
        pass


def _recorded_steps() -> list:
    """Live reference to script_helper's recorded-steps list (the real object).

    Returns the actual module-global list even when empty, so appends/deletes/
    reorders mutate what script_helper records (a falsy ``or []`` would hand back
    a throwaway list).
    """
    steps = getattr(script_helper, "_dialog_recorder_steps", None)
    return steps if isinstance(steps, list) else []


def _append_step(step: dict) -> None:
    steps = _recorded_steps()
    if isinstance(steps, list):
        steps.append(step)


def _load_block_into_workbench(rel_path: str) -> None:
    """Replace the workbench list with the steps from a modular block JSON.

    ``rel_path`` is relative to Sources/modular_data, e.g.
    ``missions/nightfall/jokanur_diggings.json``. Mutates the live list that
    script_helper owns so the rest of the workbench keeps working unchanged.
    """
    global _run_status
    try:
        path = Path(modular_data_root()) / rel_path
        loaded = load_block_steps(str(path))
        steps = _recorded_steps()
        steps[:] = loaded
        _run_status = f"loaded {len(loaded)} step(s) from {rel_path.split('/')[-1]}"
    except Exception as exc:
        _run_status = f"load failed: {exc}"


def _mirror_to_disk() -> None:
    try:
        recipe_json = script_helper._dialog_recorder_payload()
        sidecar = script_helper._dialog_recorder_payload_with_appendix()
    except Exception:
        return
    _sink.update(recipe_json, sidecar_text=sidecar)


def _start_run(subset: list) -> None:
    global _run_bot, _run_active, _run_status
    steps = [dict(s) for s in subset if isinstance(s, dict)]
    if not steps:
        _run_status = "nothing to run"
        return
    try:
        if _run_bot is not None:
            _run_bot.stop(reason="workbench restart")
        phase = build_inline_modular_phase(
            display_name="Ecto Workbench Run",
            name="Run Workbench Steps",
            steps=steps,
            recipe_name="EctoWorkbench",
            anchor=True,
        )
        _run_bot = ModularBot("EctoWorkbenchRunner", [phase], loop=False, template="preserve")
        _run_bot.start()
        _run_active = True
        _run_status = f"running {len(steps)} step(s)..."
    except Exception as exc:
        _run_active = False
        _run_status = f"run failed: {exc}"


def _stop_run() -> None:
    global _run_active, _run_status
    if _run_bot is not None:
        _run_bot.stop(reason="workbench stop")
    _run_active = False
    _run_status = "stopped"


def _tick_run() -> None:
    global _run_active, _run_status, _run_bot
    if _run_bot is None:
        return
    try:
        _run_bot.update()
        if _run_active and not _run_bot.is_running():
            _run_active = False
            _run_status = "finished"
    except Exception as exc:
        _run_active = False
        _run_status = f"run error: {exc}"
        _run_bot = None


def _render_workbench() -> None:
    steps = _recorded_steps()
    if not PyImGui.begin("Ecto Step Workbench"):
        PyImGui.end()
        return
    # try/finally guarantees end() pairs with begin() even if the body raises,
    # so a render error can't leave ImGui's stack unbalanced (a second crash).
    try:
        PyImGui.text(f"Recorded steps: {len(steps)}")
        if PyImGui.button("Run All##wb"):
            _start_run(list(steps))
        PyImGui.same_line(0, 6)
        if PyImGui.button("Stop##wb"):
            _stop_run()
        if _run_status:
            PyImGui.same_line(0, 12)
            PyImGui.text(_run_status)
        PyImGui.separator()

        # Load an existing block's steps into the list (then Run / >> per step).
        PyImGui.text("Load block:")
        PyImGui.same_line(0, 6)
        if PyImGui.button("Jokanur##wb_load_jk"):
            _load_block_into_workbench("missions/nightfall/jokanur_diggings.json")
        PyImGui.same_line(0, 4)
        if PyImGui.button("Jokanur TEST##wb_load_jkt"):
            _load_block_into_workbench("missions/nightfall/jokanur_diggings_test.json")
        PyImGui.separator()

        # Insert control steps (appended to the end; reorder into place with ^).
        PyImGui.text("Insert:")
        if PyImGui.button("HeroAI On##wb_ins"):
            _append_step(make_auto_toggle_step("combat", True))
        PyImGui.same_line(0, 4)
        if PyImGui.button("HeroAI Off##wb_ins"):
            _append_step(make_auto_toggle_step("combat", False))
        PyImGui.same_line(0, 12)
        if PyImGui.button("Loot On##wb_ins"):
            _append_step(make_auto_toggle_step("looting", True))
        PyImGui.same_line(0, 4)
        if PyImGui.button("Loot Off##wb_ins"):
            _append_step(make_auto_toggle_step("looting", False))
        PyImGui.same_line(0, 12)
        if PyImGui.button("Engine: HeroAI##wb_ins"):
            _append_step(make_set_combat_engine_step("hero_ai"))
        PyImGui.separator()

        # Collect at most one mutation/run per frame, apply after iterating.
        move_request = None      # (index, delta)
        delete_index = None
        run_step_ref = None      # the step dict to run (just this one)
        run_from_index = None    # run this step through the end of the list

        # No ImGui table here on purpose: begin_table + table_next_row +
        # table_next_column caused a NATIVE crash (ImGui assertion the Python
        # guard can't catch). Rows use only button + same_line + text.
        for i, step in enumerate(steps):
            if PyImGui.button(f"Run##wb_run_{i}"):
                run_step_ref = step
            PyImGui.same_line(0, 4)
            if PyImGui.button(f">>##wb_from_{i}"):
                run_from_index = i
            PyImGui.same_line(0, 4)
            if PyImGui.button(f"^##wb_up_{i}"):
                move_request = (i, -1)
            PyImGui.same_line(0, 4)
            if PyImGui.button(f"v##wb_dn_{i}"):
                move_request = (i, 1)
            PyImGui.same_line(0, 4)
            if PyImGui.button(f"X##wb_del_{i}"):
                delete_index = i
            PyImGui.same_line(0, 8)
            PyImGui.text(f"{i + 1}. {summarize_step(step)}")

        if run_step_ref is not None:
            _start_run([run_step_ref])
        elif run_from_index is not None:
            _start_run(list(steps[run_from_index:]))
        if move_request is not None:
            move_step(steps, move_request[0], move_request[1])
        if delete_index is not None:
            delete_step(steps, delete_index)
    finally:
        PyImGui.end()


def _run() -> None:
    global _frame
    _frame += 1
    # Each stage is guarded independently and logged to errors.log, so one
    # failing piece can't take down the others and the offline side sees the
    # traceback (the in-game console is invisible to it).
    for label, fn in (
        ("script_helper.main", script_helper.main),
        ("render_workbench", _render_workbench),
        ("mirror_to_disk", _mirror_to_disk),
    ):
        try:
            fn()
        except Exception as exc:
            _errlog.record(exc, context=label)
    _tick_run()
    if _frame % 240 == 1:  # lightweight heartbeat (~every few seconds)
        try:
            diag.write_artifact(
                _DIAG_DIR,
                "widget_status.txt",
                f"[{time.strftime('%H:%M:%S')}] alive frame={_frame} run_status={_run_status!r}\n",
            )
        except Exception:
            pass


def main() -> None:
    guarded_widget_main(MODULE_NAME, _run)


if __name__ == "__main__":
    main()
