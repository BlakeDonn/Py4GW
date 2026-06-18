"""Modular Nightfall — launcher for the prebuilt Nightfall BT campaign.

The modular BehaviorTree rewrite removed the old `Nightfall_campaign.py` campaign
widget; the campaign itself still lives in
`Sources/modular_data/prebuilt/modular_nightfall.py` as a `BTRecipeRunner`
factory (`create_nightfall_campaign_bot`). This widget restores the launcher with
the old region/quest/mission tree:

  * Pre-start: collapsible region headers (remaining/total), a "Start here" per
    region, and every mission/quest listed — click any to set the start phase
    (skipped phases gray, start yellow, upcoming white). Loop toggle + Start.
  * Running: live phase + step progress, Stop / Pause-Resume.

Heroes auto-load from your hero-priority config, and the party stays together on
travel (multibox keep-party guard in json_bt_compiler). Settings persist to
Widgets/Config/NightfallCampaign.ini.
"""
from __future__ import annotations

import os

import Py4GW
import PyImGui

from Py4GWCoreLib import Console, ConsoleLog, IniHandler, Party
from Py4GWCoreLib.modular.widget_runtime import guarded_widget_main, start_widget_bot

MODULE_NAME = "Modular Nightfall"
MODULE_ICON = "Textures/Module_Icons/Dialogs - Nightfall.png"
MODULE_TAGS = ["Automation", "modular_bot"]
BOT_NAME = "NightfallCampaign"

# --- Load the prebuilt campaign (namespace-package import, as the old widget did). ---
try:
    from Sources.modular_data.prebuilt.modular_nightfall import (
        NIGHTFALL_PHASE_SPECS,
        NIGHTFALL_REGION_SPANS,
        NightfallCampaignOptions,
        create_nightfall_campaign_bot,
    )
    _IMPORT_ERROR = ""
except Exception as exc:  # surfaced in the UI rather than crashing the widget host
    NIGHTFALL_PHASE_SPECS = []
    NIGHTFALL_REGION_SPANS = []
    NightfallCampaignOptions = None
    create_nightfall_campaign_bot = None
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

_KIND_IDX = 1
_TITLE_IDX = 3
_PHASE_COUNT = len(NIGHTFALL_PHASE_SPECS)

# --- Persisted settings ---
_INI_PATH = os.path.join(Py4GW.Console.get_projects_path(), "Widgets", "Config", "NightfallCampaign.ini")
_ini = IniHandler(_INI_PATH)

_runner = None
_status = "Idle."
_start_phase_index = max(0, int(_ini.read_int(BOT_NAME, "start_phase_index", 0) or 0))
if _PHASE_COUNT:
    _start_phase_index = min(_start_phase_index, _PHASE_COUNT - 1)
_loop = bool(_ini.read_bool(BOT_NAME, "loop", False))
_open_region_name: str | None = None
_regions_initialized = False


def _save_settings() -> None:
    _ini.write_key(BOT_NAME, "start_phase_index", str(int(_start_phase_index)))
    _ini.write_key(BOT_NAME, "loop", str(bool(_loop)))


def _running() -> bool:
    return _runner is not None and bool(_runner.is_running())


def _paused() -> bool:
    return _runner is not None and bool(_runner.is_paused())


def _phase_label(index: int) -> str:
    spec = NIGHTFALL_PHASE_SPECS[index]
    return f"{index + 1:02d}. {str(spec[_KIND_IDX]).title()}: {spec[_TITLE_IDX]}"


def _set_start_phase_index(index: int) -> None:
    global _start_phase_index
    if _PHASE_COUNT <= 0:
        return
    new_idx = max(0, min(int(index), _PHASE_COUNT - 1))
    if new_idx != _start_phase_index:
        _start_phase_index = new_idx
        _save_settings()


def _should_show_widget() -> bool:
    # On a multibox follower (non-leader in a loaded 2+ party) hide the launcher;
    # the campaign runs on the leader only. Always show otherwise.
    try:
        if _runner is not None:
            return True
        if not Party.IsPartyLoaded():
            return True
        if Party.GetPlayerCount() <= 1:
            return True
        return bool(Party.IsPartyLeader())
    except Exception:
        return True


def _build_bot():
    opts = NightfallCampaignOptions(start_phase_index=int(_start_phase_index), loop=bool(_loop))
    return create_nightfall_campaign_bot(options=opts, name=MODULE_NAME)


def _start() -> None:
    global _runner, _status
    if create_nightfall_campaign_bot is None or NightfallCampaignOptions is None:
        _status = f"Cannot start — campaign import failed: {_IMPORT_ERROR}"
        return
    started = start_widget_bot(BOT_NAME, _build_bot)
    if started is None:
        _status = "Start failed (see console)."
        return
    _runner = started
    _status = f"Started at phase {int(_start_phase_index) + 1}/{_PHASE_COUNT}."


def _stop() -> None:
    global _runner, _status
    if _runner is not None:
        try:
            _runner.stop()
        except Exception as exc:
            ConsoleLog(MODULE_NAME, f"Stop failed: {exc}", Console.MessageType.Error)
    _runner = None
    _status = "Stopped."


def _toggle_pause() -> None:
    global _status
    if _runner is None:
        return
    if _runner.is_paused():
        _runner.resume()
        _status = "Resumed."
    else:
        _runner.pause()
        _status = "Paused."


# --------------------------------------------------------------------------- #
# Pre-start: region / quest / mission tree
# --------------------------------------------------------------------------- #
def _draw_prestart() -> None:
    global _open_region_name, _regions_initialized, _loop

    PyImGui.set_next_window_size((640, 820), PyImGui.ImGuiCond.FirstUseEver)
    if not PyImGui.begin(MODULE_NAME):
        PyImGui.end()
        return

    if _IMPORT_ERROR:
        PyImGui.text_colored("Campaign failed to load:", (1.0, 0.4, 0.4, 1.0))
        PyImGui.text_wrapped(_IMPORT_ERROR)
        PyImGui.end()
        return

    remaining = max(0, _PHASE_COUNT - int(_start_phase_index))
    skipped_pct = 0.0 if _PHASE_COUNT == 0 else (int(_start_phase_index) / _PHASE_COUNT) * 100.0
    PyImGui.text("Modular Nightfall")
    PyImGui.text(f"Phases: {_PHASE_COUNT} | Remaining from start: {remaining}")
    PyImGui.text(f"Skipped: {int(_start_phase_index)} ({skipped_pct:.1f}%)")
    PyImGui.separator()

    new_loop = PyImGui.checkbox("Loop Campaign", bool(_loop))
    if new_loop != _loop:
        _loop = new_loop
        _save_settings()
    PyImGui.text_colored("Heroes auto-load from your hero-priority config.", (0.7, 0.8, 0.9, 1.0))
    PyImGui.separator()

    # Auto-open the region containing the current start phase on first draw.
    if (not _regions_initialized) and _open_region_name is None:
        for span_name, span_start, span_end in NIGHTFALL_REGION_SPANS:
            if span_start <= int(_start_phase_index) <= span_end:
                _open_region_name = span_name
                break
        if _open_region_name is None and NIGHTFALL_REGION_SPANS:
            _open_region_name = NIGHTFALL_REGION_SPANS[0][0]
        _regions_initialized = True

    for span_name, span_start, span_end in NIGHTFALL_REGION_SPANS:
        region_total = span_end - span_start + 1
        region_remaining = (
            max(0, span_end - int(_start_phase_index) + 1) if int(_start_phase_index) <= span_end else 0
        )
        is_open = str(_open_region_name or "") == str(span_name)
        header_label = f"{'[-]' if is_open else '[+]'} {span_name} ({region_remaining}/{region_total})###{span_name}"
        if PyImGui.button(header_label):
            _open_region_name = None if is_open else str(span_name)
            is_open = str(_open_region_name or "") == str(span_name)
        if not is_open:
            continue

        if PyImGui.button(f"Start here##{span_name}"):
            _set_start_phase_index(span_start)
        PyImGui.same_line(0, 8)
        PyImGui.text(f"Range: {span_start + 1:02d}-{span_end + 1:02d}")

        for idx in range(span_start, span_end + 1):
            selected = idx == int(_start_phase_index)
            enabled = idx >= int(_start_phase_index)
            changed = PyImGui.checkbox(f"##phase_start_{idx}", enabled)
            PyImGui.same_line(0, 8)
            label = _phase_label(idx)
            if selected:
                PyImGui.text_colored(label, (0.95, 0.85, 0.35, 1.0))
            elif enabled:
                PyImGui.text(label)
            else:
                PyImGui.text_colored(label, (0.55, 0.55, 0.55, 1.0))
            if changed != enabled:
                _set_start_phase_index(idx)

    PyImGui.separator()
    if _PHASE_COUNT:
        PyImGui.text(f"Start from: {_phase_label(int(_start_phase_index))}")
    if PyImGui.button("CLICK TO START THE BOT"):
        _start()
    PyImGui.text_wrapped(_status)
    PyImGui.end()


# --------------------------------------------------------------------------- #
# Running view
# --------------------------------------------------------------------------- #
def _draw_running() -> None:
    PyImGui.set_next_window_size((640, 320), PyImGui.ImGuiCond.FirstUseEver)
    if not PyImGui.begin(MODULE_NAME):
        PyImGui.end()
        return

    PyImGui.text("Modular Nightfall")
    PyImGui.separator()
    PyImGui.text(f"Status: {'Paused' if _paused() else 'Running'}")

    try:
        phase_current, phase_total, phase_title = _runner.get_phase_progress()
        step_current, step_total, _recipe, step_title = _runner.get_step_progress()
        PyImGui.text_colored(f"Phase {phase_current}/{phase_total}: {phase_title}", (0.95, 0.85, 0.35, 1.0))
        PyImGui.text_wrapped(f"Step {step_current}/{step_total}: {step_title}")
    except Exception:
        pass

    PyImGui.separator()
    if PyImGui.button("Stop"):
        _stop()
    PyImGui.same_line(0, 8)
    if PyImGui.button("Resume" if _paused() else "Pause"):
        _toggle_pause()
    PyImGui.text_wrapped(_status)
    PyImGui.end()


def _main_impl() -> None:
    # Drive the campaign every frame while running (BottingTree does not self-tick).
    if _running():
        _runner.update()

    if _runner is not None and (_running() or _paused()):
        _draw_running()
        return

    if not _should_show_widget():
        return
    _draw_prestart()


def main() -> None:
    guarded_widget_main(BOT_NAME, _main_impl, get_bot=lambda: _runner)


def tooltip() -> None:
    PyImGui.set_next_window_size((420, 0))
    PyImGui.begin_tooltip()
    PyImGui.text(MODULE_NAME)
    PyImGui.separator()
    PyImGui.text_wrapped("Runs the prebuilt Nightfall mission + primary-quest sequence with region-based start selection.")
    PyImGui.text_wrapped("Keeps the party together on travel (multibox guard) and auto-loads heroes from your priority config.")
    PyImGui.end_tooltip()


if __name__ == "__main__":
    main()
