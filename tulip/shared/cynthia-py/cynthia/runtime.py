# cynthia/runtime.py
# The CYNTHIA PLAY-mode manager (§7, §17).
#
# Instruments are amyworld sketch FOLDERS loaded from /user/instruments/
# (§17): selecting one copies its sketch.py into /user/current/ and runs it
# through amyboard.run_sketch() — the exact loader the web editor and AMYboard
# boot use. A CYNTHIA-aware sketch additionally exposes a cynthia_instrument()
# hook returning an engine object (see cynthia/instruments/), and this module
# drives that engine exactly like the original Arduino firmware drove
# InstrumentJuno / InstrumentDX7:
#
#   - pots        -> engine.update_pot(channel, value)
#   - patch btns  -> engine.set_patch() / patch provider (§12)
#   - octave btns -> cynthia.midi.octave_shift()
#   - display     -> engine.draw_ui(disp, y_offset)
#
# Keyboard and joystick-in-play are NOT handled here: they feed AMY as MIDI
# sources (cynthia.midi / spark_main), so the loaded sketch plays them with no
# instrument-specific code (§6).
#
# Usage from REPL:
#   import cynthia.runtime as rt
#   rt.play("juno")      # load + run /user/instruments/juno
#   rt.next_patch(); rt.prev_patch()
#   rt.stop()

import sys
import time
import tulip

from . import surface, midi, display, i18n, gestures, ble_midi as _ble_mod, stepseq, panels
from .i18n import t
from .looper import Looper

# Button indices within spark_main's control-button events (§10.1).
BTN_OCTAVE_DOWN = 0
BTN_OCTAVE_UP = 1
BTN_PATCH_PREV = 2
BTN_PATCH_NEXT = 3

# Standard knob names (Instrument.h §standard pot mapping)
# 0-3: Custom (instrument-specific)
# 4: LFO Rate
# 5: LFO Depth
# 6: LFO Target
# 7: Cutoff
# 8: Resonance
# 9: Attack
# 10: Decay
# 11: Sustain
# 12: Release
# 13: Delay Level
# 14: Delay Time
# 15: Glide
# i18n KEYS, not literals: the overlay looks them up with t() every paint, so
# switching language takes effect immediately without rebuilding the table.
_POT_NAME_KEYS = [
    "custom1", "custom2", "custom3", "custom4",
    "rate", "depth", "target", "cutoff",
    "resonance", "attack", "decay", "sustain",
    "release", "delay", "delay_t", "glide",
]


# --- Pot pickup ------------------------------------------------------------
# A pot is "armed" once it has physically moved away from where it sat when the
# current patch/instrument was loaded. Until then its position is IGNORED.
#
# Without this, every patch load was silently corrupted: the patch's parameters
# were applied, and then the next poll fed the physical pot positions through
# update_pot(), overwriting them. The visible symptom was "the settings change
# on startup" — a pot sitting anywhere but the patch's own value clamped the
# sound back to the knob position within a few polls. (The C side prescans pots
# at init to avoid a 0.5→real ramp, but EMA settling still produced "changes"
# right after boot.)
#
# This is the standard synth answer: ignore absolute positions until the player
# turns the control, then let it take over.
# Relative ("endless") pots: the new board reports rotation, so a parameter
# only moves by the amount the knob turns and never snaps to the knob's
# physical angle when a patch loads. Positions are seeded from the engine's own
# value for that parameter at every patch/instrument change.
_rel_pots = False
_pot_pos = [0.5] * 16
# Bitmask of physical pots currently bound directly in C (Core-0 pot scan ->
# 172 Hz audio-block smoother -> AMY voices). Python still mirrors state for
# UI/LEDs/save, but skips redundant wire-string amy.send() on those channels.
_c_bound_pots = 0
# Diagnostic: only these physical pots are applied (None = all). Lets you
# isolate one pot without touching the knob map, e.g. set_solo_pots([0]).
_active_pots = None

PICKUP_EPS = 0.03
_pot_armed = [True] * 16
_pot_base = [0.0] * 16
_pot_count = 16


def set_solo_pots(pots):
    """Only apply these physical pot indices (None/[] = all).

    Diagnostic switch for chasing noise or a bad mux channel: with one pot
    active, a jump can only come from that pot's own two wipers.
    """
    global _active_pots
    if not pots:
        _active_pots = None
    else:
        _active_pots = set(int(p) for p in pots)
    if _rel_pots:
        _seed_pot_positions()
    print("cynthia: active pots =", "all" if _active_pots is None else sorted(_active_pots))
    return _active_pots

def active_pots():
    return _active_pots


def pots_report():
    """Print raw wiper counts and the reconciled angle for every pot.

    Raw values stable + angle jumping  -> software (reconciler/threshold).
    Raw values themselves jumping      -> hardware (sensor, mux, wiring, noise).
    """
    from . import registry
    drv = None
    for d in registry.drivers().values():
        if hasattr(d, "debug"):
            drv = d
            break
    if drv is None:
        print("cynthia: no pot board driver with debug()")
        return
    print("pot   raw0 raw1   used0 used1   angle  rejected  applied")
    act = _active_pots
    for row in drv.debug():
        i, r0, r1, f0, f1, ang, perr = row
        on = "yes" if (act is None or i in act) else "no"
        print("P%02d  %4d %4d   %4d %4d  %6.1f  %8d   %s"
              % (i + 1, r0, r1, f0, f1, ang, perr, on))
    if hasattr(drv, "delta_deadband"):
        print("deadband: %.1f deg (moving %.1f)"
              % (drv.delta_deadband(),
                 drv.deadband_moving() if hasattr(drv, "deadband_moving") else 0.0))
    if hasattr(drv, "sweep_ms"):
        period = (drv.effective_period_ms() if hasattr(drv, "effective_period_ms")
                  else drv.scan_period())
        mode = drv.sweep_mode() if hasattr(drv, "sweep_mode") else "?"
        mode_lbl = ("C Core0" if mode == "c-bg" else
                    ("C" if mode == "c" else ("Python" if mode == "python" else str(mode))))
        print("scan: %.2f ms measured, period %s, bus %s%s"
              % (drv.sweep_ms(),
                 "stopped" if period is None else "%d ms" % period,
                 mode_lbl,
                 "" if mode == "c-bg" else
                 (" (auto 2x)" if getattr(drv, "auto_pace", lambda: False)() else "")))
        if hasattr(drv, "sweep_breakdown"):
            r, u, l = drv.sweep_breakdown()
            print("      bus %.2f ms + maths %.2f ms + leds %.2f ms" % (r, u, l))
        if hasattr(drv, "travel_report"):
            for line in drv.travel_report():
                print("      " + line)
        if mode != "c-bg" and hasattr(drv, "hot_pots"):
            hot = drv.hot_pots()
            print("      hot: %s" % (", ".join("P%02d" % (i + 1) for i in hot)
                                     if hot else "none (idle sweep)"))
    if hasattr(drv, "timing"):
        baud, settle = drv.timing()
        print("spi: %d Hz   mux settle: %d us" % (baud, settle))
    if hasattr(drv, "spi_baud"):
        print("spi baud: %d Hz (sample window %.2f us)"
              % (drv.spi_baud(), 1500000.0 / drv.spi_baud()))
    if hasattr(drv, "single_pot"):
        sp = drv.single_pot()
        print("mode: %s" % ("single pot P%02d" % (sp + 1) if sp is not None else "all addresses"))
    if hasattr(drv, "glitch_count"):
        print("glitches: %d" % drv.glitch_count())


def reset_pot_travel():
    """Zero the per-pot travel/emitted counters, then turn the knob and read
    pots_report(): that compares slow vs fast turns on equal footing."""
    from . import registry
    for d in registry.drivers().values():
        if hasattr(d, "reset_travel"):
            d.reset_travel()
            print("cynthia: pot travel counters cleared")
            return
    print("cynthia: no pot board with travel counters")


def set_pot_deadband(deg):
    """Tune rotation hysteresis at runtime (higher = more noise immunity)."""
    from . import registry
    for d in registry.drivers().values():
        if hasattr(d, "set_delta_deadband"):
            print("cynthia: pot deadband now %.1f deg" % d.set_delta_deadband(deg))
            return
    print("cynthia: no pot board with a deadband")


def set_pot_deadband_moving(deg):
    """Tune the while-turning hysteresis (lower = follows the hand closer)."""
    from . import registry
    for d in registry.drivers().values():
        if hasattr(d, "set_deadband_moving"):
            print("cynthia: pot moving deadband now %.1f deg"
                  % d.set_deadband_moving(deg))
            return
    print("cynthia: no pot board with a moving deadband")


def pot_glitches():
    """Count of samples rejected as impossible rotation (see GLITCH_DEG).

    Climbing quickly while the knobs are untouched means the angle is flipping,
    which is a sensing/mapping problem rather than noise.
    """
    from . import registry
    for d in registry.drivers().values():
        if hasattr(d, "glitch_count"):
            n = d.glitch_count()
            print("cynthia: pot glitches =", n)
            return n
    print("cynthia: no pot board with glitch counting")
    return 0


def trace_pot(ch, n=40, delay_ms=50):
    """Sample one physical pot and print its two raw wipers + angle.

    Scans directly (the UI poll is blocked while this runs), so you can turn
    the pot by hand and watch both wipers ramp. At rest the raw columns should
    be steady; if they wander by tens of counts, the sensing is noisy. If the
    raws ramp smoothly but the angle leaps, the reconciler is at fault.
    """
    from . import registry
    drv = None
    for d in registry.drivers().values():
        if hasattr(d, "debug"):
            drv = d
            break
    if drv is None:
        print("cynthia: no pot board driver")
        return
    print("tracing pot P%02d (%d samples, %dms) — turn it slowly, then leave it still"
          % (ch + 1, n, delay_ms))
    print("  #   raw0 raw1   used0 used1   angle  rej")
    for k in range(n):
        drv.scan()
        _i, r0, r1, f0, f1, ang, perr = drv.debug()[ch]
        print("%3d  %4d %4d   %4d %4d  %6.1f  %3d"
              % (k, r0, r1, f0, f1, ang, perr))
        time.sleep_ms(delay_ms)


def _clamp01(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.5
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _seed_pot_positions():
    """Seed the virtual knob positions from the loaded patch.

    Called wherever the engine's parameters change underneath us (instrument
    load, patch select). This is what removes the snap: the next turn starts
    from the patch's value, not from the knob's physical angle. Parameters the
    engine cannot report fall back to the knob's absolute position (the old
    behaviour) so a driver without a getter still works.
    """
    global _rel_pots, _pot_pos
    try:
        _rel_pots = surface.has_relative_knobs()
    except Exception:
        _rel_pots = False
    if not _rel_pots:
        return
    # Discard rotation accumulated before this point (e.g. while no instrument
    # was loaded, so nothing consumed it). Without this the first turn after
    # loading would apply the whole backlog as one jump.
    try:
        surface.knob_deltas()
    except Exception:
        pass
    try:
        kn = surface.knobs()
    except Exception:
        kn = []
    global _c_bound_pots
    _c_bound_pots = 0
    has_bind = hasattr(tulip, "cynthia_pots_bind") and hasattr(tulip, "cynthia_pots_clear_binds")
    if has_bind:
        try:
            tulip.cynthia_pots_clear_binds()
        except Exception:
            has_bind = False
    drv = _pot_driver() if has_bind else None
    c_bg = bool(getattr(drv, "_c_bg", False)) if drv is not None else False
    rev_parity = getattr(drv, "_reverse_parity", None) if drv is not None else None
    bind_fn = getattr(_engine, "pot_c_binding", None) if _engine is not None else None
    for ch in range(16):
        target = _knob_map[ch] if ch < len(_knob_map) else ch
        v = None
        if _engine is not None and hasattr(_engine, "get_pot"):
            try:
                v = _engine.get_pot(target)
            except Exception:
                v = None
        if v is None:
            v = kn[ch] if ch < len(kn) else 0.5
        p0 = _clamp01(v)
        _pot_pos[ch] = p0
        if has_bind and c_bg and bind_fn is not None:
            if _active_pots is not None and ch not in _active_pots:
                continue
            try:
                spec = bind_fn(target)
            except Exception:
                spec = None
            if spec is not None:
                kind, synth_id, osc_off, aux, alpha = spec
                sign = -1 if (rev_parity is not None and (ch & 1) == rev_parity) else 1
                try:
                    tulip.cynthia_pots_bind(ch, kind, synth_id, osc_off, sign, p0, aux, alpha)
                    _c_bound_pots |= (1 << ch)
                except Exception:
                    pass

# Scratch for the LED levels, so pushing them every poll allocates nothing.
_LED_SCRATCH = [0.0] * 16
# 16-step polyphonic sequencer (shares the 16 pot LEDs + active MIDI channel).
_stepseq = stepseq.StepSequencer()
_seq_active = False
_looper = Looper()

# --- Menu-diving direct knob control & LED indicators -----------------------
# Whenever a menu screen is open, specific endless knobs act directly on that
# menu's parameters/navigation instead of tweaking synth parameters underneath,
# and their LEDs light in yellow/amber so you can tell at a glance
# which knobs are controlling the menu (yellow/amber) vs. live synth (white).
_MENU_LED_PARAM = (255, 220, 0)    # bright yellow: edits visible menu param row
_MENU_LED_NAV   = (255, 130, 0)    # warm amber   : scrolls list / switches tab
_MENU_LED_ACT   = (255, 255, 90)   # vivid lemon-yellow flash while turning
_MENU_LED_BUF   = [None] * 16
_menu_knob_acc  = [0.0] * 16
_menu_knob_last = -1
_menu_knob_until = 0
_last_bind_suppress = 0


def _menu_knob_reset():
    """Zero menu-knob accumulators when entering/leaving a menu screen."""
    global _menu_knob_last, _menu_knob_until
    for i in range(16):
        _menu_knob_acc[i] = 0.0
    _menu_knob_last = -1
    _menu_knob_until = 0


def _menu_knob_mask():
    """Bitmask of physical knobs (0..15) currently claimed by the open menu."""
    if _seq_active:
        return 0x003F  # K1..K6: BPM, Len, Div, Gate, Cursor, Velocity
    if _looper.active:
        return 0x007F  # K1..4 faders, K5 speed, K6 transpose, K7 live patch
    if _quick_active:
        return 1
    if _local_active:
        n = min(panels.ROWS, _local_count - _page_top(_local_row))
        return 0x8000 | ((1 << n) - 1) | (0x4000 if _operator_row >= 0 else 0)
    if _settings_active:
        top = _page_top(_settings_row)
        mask = 0x8000
        for i in range(min(panels.ROWS, len(_SETTINGS_ROWS) - top)):
            if _SETTINGS_ROWS[top + i][1] in ("int", "choice", "toggle"):
                mask |= 1 << i
        return mask
    if _patch_list_active:
        return 0x0003  # K1: scroll list, K2: Factory/User tab
    if _menu_active:
        return 0x0001  # K1: scroll instrument grid/list
    if _pots_active and _pots_edit:
        return 0x0003  # K1: select pot, K2: select target param
    if _pots_debug:
        return 0x0003  # K1: select pot, K2: scan rate
    return 0


def _sync_bind_suppress():
    """Suppress C direct audio-block pot binds for any knobs owned by a menu."""
    global _last_bind_suppress
    mask = _menu_knob_mask()
    if mask != _last_bind_suppress:
        _last_bind_suppress = mask
        if hasattr(tulip, "cynthia_pots_set_bind_suppress"):
            try:
                tulip.cynthia_pots_set_bind_suppress(mask)
            except Exception:
                pass


def _menu_led_overlay(now):
    """Compute 16-entry RGB LED overlay for the active screen (or None)."""
    if _seq_active:
        return _stepseq.led_overlay(True, now)
    mask = _menu_knob_mask()
    seq_bg = _stepseq.led_overlay(False, now)
    if not mask:
        return seq_bg
    act_k = _menu_knob_last if (_menu_knob_last >= 0
        and time.ticks_diff(_menu_knob_until, now) > 0) else -1
    nav_mask = 0
    if _looper.active:
        nav_mask = 1 << 6
    elif _local_active or _settings_active:
        nav_mask = 0x8000
    elif _quick_active or _patch_list_active or _menu_active:
        nav_mask = 0x0003
    elif (_pots_active and _pots_edit) or _pots_debug:
        nav_mask = 0x0001
    buf = _MENU_LED_BUF
    for i in range(16):
        if _looper.active and i < 4 and i != act_k:
            buf[i] = _looper.led(i)
        elif seq_bg is not None and seq_bg[i] is not None:
            buf[i] = seq_bg[i]
        elif mask & (1 << i):
            if i == act_k:
                buf[i] = _MENU_LED_ACT
            elif nav_mask & (1 << i):
                buf[i] = _MENU_LED_NAV
            else:
                buf[i] = _MENU_LED_PARAM
        else:
            buf[i] = None
    return buf


def _handle_menu_knob(ch, d, now):
    """Route endless-knob delta `d` to the open menu if it owns knob `ch`.

    Returns True if consumed by the menu, False to pass through to the synth.
    """
    global _menu_knob_last, _menu_knob_until
    global _local_row, _settings_row
    global _pot_dbg_sel, _pot_dbg_rate

    if _confirm_clear:
        return bool(_menu_knob_mask() & (1 << ch))
    if _seq_active:
        if _stepseq.handle_knob(ch, d, now):
            mark_dirty()
            return True
        return False

    mask = _menu_knob_mask()
    if not (mask & (1 << ch)):
        return False

    acc = _menu_knob_acc[ch] + d
    consumed = True
    changed = False

    if _quick_active:
        n = int(acc * 16)
        if n:
            acc -= n / 16
            _quick_move(n)
    elif _looper.active:
        scale = (100, 100, 100, 100, 100, 24, 16)[ch]
        n = int(acc * scale)
        if n:
            acc -= n / scale
            if ch == 6:
                if _looper.armed < 0:
                    name = next_patch() if n > 0 else prev_patch()
                    _looper.live = name or _name or "MIDI"
            else:
                _looper.adjust(ch, n)
            changed = True
    elif _local_active:
        if ch == 15:
            n = int(acc * 16)
            if n:
                acc -= n / 16
                _select_editor_row(_local_row + n)
        else:
            n = int(acc * 18)
            if n:
                acc -= n / 18
                ri = _operator_row if ch == 14 else _page_top(_local_row) + ch
                if ch != 14:
                    _local_row = ri
                _local_step_row(ri, n)
    elif _settings_active:
        rows = _SETTINGS_ROWS
        if ch == 15:
            step_sz = 1.0 / 14.0
            n = int(acc / step_sz)
            if n and rows:
                acc -= n * step_sz
                _select_editor_row(_settings_row + n)
        elif 0 <= ch < 5:
            ri = _page_top(_settings_row) + ch
            if ri < len(rows):
                key, kind, _lk = rows[ri]
                step_sz = (1.0 / 40.0) if key == "velocity" else (
                    (1.0 / 16.0) if kind == "int" else (1.0 / 8.0))
                n = int(acc / step_sz)
                if n:
                    acc -= n * step_sz
                    _settings_row = ri
                    if kind == "int":
                        _settings_step(key, kind, n)
                    else:
                        _settings_step(key, kind, 1 if n > 0 else -1)
                    changed = True
    elif _patch_list_active:
        if ch == 0:
            step_sz = 1.0 / 24.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                _patch_move(n)
        elif ch == 1:
            step_sz = 1.0 / 6.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                _switch_bank(n > 0)
    elif _menu_active:
        if ch == 0:
            step_sz = 1.0 / 12.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                if _menu_move(n):
                    changed = True
    elif _pots_active and _pots_edit:
        if ch == 0:
            step_sz = 1.0 / 16.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                _move_pot(n)
        elif ch == 1:
            step_sz = 1.0 / 16.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                _assign_pot(n)
    elif _pots_debug:
        if ch == 0:
            step_sz = 1.0 / 16.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                ns = max(0, min(15, _pot_dbg_sel + n))
                if ns != _pot_dbg_sel:
                    _pot_dbg_sel = ns
                    _sync_pot_dbg_rate()
                    changed = True
        elif ch == 1:
            step_sz = 1.0 / 10.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                _pot_dbg_rate = (_pot_dbg_rate + (1 if n > 0 else -1)) % len(_POT_DBG_RATES)
                _sync_pot_dbg_rate()
                changed = True
    else:
        consumed = False

    if consumed:
        _menu_knob_acc[ch] = acc
        _menu_knob_last = ch
        _menu_knob_until = time.ticks_add(now, 500)
        if changed:
            mark_dirty()
    return consumed


def _push_led_levels():
    """Tell the pot board's LEDs what each parameter is worth now.

    The LEDs show the PARAMETER value, not the knob's physical angle: with
    endless knobs the angle means nothing (it wraps at 360), so driving the strip
    from it made brightness jump to 0 mid-turn and disagree with the instrument
    screen - the same trap as the header readout.

    Called every poll, and it adds the rotation still sitting inside the knob's
    deadband. The parameter keeps its hysteresis (that is what stops noise
    accumulating into drift), but the strip does not have to: showing the
    sub-deadband rotation lets it follow the hand smoothly, at the poll rate,
    between the steps the parameter actually takes.
    """
    _sync_bind_suppress()
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_led_levels"):
        return
    resid = getattr(drv, "led_residual", None)
    n = len(_pot_pos)
    if n > len(_LED_SCRATCH):
        n = len(_LED_SCRATCH)
    try:
        for i in range(n):
            v = _pot_pos[i]
            if resid is not None:
                v += resid(i)
            _LED_SCRATCH[i] = v
        for i in range(n, len(_LED_SCRATCH)):
            _LED_SCRATCH[i] = 0.0
        if hasattr(drv, "set_led_overlay"):
            # flush=False coalesces overlay + levels into ONE NeoPixel RMT write
            # per poll (cutting RMT traffic in half during param sweeps).
            drv.set_led_overlay(_menu_led_overlay(time.ticks_ms()), flush=False)
        drv.set_led_levels(_LED_SCRATCH)
    except Exception:
        pass

def _apply_knob_deltas(now):
    """Relative mode: route menu-owned knobs to active menu, rest to engine."""
    global _last_knob_ch, _last_knob_time, _last_knob_src
    drv = None
    for ch, d in surface.knob_deltas():
        if ch < 0 or ch >= 16:
            continue
        if _handle_menu_knob(ch, d, now):
            continue
        live = (_engine is not None and hasattr(_engine, "update_pot")
                and (_active_pots is None or ch in _active_pots))
        if not live and not midi.knob_cc:
            continue
        target = _knob_map[ch] if ch < len(_knob_map) else ch
        raw_p = _pot_pos[ch] + d
        hit_limit = (raw_p < 0.0) or (raw_p > 1.0)
        p = raw_p
        if p < 0.0:
            p = 0.0
        elif p > 1.0:
            p = 1.0
        if hit_limit:
            if drv is None:
                drv = _pot_driver()
            if drv is not None and hasattr(drv, "flash_led_limit"):
                drv.flash_led_limit(ch, raw_p > 1.0)
        if p == _pot_pos[ch]:
            # At an end stop: swallow rotation into it, keep the parameter
            # overlay visible, and glow the pot LED (red >100%, blue <0%).
            _last_knob_src = ch
            _last_knob_time = now
            mark_dirty()
            continue
        _pot_pos[ch] = p
        if midi.knob_cc:
            midi.knob(ch, p)
        if not live:
            continue
        if (_c_bound_pots & (1 << ch)) and hasattr(_engine, "sync_pot_local") \
                and _engine.sync_pot_local(target, p):
            pass
        else:
            _engine.update_pot(target, p)
        _last_knob_ch = target
        _last_knob_src = ch
        _last_knob_time = now
        mark_dirty()
def _arm_pot_pickup():
    """Re-arm pickup: current pot positions become the do-not-touch baseline."""
    global _pot_armed, _pot_base, _pot_count, _user_slot
    _user_slot = None
    try:
        v = surface.knobs()
        _pot_count = len(v)
        _pot_base = list(v)
        _pot_armed = [False] * _pot_count
    except Exception:
        _pot_count = 0
        _pot_base = []
        _pot_armed = []
    _seed_pot_positions()


def pot_pickup_state():
    """[(armed, position)] — for diagnostics / a pot-map screen."""
    return list(zip(_pot_armed, _pot_base))


# --- User patch system (§12) ---

PATCHES_DIR = "/user/patches"


def _patches_dir(inst_name):
    return PATCHES_DIR + "/" + inst_name


def save_patch(inst_name, idx, name, state_dict):
    """Save a user patch as JSON under /user/patches/<inst_name>/<idx>.json.
    state_dict is whatever the instrument wants to persist.
    Returns True on success."""
    import os, json
    d = _patches_dir(inst_name)
    try:
        os.mkdir(PATCHES_DIR)
    except OSError:
        pass
    try:
        os.mkdir(d)
    except OSError:
        pass
    path = d + "/" + str(idx) + ".json"
    try:
        with open(path, "w") as f:
            json.dump({"name": name, "state": state_dict}, f)
        return True
    except OSError:
        return False


def load_patch(inst_name, idx):
    """Load a user patch dict from JSON, or None."""
    import json
    path = _patches_dir(inst_name) + "/" + str(idx) + ".json"
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def delete_patch(inst_name, idx):
    """Delete a user patch file."""
    import os
    path = _patches_dir(inst_name) + "/" + str(idx) + ".json"
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def list_user_patches(inst_name):
    """Return sorted list of (idx, name) for saved user patches."""
    import os, json
    d = _patches_dir(inst_name)
    try:
        files = os.listdir(d)
    except OSError:
        return []
    result = []
    for fname in files:
        if fname.endswith(".json"):
            try:
                idx = int(fname[:-5])
                with open(d + "/" + fname) as fp:
                    data = json.load(fp)
                result.append((idx, data.get("name", "Patch %d" % idx)))
            except (OSError, ValueError):
                continue
    result.sort()
    return result


def count_user_patches(inst_name):
    return len(list_user_patches(inst_name))
# 48 PPQ / 120 BPM advances 96 ticks/sec, so 1 tick ~= 10ms -> ~100Hz control
# poll.
#
# How many poll exceptions to print in full before going quiet. The poll runs at
# ~30Hz, so an unthrottled traceback would itself starve the REPL.
_MAX_POLL_FAULTS = 3
_poll_faults = 0

# Redraw-on-change. The panel used to repaint unconditionally every 3rd poll
# (~10Hz), re-sending an identical 1024-byte frame over I2C 10x/sec (10KB/s) plus
# a full buffer clear+redraw — wasted bus time, CPU and OLED power during steady
# play. Anything that changes what should be on screen calls mark_dirty(); the
# poll then paints once on the next tick and otherwise does nothing.
_dirty = True
# Even with redraw-on-change, a few things move on their own: the battery
# readout drifts, and it is the only such value in the header. Repaint on a slow
# timer so it stays honest without the old 10Hz churn.
_REFRESH_MS = 2000       # full repaint at least this often (0 disables)
# Minimum gap between repaints. A frame is ~23ms of BLOCKING I2C (1KB to the
# SH1106 at 400kHz), and while a knob is moving the screen is dirty on every
# tick - so painting each time made the display push set the pace for
# everything: parameters, LEDs and the pot scan all ride the same loop, which is
# why all three felt equally laggy. The screen does not need 70Hz; the controls
# do. Dirty state is kept, so the frame is still drawn on the next eligible tick.
_PAINT_MIN_MS = 33
_last_paint_ms = 0

_engine = None          # the loaded instrument engine (cynthia_instrument())
_sketch_mod = None      # the imported sketch module
_seq = None             # TulipSequence driving _poll
_name = None            # instrument folder name
_tick = 0
_running = False
_patch_provider = None  # §12 provider (engine or sketch-supplied)
_quick_active = False
_quick_sel = 0
_quick_enabled = 0
_confirm_clear = False
_menu_active = False
# One source of truth: the selection index. Row/col/page are derived from it
# (_menu_sync_from_sel), which is what lets the grid page past 6 instruments.
_menu_sel = 0             # 0..n-1 instruments, n = Settings bar
_menu_row = 0             # derived
_menu_col = 0             # derived
_menu_page = 0            # derived
_menu_insts = []          # folder slugs (what play() takes)
_menu_labels = []         # friendly names for display (meta.json)
_menu_last_sel = 0
# The menu is 2 rows x 3 cols of instruments, with a full-width Settings bar as
# ROW 2. Settings gets its own row rather than "one more slot": as a slot it
# would only be reachable while the instrument list was short (slot N lands in
# row 2 of the grid, and rows above 1 were not selectable), so a full grid made
# the Settings app unreachable. A dedicated row is reachable at any count.
SETTINGS_SLOT = "settings"
SETTINGS_ROW = 2
_menu_includes_settings = True
_name_label = None   # friendly display name for the header (meta.json)

def _menu_page_count():
    """Pages of 6 instrument cells (the grid is 2x3)."""
    n = len(_menu_insts)
    return (n + 5) // 6 if n else 1


def _menu_sel_count():
    """Total selectable slots: instruments plus the Settings bar."""
    return len(_menu_insts) + (1 if _menu_includes_settings else 0)


def _menu_sync_from_sel():
    """Derive row/col/page from the single selection index."""
    global _menu_row, _menu_col, _menu_page
    n = len(_menu_insts)
    if _menu_includes_settings and _menu_sel >= n:
        _menu_row = SETTINGS_ROW
        _menu_col = 0
        _menu_page = max(0, (n - 1) // 6) if n else 0
    else:
        i = _menu_sel if _menu_sel >= 0 else 0
        _menu_page = i // 6
        local = i % 6
        _menu_row = local // 3
        _menu_col = local % 3


def _menu_set_sel(idx):
    """Select `idx` (instrument index, or len(_menu_insts) = Settings)."""
    global _menu_sel
    n = _menu_sel_count()
    if n <= 0:
        return False
    new = idx
    if new < 0:
        new = 0
    elif new >= n:
        new = n - 1
    if new == _menu_sel:
        return False
    _menu_sel = new
    _menu_sync_from_sel()
    return True


def _menu_move(delta):
    """Move the selection by `delta` slots (1 = right, -1 = left)."""
    return _menu_set_sel(_menu_sel + delta)


def _menu_move_row(delta):
    """Move up/down one grid row (3 slots), skipping rows without instruments.

    Only rows that actually contain an instrument are reachable, plus the
    Settings bar. This is what makes Settings accessible with a single
    instrument: stepping onto an empty row used to clamp the cursor straight
    back, so the bar could never be reached.
    """
    n = len(_menu_insts)
    if _menu_includes_settings and _menu_sel >= n:
        # On Settings: up lands on the last instrument row of this page.
        if not n:
            return False
        base = _menu_page * 6
        return _menu_set_sel(min(n - 1, base + 5))
    target = _menu_sel + 3 * delta
    if delta > 0:
        # Downward: if the target row has no instrument on this page, the only
        # thing below is the Settings bar.
        avail = n - _menu_page * 6
        if target >= n or ((target % 6) // 3 == 1 and (target % 6) >= avail):
            return _menu_set_sel(n) if _menu_includes_settings else False
    elif target < 0:
        return _menu_set_sel(0)
    return _menu_set_sel(target)


def _menu_selected_index():
    """Instrument index under the cursor, SETTINGS_SLOT on the bar, or None."""
    if _menu_includes_settings and _menu_sel >= len(_menu_insts):
        return SETTINGS_SLOT
    return _menu_sel if _menu_sel < len(_menu_insts) else None


def _menu_style():
    """Browser presentation: "grid" (2x3) or "list" (one column)."""
    try:
        from . import settings as _settings
        v = _settings.get("menu_style")
        return v if v in ("grid", "list") else "grid"
    except Exception:
        return "grid"


def _draw_menu_list(disp):
    total = _menu_sel_count()
    top = max(0, min(_menu_sel - 2, total - panels.ROWS))
    panels.title(disp, t("instruments"), "%d/%d" % (_menu_sel + 1, total))
    for i in range(top, min(total, top + panels.ROWS)):
        label, slug = _menu_labels[i] if i < len(_menu_labels) else (t("settings"), None)
        panels.row(disp, i - top, i == _menu_sel, label, "*" if slug and slug == _name else "")
    panels.scroll(disp, top, total)
    panels.hint(disp, t("browser_hint"))


def _menu_page_labels():
    """The (label, slug) pairs visible on the current page."""
    base = _menu_page * 6
    return _menu_labels[base:base + 6]


def _menu_cursor_to_last():
    """Restore the remembered selection (an instrument index or Settings)."""
    global _menu_sel
    n = len(_menu_insts)
    if _menu_last_sel == SETTINGS_SLOT and _menu_includes_settings:
        _menu_sel = n
    elif isinstance(_menu_last_sel, int):
        _menu_sel = min(max(_menu_last_sel, 0), max(0, n - 1))
    else:
        _menu_sel = 0
    _menu_sync_from_sel()

def open_menu():
    global _menu_active, _menu_row, _menu_col, _menu_insts, _menu_labels
    from . import browser
    _menu_insts = browser.list_instruments()
    # The grid draws display names; selection still uses the slug.
    # (friendly, slug) pairs: the grid shows the friendly name and falls back
    # to the slug only if the friendly name cannot fit the cell.
    _menu_labels = [(browser._meta_name(n), n) for n in _menu_insts]
    _menu_active = True
    _joy_reset()
    # Return the cursor to where it was last time, so re-opening the menu after
    # an instrument switch doesn't dump you back at the top-left cell.
    global _menu_last_sel
    if _menu_last_sel in (0, None) and _name and _menu_last_sel != SETTINGS_SLOT:
        try:
            _menu_last_sel = _menu_insts.index(_name)
        except ValueError:
            _menu_last_sel = 0
    _menu_cursor_to_last()
    _draw_ui(force=True)

def close_menu():
    global _menu_active
    _menu_active = False
    _joy_reset()
    _draw_ui(force=True)

def is_menu_active():
    return _menu_active


def _current_sketch():
    """Return the already-imported `sketch` module.

    run_sketch() imports /user/current/sketch.py as module `sketch` and runs
    its top-level code (which creates + starts the instrument engine). We must
    NOT re-import it here — that would re-run the top level and build a second
    engine. Just hand back the loaded module.
    """
    return sys.modules.get("sketch")


def play(name):
    """Load instrument folder `name` from /user/instruments/ and run it.

    This is the BROWSER -> PLAY transition (§17): copy the sketch, run it via
    amyboard.run_sketch(), then attach the engine for surface routing.
    """
    global _engine, _sketch_mod, _name, _name_label, _running, _patch_provider, _tick

    from . import browser
    if name not in browser.list_instruments():
        print("cynthia: no instrument %r. Available:" % name)
        for n in browser.list_instruments():
            print("   ", n)
        return False

    # Show something before the blocking stop/import: otherwise the previous
    # instrument's UI freezes and then snaps, with no sign anything is happening.
    try:
        from . import browser as _br0
        toast("%s %s" % (t("loading"), _br0._meta_name(name)), 1500)
        _draw_ui(force=True)
    except Exception:
        pass

    stop()

    print("cynthia: loading %s..." % name)
    # Copy sketch.py into /user/current/ and remember the selection (§17).
    browser._copy_sketch(name)
    with open(browser.LAST_INSTRUMENT, "w") as f:
        f.write(name)

    # Run the sketch: applies _auto_generated_knobs, imports it, starts loop().
    # All-notes-off first so the previous instrument isn't left droning.
    import amyboard
    import amy
    # stop() already released the keyboard. A global panic would also cut
    # sustained notes on independent looper synths during a patch change.
    if not _looper.playing:
        amy.send(reset=amy.RESET_ALL_NOTES)
    amyboard.run_sketch()

    # Grab the engine + patch provider the sketch exposes (duck-typed hooks).
    _sketch_mod = _current_sketch()
    _engine = None
    _patch_provider = None
    if _sketch_mod is not None:
        if _sketch_mod is not None and hasattr(_sketch_mod, "cynthia_instrument"):
            try:
                _engine = _sketch_mod.cynthia_instrument()
            except Exception as e:
                print("cynthia: cynthia_instrument() failed:", e)
        if _sketch_mod is not None and hasattr(_sketch_mod, "cynthia_patches"):
            try:
                _patch_provider = _sketch_mod.cynthia_patches()
            except Exception:
                pass
    # An engine that implements the PatchProvider protocol is its own provider.
    if _patch_provider is None and _engine is not None and hasattr(_engine, "count"):
        _patch_provider = _engine

    _name = name
    try:
        from . import browser as _br
        _name_label = _br._meta_name(name)
    except Exception:
        _name_label = name
    _running = True
    _tick = 0
    _load_knob_map()
    surface.start()
    # AFTER surface.start(): it resets the cached knob array, so arming before
    # this would snapshot zeros as the baseline and every real position would
    # look like a movement.
    _arm_pot_pickup()
    _push_led_levels()
    _start_poll()
    _schedule_ble_start()
    global _toast_text
    _toast_text = None

    pname = current_patch_name()
    print("cynthia: %s ready%s" % (name, (" — patch: " + pname) if pname else ""))
    _draw_ui(force=True)
    return True


def restore_last():
    """Boot-time restore (§17): run the last-selected instrument if present."""
    from . import browser
    name = browser.last_instrument()
    if name:
        return play(name)
    return False


def attach_current(name):
    """Attach the runtime to the sketch that start_amy() already ran at boot.

    At boot, _boot.py copies the last instrument's sketch.py into /user/current/
    and amyboard.start_amy() -> run_sketch() imports it — which runs the sketch's
    top level, creating and starting its engine. This function does NOT re-run the
    sketch; it just grabs the already-imported engine and starts the surface poll
    loop so pots/buttons/display are routed. Call after registry.start().
    """
    global _engine, _sketch_mod, _name, _name_label, _running, _patch_provider, _tick

    _sketch_mod = _current_sketch()
    # Do NOT bail out when there is no sketch. Returning here left the poll
    # stopped, which means no button scanning, no knob routing, no display
    # refresh and no watchdog feed — the board looked alive (last frame still on
    # screen) but every control was dead. A failed import or safe mode is
    # exactly when the UI must keep running so the user can pick another
    # instrument.
    _engine = None
    _patch_provider = None
    if hasattr(_sketch_mod, "cynthia_instrument"):
        try:
            _engine = _sketch_mod.cynthia_instrument()
        except Exception as e:
            print("cynthia: cynthia_instrument() failed:", e)
    if hasattr(_sketch_mod, "cynthia_patches"):
        try:
            _patch_provider = _sketch_mod.cynthia_patches()
        except Exception:
            pass
    if _patch_provider is None and _engine is not None and hasattr(_engine, "count"):
        _patch_provider = _engine

    _name = name
    # Boot must resolve the friendly name too: without this the header showed
    # the folder slug ("WAVETABLE-PAD") until the instrument was re-selected,
    # while the menu and REPL showed "Wavetable Pad".
    if name:
        try:
            from . import browser as _br
            _name_label = _br._meta_name(name)
        except Exception:
            _name_label = name
    else:
        _name_label = None
    _running = True
    _tick = 0
    _load_knob_map()
    surface.start()
    _arm_pot_pickup()
    _push_led_levels()
    _start_poll()
    _schedule_ble_start()
    if name is None:
        print("cynthia: no instrument attached (no engine; UI stays generic)")
        # Paint the generic UI (header + brand) so the panel shows a live state
        # instead of a stale frame from the previous boot.
        toast(t("no_instrument"), 2500)
        _draw_ui(force=True)
        return False
    print("cynthia: attached to %s%s" % (name, (" — patch: " + current_patch_name()) if current_patch_name() else ""))
    _draw_ui(force=True)
    return True


def stop():
    """Stop the poll loop and the running sketch (PLAY -> BROWSER)."""
    global _engine, _sketch_mod, _seq, _running, _name, _patch_provider, _c_bound_pots
    _running = False
    _c_bound_pots = 0
    if hasattr(tulip, "cynthia_pots_clear_binds"):
        try:
            tulip.cynthia_pots_clear_binds()
        except Exception:
            pass
    # Disarm BEFORE clearing the sequence: with the poll gone there is nothing to
    # feed the watchdog, and a legitimately stopped poll must not look like a
    # hung one (that would reboot the board every time the user left PLAY).
    _disarm_watchdog()
    if _stepseq.playing:
        _stepseq.stop()
    if _seq is not None:
        _seq.clear()
        _seq = None
    if _engine is not None and hasattr(_engine, "stop"):
        try:
            _engine.stop()
        except Exception:
            pass
    import amyboard
    amyboard.stop_sketch()
    midi.all_notes_off()
    _engine = None
    _sketch_mod = None
    _patch_provider = None
    _name = None

def current():
    """Name of the loaded instrument, or None."""
    return _name if _running else None


def engine():
    """The loaded instrument engine (or None)."""
    return _engine


# --- Patch navigation (§12) ---

def _provider():
    return _patch_provider


def current_patch_name():
    p = _provider()
    if p is not None and hasattr(p, "name") and hasattr(p, "current"):
        try:
            return p.name(p.current())
        except Exception:
            pass
    if _engine is not None and hasattr(_engine, "get_patch_name"):
        return _engine.get_patch_name()
    return None


def set_patch(idx):
    p = _provider()
    if p is not None and hasattr(p, "select"):
        p.select(idx)
    elif _engine is not None and hasattr(_engine, "set_patch"):
        _engine.set_patch(idx)
    # A newly selected patch owns its parameters: re-arm pot pickup so the
    # physical knob positions do not immediately overwrite it.
    _arm_pot_pickup()
    _push_led_levels()
    if not _patch_list_active:
        _draw_ui(force=True)


def next_patch():
    p = _provider()
    if p is not None and hasattr(p, "current") and hasattr(p, "select") and hasattr(p, "count"):
        p.select((p.current() + 1) % p.count())
    elif _engine is not None and hasattr(_engine, "set_patch") and hasattr(_engine, "patch_index"):
        _engine.set_patch(_engine.patch_index + 1)
    _arm_pot_pickup()
    _push_led_levels()
    _draw_ui(force=True)
    return current_patch_name()


def prev_patch():
    p = _provider()
    if p is not None and hasattr(p, "current") and hasattr(p, "select") and hasattr(p, "count"):
        p.select((p.current() - 1) % p.count())
    elif _engine is not None and hasattr(_engine, "set_patch") and hasattr(_engine, "patch_index"):
        _engine.set_patch(_engine.patch_index - 1)
    _arm_pot_pickup()
    _push_led_levels()
    _draw_ui(force=True)
    return current_patch_name()


# --- Poll loop (§8: paced via TulipSequence, never busy-loop) ---

def _disarm_watchdog():
    """Stop the hardware watchdog from rebooting us. Called wherever the poll is
    intentionally stopped (stop(), and the calibration loop), because "no poll"
    is otherwise indistinguishable from "hung sketch"."""
    if hasattr(tulip, "cynthia_wdt_disarm"):
        try:
            tulip.cynthia_wdt_disarm()
        except Exception:
            pass


def _arm_watchdog():
    """Arm the hardware watchdog (idempotent)."""
    if hasattr(tulip, "cynthia_wdt_arm"):
        try:
            tulip.cynthia_wdt_arm()
        except Exception as e:
            print("cynthia: could not arm watchdog:", e)


def _start_poll():
    global _seq, _stable_after
    import sequencer
    # TulipSequence's "divider" is a note division: divider=1 is a WHOLE note
    # (4 beats = 2s at 120 BPM) — that made the surface poll run once every
    # two seconds. For a 1-tick period (~10ms at 120 BPM / 48 PPQ, ~96Hz)
    # the divider must be 4*PPQ. Keys, knobs, buttons and display all ride
    # this poll (single-threaded: they share one I2C bus).
    _seq = sequencer.TulipSequence(4 * sequencer.PPQ, _poll)
    # Arm the "this boot is stable" timer (see _poll / cynthia.guard).
    _stable_after = _tick + _STABLE_POLLS
    # Arm the hardware-side watchdog. This is the mechanism that recovers the
    # board from a sketch whose loop() never returns: the poll below stops
    # running, the C side sees no feed and reboots. Armed here (not at boot)
    # because only now is the poll actually running — see cynthia_wdt.h.
    _arm_watchdog()


# --- transient on-screen message -----------------------------------------
# Lots of actions used to be REPL-only (patch change, save, BLE connect, octave
# limits), which on a headless synth means "nothing happened". A toast is the
# single place that turns those into visible feedback.
_toast_text = None
_toast_until = 0


def toast(text, ms=1200):
    """Show `text` centred in the content area for `ms` milliseconds."""
    global _toast_text, _toast_until
    _toast_text = text
    _toast_until = time.ticks_add(time.ticks_ms(), ms)
    mark_dirty()


def _toast_active(now=None):
    global _toast_text
    if _toast_text is None:
        return False
    if now is None:
        now = time.ticks_ms()
    if time.ticks_diff(now, _toast_until) >= 0:
        _toast_text = None
        return False
    return True


def _draw_toast(disp):
    """Framed centered notification banner."""
    text = disp.fit_text(display.FONT_5X7, _toast_text, 114)
    w = disp.str_width(display.FONT_5X7, text)
    box_w = min(124, max(44, w + 14))
    bx = (128 - box_w) // 2
    by, bh = 24, 16
    disp.fill_rect(bx, by, box_w, bh, 1)
    disp.rect(bx + 1, by + 1, box_w - 2, bh - 2, 0)
    disp.draw_str(display.FONT_5X7, bx + (box_w - w) // 2, by + 11, text, 0)
_ble_connected = False
_low_batt_at = 0
_ble_start_at = None       # ticks_ms when BLE should come up (None = not queued)
_ble_trust_at = None       # when an up-and-running radio stops being suspect


def _schedule_ble_start(delay_ms=2500):
    """Queue the BLE radio to start after the UI has been stable for a while."""
    global _ble_start_at
    _ble_start_at = time.ticks_add(time.ticks_ms(), delay_ms)


def _maybe_start_ble(now):
    """Bring BLE up once, off the boot path, and clear the crash marker after it
    has survived a few seconds."""
    global _ble_start_at, _ble_trust_at
    if _ble_start_at is not None and time.ticks_diff(now, _ble_start_at) >= 0:
        _ble_start_at = None
        try:
            from . import settings as _settings
            if _settings.get("ble_midi_enabled"):
                _ble_mod.arm_pending()       # BEFORE start: a panic is fatal
                ok = _ble_mod.start(name=_settings.get("ble_name"))
                if ok:
                    _ble_trust_at = time.ticks_add(now, 10000)
                    print("cynthia: BLE MIDI advertising")
                else:
                    _ble_mod.clear_pending()
                    toast(t("ble_error"), 1500)
        except Exception as e:
            _ble_mod.clear_pending()
            print("cynthia: BLE start failed:", e)
    if _ble_trust_at is not None and time.ticks_diff(now, _ble_trust_at) >= 0:
        _ble_trust_at = None
        _ble_mod.clear_pending()


def _poll_notices(now):
    """Rare, cheap notifications: BLE link up, battery low."""
    global _ble_connected, _low_batt_at
    try:
        _ble_mod.service()      # re-advertise after a disconnect, if needed
        connected = _ble_mod.is_connected()
        if connected != _ble_connected:
            _ble_connected = connected
            mark_dirty()
            if connected:
                toast(t("ble_connected"), 1200)
    except Exception:
        pass
    # Low battery: only when the hardware reports it, and at most every 30s.
    if hasattr(tulip, "cynthia_battery_voltage"):
        try:
            v = tulip.cynthia_battery_voltage()
        except Exception:
            v = None
        if v is not None and v < 3.5 and v > 2.0:
            if time.ticks_diff(now, _low_batt_at) >= 30000:
                _low_batt_at = now
                toast("%s %.2fV" % (t("low_battery"), v), 1500)


def _drain_midi_tap():
    """Move C-injected MIDI events to the BLE forwarder and active sequencer."""
    if not hasattr(tulip, "cynthia_midi_tap"):
        return
    _ble = _ble_mod
    ble_on = _ble.is_connected()
    seq_cap = _seq_active and not _confirm_clear
    if not ble_on and not seq_cap:
        # Still drain, otherwise the ring fills and new events are dropped
        # while disconnected; nothing to forward to though.
        while tulip.cynthia_midi_tap() is not None:
            pass
        return
    msg = tulip.cynthia_midi_tap()
    while msg is not None:
        if ble_on:
            _ble.forward(msg)
        if seq_cap and _stepseq.on_midi_key(msg):
            mark_dirty()
        msg = tulip.cynthia_midi_tap()

def _poll(tick):
    """One UI poll. MUST NOT raise: a scheduled callback that throws is swallowed
    by the VM, which silently kills every later poll — keys keep playing (they are
    C-side) while buttons, knobs, joystick and display go dead until reboot. So
    the whole body is guarded, and the traceback is printed a bounded number of
    times so a recurring fault cannot flood the console and starve the REPL."""
    global _tick, _poll_faults
    # Feed the hardware watchdog FIRST AND UNCONDITIONALLY: this callback is the
    # liveness signal a stuck sketch cannot provide. It must happen before every
    # early return and before anything that could itself be slow, so a heavy poll
    # still counts as alive, and before the try/except, so a fault in the body
    # does not also stop the feed.
    #
    # Learned the hard way: the feed used to sit AFTER the `_STOP_POLL` check, so
    # pausing the UI to take a clean measurement also stopped the watchdog - 60s
    # later the board reset, six of those in a row tripped guard's WDT safe mode,
    # and the panel came up with a garbled screen and no input. A debug pause
    # must not be able to reboot the board.
    if hasattr(tulip, "cynthia_wdt_feed"):
        tulip.cynthia_wdt_feed()
    if not _running or _STOP_POLL:
        return
    try:
        _poll_body(tick)
    except Exception as e:
        # Report the first N faults with a full traceback (so the cause is
        # visible), then stay quiet: the poll runs at ~30Hz, so an unthrottled
        # print here would itself starve the REPL.
        _poll_faults += 1
        if _poll_faults <= _MAX_POLL_FAULTS:
            print("cynthia: poll error #%d:" % _poll_faults)
            try:
                sys.print_exception(e)
            except Exception:
                print("  ", type(e).__name__, e)
            if _poll_faults == _MAX_POLL_FAULTS:
                print("cynthia: further poll errors will be suppressed")
        return


def _prof_add(name, t0):
    e = _prof.get(name)
    d = time.ticks_diff(time.ticks_us(), t0)
    if e is None:
        _prof[name] = [d, 1]
    else:
        e[0] += d
        e[1] += 1


def _prof_add_val(name, v):
    e = _prof.get(name)
    if e is None:
        _prof[name] = [v, 1]
    else:
        e[0] += v
        e[1] += 1


def poll_profile(on=None):
    """REPL: where one UI poll spends its time, and how often it paints.

    rt.poll_profile(True) to start, use the UI for a few seconds, then
    rt.poll_profile() to print and reset. Reports the poll rate, the paint rate
    (that is the screen's actual FPS) and the average cost of the input scan
    versus the draw+flush. The two numbers that matter for raising the FPS are
    the paint rate and "draw+paint": a full 128x64 SH1106 push is 1024 bytes,
    ~23ms of I2C at 400kHz, so if draw+paint dominates that is the target.
    """
    global _PROFILE, _prof
    if on is not None:
        _PROFILE = bool(on)
        _prof = {}
        print("cynthia: poll profiling %s" % ("on" if _PROFILE else "off"))
        if _PROFILE:
            print("cynthia: use the UI for a few seconds, then call"
                  " rt.poll_profile() with no argument")
        return _PROFILE
    if not _prof:
        print("cynthia: no samples - run rt.poll_profile(True) first")
        return None
    tot_us, tot_n = _prof.get("total", [1, 1])
    secs = tot_us / 1000000.0
    rate = tot_n / secs if secs else 0.0
    print("cynthia: %d polls in %.1fs = %.1f Hz, %.2f ms each"
          % (tot_n, secs, rate, tot_us / tot_n / 1000.0))
    for k in ("input", "draw+paint", "flush", "pages", "total"):
        e = _prof.get(k)
        if not e:
            continue
        if k == "pages":
            print("  %-11s %7.1f pages avg  %4d paints" % (k, e[0] / e[1], e[1]))
        else:
            print("  %-11s %7.2f ms avg  %4d times  %6.1f/s"
                  % (k, e[0] / e[1] / 1000.0, e[1], e[1] / secs if secs else 0.0))
    out = {k: v[0] / v[1] for k, v in _prof.items()}
    _prof = {}
    return out


def _poll_body(tick):
    """The actual poll work, split out so _poll can guard it as a unit."""
    global _tick, _stable_after, _last_knob_ch, _last_knob_time, _dirty
    global _last_knob_src
    t_body = time.ticks_us() if _PROFILE else 0
    now = time.ticks_ms()
    # Tick sequencer FIRST (microsecond clock) before any knob/UI work so
    # changing a synth parameter or menu row can never delay a due step.
    if _stepseq.tick() and _seq_active:
        mark_dirty()
    if _looper.active and _looper.refresh(now):
        mark_dirty()

    t0 = time.ticks_us() if _PROFILE else 0
    surface.poll(now)
    if _PROFILE:
        _prof_add("input", t0)

    # Route pot movement: in relative mode, _apply_knob_deltas runs even if no
    # instrument engine is loaded so menu knobs work from Browser / Settings too.
    if _rel_pots:
        _apply_knob_deltas(now)
    elif midi.knob_cc or (_engine is not None and hasattr(_engine, "update_pot")):
        for ch, v in surface.knob_changes():
            if not 0 <= ch < 16:
                continue
            if midi.knob_cc and not (_menu_knob_mask() & (1 << ch)):
                midi.knob(ch, _clamp01(v))
            if not hasattr(_engine, "update_pot") or (_active_pots is not None and ch not in _active_pots):
                continue
            # Pickup: a freshly loaded patch owns its parameters until the
            # player actually moves this control.
            if ch < len(_pot_armed) and not _pot_armed[ch]:
                d = v - _pot_base[ch]
                if d < 0:
                    d = -d
                if d < PICKUP_EPS:
                    continue
                _pot_armed[ch] = True
            # Physical pot -> engine parameter channel. Identity unless the
            # player reassigned it in the instrument's local settings.
            target = _knob_map[ch] if ch < len(_knob_map) else ch
            _engine.update_pot(target, v)
            # Record the MAPPED channel so the overlay names the parameter
            # that actually changed.
            _last_knob_ch = target
            _last_knob_src = ch
            _last_knob_time = now
            mark_dirty()

    # Forward MIDI that the C input task injected directly (the 28 keys).
    # Those bypass cynthia.midi.inject(), so the BLE forwarder never sees them
    # and the host received joystick/pot traffic but no notes at all.
    _drain_midi_tap()

    # Second sequencer tick after knob/MIDI processing: catches any step or
    # gate-off that became due during an amy.send()/update_pot() call (e.g.
    # turning Juno/DX7/Sampler params while the sequencer plays).
    if _stepseq.tick() and _seq_active:
        mark_dirty()

    # Show the knob positions on the pot-board LEDs, once per poll: every poll
    # is ~57Hz, which is the strip's practical frame rate, and the driver only
    # rewrites a pixel when its brightness byte actually changes.
    _push_led_levels()
    # Joystick → MIDI pitch bend (X axis) + modulation (Y axis), C++ style.
    #
    # Only in PLAY. The same stick navigates the browser, settings, patch list
    # and pots screens; sending bend/CC1 while doing that bent the note you were
    # holding and moved the mod wheel every time you scrolled a menu.
    joy = surface.joystick()
    ui_open = (_quick_active or _menu_active or _settings_active or _save_menu_active
               or _patch_list_active or _pots_active or _local_active
               or _pots_debug or _seq_active or _looper.active)
    if ui_open:
        # Keep pitch bend centered while any menu is open: clicking or pushing
        # the stick to enter a menu could otherwise leave the synth detuned.
        # midi.pitch_bend() dedupes identical values, so this sends once.
        midi.pitch_bend(0.0)
    elif joy is not None:
        jx, jy, j_btn = joy
        midi.pitch_bend((jx - 0.5) * 2.0)
        # CC1 is unipolar: center and down are off, full up is 127.
        midi.cc(1, (jy - 0.5) * 254 if jy > 0.5 else 0)
    if joy is not None:
        jx, jy, j_btn = joy
    if _confirm_clear:
        pass  # Freeze selection until the player accepts or cancels.
    elif _quick_active:
        if joy is not None:
            dx, dy = _nav_steps(jx, jy, now)
            if dy:
                _quick_move(-dy, vertical=True)
            elif dx:
                target = (_quick_sel & ~1) + (1 if dx > 0 else 0)
                if target != _quick_sel and _quick_enabled & (1 << target):
                    _quick_move(dx)
    elif _menu_active:
        if joy is not None:
            _handle_joystick_menu(jx, jy)
    elif _patch_list_active:
        if joy is not None:
            _handle_joystick_patch_list(jx, jy)
    elif _save_menu_active:
        if joy is not None:
            _handle_joystick_save_menu(jx, jy)
    elif _settings_active or _local_active:
        if joy is not None:
            _handle_joystick_editor(jx, jy)
    elif _pots_active and _pots_edit:
        if joy is not None:
            _handle_joystick_pots(jx, jy)
    elif _pots_debug:
        if joy is not None:
            _handle_joystick_pot_debug(jx, jy)
    elif _seq_active:
        if joy is not None:
            _handle_joystick_seq(jx, jy)
    elif _looper.active and joy is not None:
        dx, dy = _nav_steps(jx, jy, now)
        if dx or dy:
            _looper.move(dx, dy)
            mark_dirty()

    # Hold gestures (chords and axis holds). Single-button holds arrive as
    # long_press events from the C input task; these cover what an event
    # cannot express. See cynthia/gestures.py.
    _gestures.poll(now)
    # A held gesture draws a progress bar; repaint while one is engaged (the
    # ordinary redraw-on-change would leave it stale for up to 2s).
    if _gestures.active() is not None:
        mark_dirty()

    # Instrument per-tick hook (e.g. Sampler hold-to-record + live waveform).
    if _engine is not None and hasattr(_engine, "poll"):
        try:
            if _engine.poll(now, surface.buttons(), _ui_free()):
                mark_dirty()
        except Exception:
            pass

    # Route control-button events.
    for ev in surface.events():
        _handle_event(ev)
    # board dying. This is what resets the boot guard's post-boot (watchdog)
    # counter: a sketch that completes boot and *then* hangs every time will
    # never get here, so the counter accumulates and safe mode eventually trips
    # (see cynthia/guard.py note_wdt_boot). An occasional one-off reset never
    # accumulates, because any boot that survives this long clears it.
    if _stable_after is not None and _tick >= _stable_after:
        _stable_after = None
        try:
            from . import guard
            guard.clear_wdt()
        except Exception:
            pass

    # The knob overlay auto-expires after 500ms; when it does, the screen must
    # repaint back to the normal header even though no event arrived.
    if _last_knob_ch >= 0 and time.ticks_diff(now, _last_knob_time) >= 500:
        _last_knob_ch = -1
        mark_dirty()

    # Paint when something changed, or on a slow timer for values that drift on
    # their own (the battery readout). Replaces the old unconditional repaint
    # every 3rd poll, which resent an identical 1024-byte frame ~10x/sec.
    # Expire a toast promptly: otherwise it would linger until the next forced
    # repaint (up to _REFRESH_MS).
    if _toast_text is not None and not _toast_active(now):
        mark_dirty()

    _maybe_start_ble(now)

    if _pots_debug and (_tick % 10) == 0:
        # Realtime scope at ~10Hz. The limit is the panel, not the sampling: one
        # full 128x64 SH1106 push is ~23ms of I2C (8 pages x 129 bytes at
        # 400kHz), so repainting faster would spend more than half the frame on
        # the bus and starve the poll. Sampling still runs at the driver's 50Hz.
        mark_dirty()
    if _pots_active and (_tick % 12) == 0:
        # Live bars: ~8Hz is plenty and keeps I2C traffic modest.
        mark_dirty()

    _poll_notices(now)

    _tick += 1
    if (_dirty or (_REFRESH_MS and time.ticks_diff(now, _last_paint_ms) >= _REFRESH_MS)) \
            and time.ticks_diff(now, _last_paint_ms) >= _PAINT_MIN_MS:
        if _PROFILE:
            t0 = time.ticks_us()
            _d = surface.display()
            _p0 = _d.pages_total if _d is not None else 0
            _s0 = _d.show_us_total if _d is not None else 0
            _draw_ui()
            _prof_add("draw+paint", t0)
            if _d is not None:
                _prof_add_val("flush", _d.show_us_total - _s0)
                _prof_add_val("pages", _d.pages_total - _p0)
        else:
            _draw_ui()
    if _PROFILE:
        _prof_add("total", t_body)

# In-situ poll profiling (off unless rt.poll_profile(True)). Timed INSIDE the
# real polls as they run: calling _poll() from the REPL measures it interleaved
# with the sequencer's own scheduled polls, which is what made an earlier
# measurement of this look 200x off.
_PROFILE = False
_prof = {}              # phase -> [total_us, count]

_last_joy = None
_last_knob_ch = -1      # mapped engine channel of the last knob that moved
_last_knob_src = -1     # physical knob that moved (indexes _pot_pos)
_last_knob_time = 0

# --- joystick nav: edge-triggered stepping -------------------------------
# The original C++ mapped the stick's POSITION to a menu row (top third = row 0,
# bottom third = row 1). That works for two rows because releasing the stick
# recentres it and re-selects the same row. With three selectable rows it breaks
# completely: the middle band forced row 1 on every poll, so the cursor snapped
# back to row 1 whenever the stick was released and rows 0/2 were unreachable
# without holding.
#
# So navigation is STEP-based: a deflection produces one step, and further steps
# come from auto-repeat while held. A latch prevents a held stick from stepping
# on every poll, and the stick must return near centre to re-arm.
_JOY_DEAD = 0.24        # deflection from centre needed to engage
_JOY_HOLD = 0.14        # must stay past this to keep repeating (hysteresis)
_JOY_RELEASE = 0.10     # must come back inside this to re-arm
_JOY_INITIAL_MS = 300   # delay before first auto-repeat after a fresh push
_JOY_REPEAT_MS = 165    # steady, consistent auto-repeat cadence while held
_JOY_REL_MS = 70        # sustained neutral time required to clear latched dir

_joy_dir = [0, 0]        # latched direction per axis (-1, 0, +1)
_joy_next = [0, 0]       # ticks_ms of the next auto-repeat per axis
_joy_rel_since = [0, 0]  # ticks_ms when axis entered release zone (0 = not in)
# After a screen change the stick must return near centre once before it can
# step again. Otherwise opening a screen while the stick is deflected (e.g. the
# hold-down gesture that opens local settings) immediately scrolls the cursor.
_joy_armed = [True, True]


def _joy_axis(i, v, now, repeat_ms=_JOY_REPEAT_MS):
    """Discrete step for axis `i` from a 0..1 value centred at 0.5.

    Returns -1/0/+1; non-zero only on a fresh deflection or a steady grid-locked
    auto-repeat. Uses hysteresis (_JOY_DEAD engage vs _JOY_HOLD hold vs
    _JOY_RELEASE release) PLUS a 70ms release debounce (_JOY_REL_MS): a single
    transient dip to center can NEVER reset `_joy_dir` and cause a sudden
    double-step speedup or pause while holding the stick.
    """
    off = v - 0.5
    if not _joy_armed[i]:
        if abs(off) <= _JOY_RELEASE:
            _joy_armed[i] = True
        return 0
    cur = _joy_dir[i]
    thresh = _JOY_HOLD if cur != 0 else _JOY_DEAD
    d = 0
    if off > thresh:
        d = 1
    elif off < -thresh:
        d = -1
    if d == 0:
        if cur != 0:
            if abs(off) <= _JOY_RELEASE:
                if _joy_rel_since[i] == 0:
                    _joy_rel_since[i] = now
                elif time.ticks_diff(now, _joy_rel_since[i]) >= _JOY_REL_MS:
                    _joy_dir[i] = 0
                    _joy_rel_since[i] = 0
            else:
                _joy_rel_since[i] = 0
        return 0
    _joy_rel_since[i] = 0
    if d != cur:
        _joy_dir[i] = d
        _joy_next[i] = time.ticks_add(now, _JOY_INITIAL_MS)
        return d
    if repeat_ms and time.ticks_diff(now, _joy_next[i]) >= 0:
        # Advance relative to the scheduled tick (grid-locked) so poll jitter
        # cannot make consecutive steps speed up or slow down. If stalled past
        # 2 periods, re-anchor to `now` so we never burst multiple steps.
        nxt = time.ticks_add(_joy_next[i], repeat_ms)
        if time.ticks_diff(now, nxt) >= repeat_ms:
            nxt = time.ticks_add(now, repeat_ms)
        _joy_next[i] = nxt
        return d
    return 0


def _joy_reset():
    """Forget latched directions and require a neutral stick before stepping."""
    _joy_dir[0] = _joy_dir[1] = 0
    _joy_rel_since[0] = _joy_rel_since[1] = 0
    _joy_armed[0] = _joy_armed[1] = False
    _menu_knob_reset()
    _sync_bind_suppress()
    # Immediately re-center pitch bend on menu open/close transitions so a
    # stick deflected during a click/long-press never leaves the synth bent.
    midi.pitch_bend(0.0)
    midi.cc(1, 0)

def _nav_steps(jx, jy, now, repeat_x=True):
    # Feed both latches, but a diagonal push must not edit the row it lands on.
    dy = _joy_axis(1, jy, now)
    dx = _joy_axis(0, jx, now, _JOY_REPEAT_MS if repeat_x else 0)
    if not dx and not dy:
        return 0, 0
    if abs(jy - 0.5) >= abs(jx - 0.5):
        return 0, dy
    return dx, 0


def _handle_joystick_menu(jx, jy):
    dx, dy = _nav_steps(jx, jy, time.ticks_ms())
    if dy:
        changed = _menu_move(-dy) if _menu_style() == "list" else _menu_move_row(-dy)
    else:
        changed = dx and _menu_style() == "grid" and _menu_move(dx)
    if changed:
        mark_dirty()


def _handle_joystick_patch_list(jx, jy):
    dx, dy = _nav_steps(jx, jy, time.ticks_ms(), False)
    if dx:
        _switch_bank(dx > 0)
    elif dy:
        _patch_move(-dy)


def _open_quick():
    global _quick_active, _quick_enabled, _quick_sel, _toast_text
    _toast_text = None
    _quick_enabled = 0x87  # Steps, Looper, Sounds, Settings
    if _name:
        _quick_enabled |= 1 << 6
    p = _provider()
    if p and hasattr(p, "count") and p.count() > 1:
        _quick_enabled |= 1 << 3
    if hasattr(_engine, "local_settings_step") and hasattr(_engine, "local_settings_rows"):
        try:
            if _engine.local_settings_rows():
                _quick_enabled |= 1 << 4
        except Exception as exc:
            # A sketch's optional editor must not lock the player out of Sounds.
            print("cynthia: editor unavailable:", exc)
    if _engine and hasattr(_engine, "save_patch_state"):
        _quick_enabled |= (1 << 5) | (1 << 3)
    if not _quick_enabled & (1 << _quick_sel):
        _quick_sel = 2
    _looper.refresh()
    _quick_active = True
    _joy_reset()
    _draw_ui(force=True)


def _quick_move(delta, vertical=False):
    global _quick_sel
    step = 1 if delta > 0 else -1
    if vertical:
        step *= 2
    for _ in range(min(8, abs(delta))):
        for _ in range(8):
            _quick_sel = (_quick_sel + step) % 8
            if _quick_enabled & (1 << _quick_sel):
                break
    mark_dirty()


def _quick_button(idx, kind):
    global _quick_active
    if (idx == BTN_PATCH_PREV and kind == "short_press") or (idx == 4 and kind == "long_press"):
        _quick_active = False
        _joy_reset()
        _draw_ui(force=True)
    elif kind == "short_press":
        if idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
            _quick_move(1 if idx == BTN_OCTAVE_UP else -1)
        elif idx == BTN_PATCH_NEXT and _quick_sel == 0:
            _stepseq.toggle_play()
            _push_led_levels()
            mark_dirty()
        elif idx == BTN_PATCH_NEXT and _quick_sel == 1 and _looper.length:
            _looper.command("stop" if _looper.playing else "play")
            mark_dirty()
        elif idx in (4, BTN_PATCH_NEXT):
            _quick_active = False
            (open_sequencer, open_looper, open_menu, _toggle_patch_list,
             open_local_settings, _open_save_menu, _edit_knobs, open_settings)[_quick_sel]()


def _edit_knobs():
    open_pots(edit=True)


def _octave_feedback(before, after):
    """Repaint header for the new octave (no center toast popup)."""
    if after != before:
        mark_dirty()
    print("cynthia: octave", after)

def _handle_event(ev):
    global _menu_active, _menu_last_sel, _confirm_clear
    global _save_menu_active
    if not ev:
        return

    if ev[0] == "button":
        _, idx, kind = ev
        short = kind == "short_press"
        back = (short and idx == BTN_PATCH_PREV) or (idx == 4 and kind == "long_press")
        if _confirm_clear:
            if short and idx == 4:
                if _looper.active:
                    _looper.command("clear")
                else:
                    _stepseq.clear_all()
                toast(t("seq_cleared"), 600)
                _push_led_levels()
            _confirm_clear = False
            _joy_reset()
            _draw_ui(force=True)
            return
        if _quick_active:
            _quick_button(idx, kind)
            return
        if _pots_active:
            if back or (short and idx == 4):
                close_pots()
            elif short and _pots_edit and idx == BTN_PATCH_NEXT:
                _move_pot(panels.ROWS)
            elif short and _pots_edit and idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
                _assign_pot(-1 if idx == BTN_OCTAVE_DOWN else 1)
            return
        if _pots_debug:
            if back:
                global _pot_dbg_back
                _pot_dbg_back = None
                close_pot_debug()
            elif kind == "short_press" and idx == 4:
                drv = _pot_driver()
                if drv is not None and not drv.scan_enabled():
                    # Stopped: the click steps the scan instead of leaving, so
                    # a frozen mux can be advanced one address at a time.
                    drv.scan_once()
                    _draw_ui(force=True)
                else:
                    close_pot_debug()
            elif short and idx == BTN_PATCH_NEXT:
                # Next tunes the mux settle time; the stick already owns
                # pot selection and scan rate.
                _cycle_pot_settle()
                _draw_ui(force=True)
            elif kind == "short_press":
                # Octave buttons: SPI clock (the sample window). Patch buttons
                # above own the settle time; the stick owns pot and scan mode.
                _cycle_pot_baud()
                _draw_ui(force=True)
            return
        if _local_active or _settings_active:
            if back:
                if _local_active:
                    close_local_settings()
                else:
                    close_settings()
            elif short and idx == BTN_PATCH_NEXT:
                row = _local_row if _local_active else _settings_row
                total = _local_count if _local_active else len(_SETTINGS_ROWS)
                top = _page_top(row) + panels.ROWS
                _select_editor_row(top if top < total else 0)
            elif short and idx in (4, BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
                _edit_value(-1 if idx == BTN_OCTAVE_DOWN else 1, idx == 4)
            return
        if kind == "long_press" and idx == BTN_PATCH_NEXT and (_seq_active or _looper.active):
            if _seq_active or _looper.counts[_looper.track]:
                if _seq_active:
                    _stepseq.reset_rec_state()
                _confirm_clear = True
                _draw_ui(force=True)
            return
        if _looper.active:
            _handle_loop_button(idx, kind)
            return
        if _seq_active:
            if kind == "short_press" and idx == 4:
                _stepseq.toggle_play()
                _push_led_levels()
                _draw_ui(force=True)
            elif back:
                close_sequencer()
            elif kind == "short_press" and idx == BTN_PATCH_NEXT:
                _stepseq.clear_step(advance=True)
                _push_led_levels()
                _draw_ui(force=True)
            elif kind in ("short_press", "long_press") and idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
                if _gesture_active("calibrate"):
                    return
                delta = -1 if idx == BTN_OCTAVE_DOWN else 1
                if _stepseq.focus_row == 0:
                    _stepseq.adjust_bar_param(delta)
                    _push_led_levels()
                    _draw_ui(force=True)
                else:
                    before = midi.octave_shift()
                    now_oct = midi.octave_shift(before + delta)
                    _octave_feedback(before, now_oct)
            return
        # A slightly long octave press still shifts once.
        if kind == "long_press" and idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
            # ...unless the 5s calibration chord is in progress, in which case
            # both octave buttons are held on purpose and must not shift octaves.
            if _gesture_active("calibrate"):
                return
            kind = "short_press"
        # Single-button holds come from C; sample direction only on that event.
        if kind == "long_press" and idx == 4:
            # Idle PLAY: UP = Sequencer, DOWN = Pots, RIGHT = MIDI Looper.
            # Center retains Browser. No axis-only timer or new button chord.
            if _ui_free():
                joy = surface.joystick()
                if joy is not None:
                    if joy[1] > 0.7:
                        open_sequencer()
                        return
                    if joy[1] < 0.3:
                        open_pots()
                        return
                    if joy[0] > 0.7:
                        open_looper()
                        return
            if _save_menu_active:
                _close_save_menu()
            elif _patch_list_active:
                _toggle_patch_list()
            elif _menu_active:
                close_menu()
            else:
                open_menu()
            return

        if _menu_active:
            if back:
                close_menu()
                return
            if short and idx in (4, BTN_PATCH_NEXT):
                idx_sel = _menu_selected_index()
                if idx_sel is None:
                    # Empty grid cell: say so instead of silently doing nothing.
                    print("cynthia: empty cell (only %d instruments)"
                          % len(_menu_insts))
                elif idx_sel == SETTINGS_SLOT:
                    # Settings is an app at the same level as the instruments.
                    _menu_last_sel = SETTINGS_SLOT
                    _menu_active = False
                    open_settings()
                else:
                    name = _menu_insts[idx_sel]
                    _menu_last_sel = idx_sel
                    print("cynthia: selecting %s..." % name)
                    _menu_active = False
                    _joy_reset()
                    play(name)
                return
            if short and idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
                if _menu_move(-1 if idx == BTN_OCTAVE_DOWN else 1):
                    mark_dirty()
            return

        if _save_menu_active:
            if back or (short and idx == 4 and not _save_menu_save_selected):
                _close_save_menu()
            elif short and idx == 4:
                if _do_save_current_patch() is not None:
                    _save_menu_active = False
                    _joy_reset()
                else:
                    toast(t("cal_save_failed"))
                _draw_ui(force=True)
            return

        if _patch_list_active:
            if back:
                _toggle_patch_list()
            elif short and idx == 4:
                if _select_current_patch_list_item():
                    _toggle_patch_list()
            elif short and idx == BTN_PATCH_NEXT:
                _switch_bank(not _patch_list_user)
            elif short and idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP):
                _patch_move(-panels.ROWS if idx == BTN_OCTAVE_DOWN else panels.ROWS)
            return

        # Not in menu: route button to normal functions.
        # C++ System.cpp: long-press btn2 (prev) → SAVE menu; long-press btn3
        # (next) → patch LIST. Short press keeps normal patch navigation.
        if kind == "long_press":
            if _engine is not None and hasattr(_engine, "handles_button") \
                    and _engine.handles_button(idx, kind):
                return
            if idx == BTN_PATCH_PREV:
                if not hasattr(_engine, "save_patch_state"):
                    toast(t("cannot_save"))
                else:
                    _open_save_menu()
            elif idx == BTN_PATCH_NEXT:
                _toggle_patch_list()
            return
        if kind != "short_press":
            return
        if idx == 4:
            _open_quick()
        elif idx == BTN_OCTAVE_DOWN:
            before = midi.octave_shift()
            now_oct = midi.octave_shift(before - 1)
            _octave_feedback(before, now_oct)
        elif idx == BTN_OCTAVE_UP:
            before = midi.octave_shift()
            now_oct = midi.octave_shift(before + 1)
            _octave_feedback(before, now_oct)
        elif idx == BTN_PATCH_PREV:
            if _engine is not None and hasattr(_engine, "on_button") and _engine.on_button(idx):
                _draw_ui(force=True)
            else:
                print("cynthia: patch", prev_patch())
        elif idx == BTN_PATCH_NEXT:
            if _engine is not None and hasattr(_engine, "on_button") and _engine.on_button(idx):
                _draw_ui(force=True)
            else:
                print("cynthia: patch", next_patch())

# --- Settings app (§17) ---------------------------------------------------
# A peer of the instruments in the menu: same cursor space, its own screen.
# Every row edits one key in /user/settings.json (cynthia/settings.py).
# Changes apply immediately; BLE start/stop errors appear in its status row.

_settings_active = False
_settings_row = 0
_SETTINGS_ROWS = (
    ("locale", "choice", "language"),
    ("menu_style", "choice", "menu_style"),
    ("midi_channel", "int", "midi_channel"),
    ("velocity", "int", "velocity"),
    ("octave", "int", "octave"),
    ("ble_midi_enabled", "toggle", "ble_midi"),
    ("ble_name", "choice", "ble_name"),
    ("ble_status", "info", "ble_status"),
    ("local_control", "toggle", "local_control"),
    ("knob_cc", "toggle", "knob_cc"),
    ("pots", "action", "pots"),
    ("pot_debug", "action", "pot_debug"),
    ("calibrate", "action", "calibrate"),
    ("back", "back", "back"),
)


# How each row is presented and what its value cycles through.
_SETTINGS_CHOICES = {
    "locale": ("en", "ru"),
    "menu_style": ("grid", "list"),
    "ble_name": ("CYNTHIA", "CYNTHIA-1", "MIDI"),
}
_SETTINGS_RANGE = {
    "midi_channel": (0, 15),
    "velocity": (1, 127),
    "octave": (-4, 4),
}


def open_settings():
    """Enter the settings app (BROWSER -> SETTINGS)."""
    global _settings_active
    from . import settings as _settings
    _settings.reload()          # pick up hand edits made over the REPL
    _settings_active = True
    _joy_reset()
    _draw_ui(force=True)


def close_settings():
    global _settings_active
    _settings_active = False
    from . import settings as _settings
    if not _settings.flush():
        toast(t("cal_save_failed"))
    _joy_reset()
    _draw_ui(force=True)

def is_settings_active():
    return _settings_active


def settings_value_text(key, value):
    """Render one setting's value for the screen."""
    if key == "ble_status":
        # Read-only row: shows what the radio is actually doing, so a silent
        # pairing failure is visible instead of looking like a dead toggle.
        _ble = _ble_mod
        st = _ble.status()
        if not _ble.is_available():
            return "n/a"
        if st["error"]:
            # Failed startup may leave enabled=False; do not hide it as Off.
            return t("ble_error")
        if not st["enabled"]:
            return t("ble_off")
        if st["connected"]:
            return t("connected")
        return t("advertising")
    if key == "locale":
        return "Русский" if value == "ru" else "English"
    if key == "menu_style":
        return t("view_list") if value == "list" else t("view_grid")
    if key in ("ble_midi_enabled", "local_control", "knob_cc"):
        return t("ble_on") if value else t("ble_off")
    if key == "midi_channel":
        return str(int(value) + 1)
    if key == "octave":
        return "%+d" % int(value)
    return str(value)


def _settings_step(key, kind, delta):
    """Advance one setting by `delta` and persist it."""
    from . import settings as _settings
    cur = _settings.get(key)
    if kind == "info":
        return
    if kind == "action":
        if key == "pots":
            close_settings()
            open_pots()
            return
        if key == "pot_debug":
            # Live two-channel scope for one pot; stick up/down picks the pot.
            close_settings()
            open_pot_debug(0, back="settings")
            return
        if key == "calibrate":
            # Leave the settings screen first: calibration owns the display and
            # must not have a menu repaint fighting it.
            close_settings()
            calibrate_ui()
        return
    if kind == "toggle":
        new = not bool(cur)
    elif kind == "choice":
        opts = _SETTINGS_CHOICES.get(key, ())
        if not opts:
            return
        try:
            i = opts.index(cur)
        except ValueError:
            i = 0
        new = opts[(i + delta) % len(opts)]
    elif kind == "int":
        lo, hi = _SETTINGS_RANGE.get(key, (0, 127))
        new = min(hi, max(lo, int(cur) + delta))
    else:
        return
    _settings.set(key, new, save=False)
    if key == "locale":
        i18n.locale(new)
    elif key in ("midi_channel", "velocity", "local_control", "knob_cc"):
        midi.channel(int(_settings.get("midi_channel")))
        midi.velocity(int(_settings.get("velocity")))
        midi.configure_controller(_settings.get("local_control"), _settings.get("knob_cc"))
    elif key == "octave":
        midi.octave_shift(int(new))
    elif key == "ble_midi_enabled":
        # Turning BLE on/off live is safe: start() only advertises and taps the
        # MIDI bus, and stop() unhooks the tap. The radio stack itself is
        # compiled in at boot, which is the part that needs a reboot (to change
        # that you would reflash), not the advertising.
        _ble = _ble_mod
        if new:
            _ble.arm_pending()
            if _ble.start(name=_settings.get("ble_name")):
                global _ble_trust_at
                _ble_trust_at = time.ticks_add(time.ticks_ms(), 10000)
                print("cynthia: BLE MIDI enabled")
            else:
                _ble.clear_pending()
                print("cynthia: BLE MIDI failed:", _ble.status()["error"])
        else:
            _ble.clear_pending()
            _ble.stop()
            print("cynthia: BLE MIDI disabled")
    print("cynthia: %s = %s" % (key, new))


def _draw_settings_ui(disp):
    from . import settings
    top = _page_top(_settings_row)
    panels.page(disp, t("settings_title"), top, len(_SETTINGS_ROWS))
    for ri in range(top, min(len(_SETTINGS_ROWS), top + panels.ROWS)):
        key, kind, label = _SETTINGS_ROWS[ri]
        number = ""
        if kind == "action":
            value = ">"
        elif kind == "back":
            value = ""
        else:
            value = settings_value_text(key, settings.get(key))
            if kind != "info":
                number = str(ri - top + 1)
        panels.row(disp, ri - top, ri == _settings_row, t(label), value, number)


def _page_top(row):
    return row - row % panels.ROWS


def _select_editor_row(row):
    global _settings_row, _local_row
    current = _local_row if _local_active else _settings_row
    count = _local_count if _local_active else len(_SETTINGS_ROWS)
    row = max(0, min(count - 1, row))
    if row == current:
        return
    if _local_active:
        _local_row = row
    else:
        _settings_row = row
    if _page_top(current) != _page_top(row):
        # A partial turn on the previous page must not edit the new row.
        for i in range(panels.ROWS):
            _menu_knob_acc[i] = 0.0
        _sync_bind_suppress()
    mark_dirty()


def _edit_value(delta, click=False):
    if _local_active:
        _local_step_row(_local_row, delta)
        return
    key, kind, label = _SETTINGS_ROWS[_settings_row]
    if kind == "back" and click:
        close_settings()
    elif kind in ("int", "toggle", "choice") or (kind == "action" and click):
        _settings_step(key, kind, delta)
        mark_dirty()


def _handle_joystick_editor(jx, jy):
    dx, dy = _nav_steps(jx, jy, time.ticks_ms())
    if dy:
        _select_editor_row((_local_row if _local_active else _settings_row) - dy)
    elif dx:
        _edit_value(dx)


# --- Pots app --------------------------------------------------------------
# 16 physical pots, no on-screen map: the only way to learn which knob is
# "Custom 3" was to turn each one. This lists them with live bars, and shows
# which pots are still waiting for pickup (so a patch's parameters are safe).
_pots_active = False
_pots_edit = False       # opened from local settings: assignments are editable
_pots_sel = 0            # physical pot under the cursor while editing



# --- Pot channel scope ------------------------------------------------------
# Full-panel view of ONE pot's two wiper channels, for chasing a bad board.
# Shows both raw counts as bars, the raw count the second wiper SHOULD have
# (180 degrees away), and the resulting error - so a broken pair is visible at a
# glance instead of being inferred from numbers.
_pots_debug = False
_pot_dbg_sel = 0
_pot_dbg_back = None   # screen to return to on exit ("settings" or None)
# Scan settings the scope cycles through: (mode, period_ms).
#   "all" - visit every mux address (normal operation)
#   "one" - seek only the selected pot's two addresses, so the mux parks there
#   None  - stop scanning entirely
_POT_DBG_RATES = (
    ("all", 20), ("all", 50), ("all", 100), ("all", 200), ("all", 500),
    ("all", 1000),
    ("one", 20), ("one", 50), ("one", 100), ("one", 200),
    (None, None),
)
_pot_dbg_rate = 0


def _pot_driver():
    from . import registry
    for d in registry.drivers().values():
        if hasattr(d, "debug"):
            return d
    return None


def open_pot_debug(pot=0, back=None):
    """Show the two raw channels of physical pot `pot` (0-based).

    `back` names the screen to return to on exit (the settings app passes
    "settings"), so leaving the scope does not dump you into PLAY.
    """
    global _pots_debug, _pot_dbg_sel, _pots_active, _pots_edit, _pot_dbg_back
    _pot_dbg_back = back
    # Screens are mutually exclusive; the scope replaces whatever was up.
    _pots_active = False
    _pots_edit = False
    _pots_debug = True
    _pot_dbg_sel = max(0, min(15, int(pot)))
    _joy_reset()
    _sync_pot_dbg_rate()
    print("cynthia: pot scope P%02d — stick up/down = pot, left/right = scan rate"
          % (_pot_dbg_sel + 1))
    _draw_ui(force=True)


def close_pot_debug():
    global _pots_debug, _pot_dbg_back
    _pots_debug = False
    # Leaving the scope restores normal pacing: a pot board left frozen would
    # look like dead knobs everywhere else in the UI.
    drv = _pot_driver()
    if drv is not None:
        if hasattr(drv, "set_single_pot"):
            drv.set_single_pot(None)
        if hasattr(drv, "set_scan_period"):
            drv.set_scan_period(20)
    _joy_reset()
    back = _pot_dbg_back
    _pot_dbg_back = None
    if back == "settings":
        open_settings()
        return
    _draw_ui(force=True)


def is_pot_debug_active():
    return _pots_debug


def pot_debug(pot=0):
    """REPL alias: show pot `pot` on screen."""
    open_pot_debug(pot)


def _expected_wiper1(raw0):
    """Raw count wiper 1 should read when wiper 0 reads `raw0`.

    The wipers are 180 deg apart on a 340 deg track, i.e. +-541.6 counts. Pick
    whichever candidate lands inside the ADC range (both cannot).
    """
    off = (180.0 / 340.0) * 1023.0
    a = raw0 - off
    b = raw0 + off
    if 0 <= a <= 1023:
        return a
    if 0 <= b <= 1023:
        return b
    return a if abs(raw0 - a) < abs(raw0 - b) else b


def _draw_raw_row(disp, y, label, value, tick=None, tick2=None):
    """One bar row: label, 4-digit value, 0..1023 bar, optional ticks."""
    disp.draw_str(display.FONT_5X7, 2, y + 5, label, 1)
    txt = str(value)
    disp.draw_str(display.FONT_5X7, max(12, 38 - disp.str_width(display.FONT_5X7, txt)),
                  y + 5, txt, 1)
    bx, bw, bh = 42, 84, 5
    disp.rect(bx, y, bw, bh, 1)
    span = bw - 2
    w = int(span * (value / 1023.0))
    if w > 0:
        disp.fill_rect(bx + 1, y + 1, w, bh - 2, 1)
    for tv in (tick, tick2):
        if tv is None:
            continue
        tx = bx + 1 + int(span * (tv / 1023.0))
        if bx <= tx <= bx + bw - 1:
            disp.vline(tx, y - 1, bh + 2, 1)


def _draw_pot_debug(disp):
    drv = _pot_driver()
    title = "P%02d ADC" % (_pot_dbg_sel + 1)
    disp.draw_str(display.FONT_5X7, 2, 8, title, 1)
    # Scan state on the right of the title: what the mux is actually doing.
    rtxt = _pot_dbg_label()
    disp.draw_str(display.FONT_5X7, 126 - disp.str_width(display.FONT_5X7, rtxt),
                  8, rtxt, 1)
    disp.hline(0, 10, 128, 1)
    if drv is None:
        disp.draw_str(display.FONT_5X7, 4, 30, "no pot board", 1)
        return

    row = drv.debug()[_pot_dbg_sel]
    _i, r0, r1, f0, f1, ang, perr = row
    exp = _expected_wiper1(r0)
    # Bars show the FILTERED values (what the angle is computed from); the raw
    # number is printed too so a filter-vs-raw difference is obvious.
    _draw_raw_row(disp, 13, "0", f0 if f0 else r0)
    _draw_raw_row(disp, 23, "1", f1 if f1 else r1,
                  tick=exp - 80, tick2=exp + 80)

    # Error of the actual second wiper against the expected one.
    err = r1 - exp
    if err > 511.5:
        err -= 1083.0
    elif err < -511.5:
        err += 1083.0
    sd0, sd1 = drv.settle_delta(_pot_dbg_sel) if hasattr(drv, "settle_delta") else (0, 0)
    settle = drv.mux_settle() if hasattr(drv, "mux_settle") else 0
    lines = [
        # Settle time lives here: the title row is already carrying the scan
        # mode, and this line had room.
        "exp %4d settle %dus" % (exp, settle),
        # d0/d1: how far the reading moved between two conversions 20us apart.
        # Near zero means the node is settled; tens of counts means it is not.
        "raw %4d/%4d d%+d/%+d" % (r0, r1, sd0, sd1),
        "pos %6.1f spi %s" % (ang, _baud_label(drv.spi_baud())
                              if hasattr(drv, "spi_baud") else "?"),
        "err %+5.0f rej %d" % (err, perr),
    ]
    if _POT_DBG_RATES[_pot_dbg_rate][1] is None:
        lines[-1] = "click=1 scan"
    y = 34
    for ln in lines:
        disp.draw_str(display.FONT_5X7, 2, y, disp.fit_text(display.FONT_5X7, ln, 124), 1)
        y += 8


def _apply_pot_dbg_rate():
    """Push the selected (mode, period) into the driver."""
    mode, period = _POT_DBG_RATES[_pot_dbg_rate]
    drv = _pot_driver()
    if drv is None:
        return
    if hasattr(drv, "set_single_pot"):
        drv.set_single_pot(_pot_dbg_sel if mode == "one" else None)
    if hasattr(drv, "set_scan_period"):
        drv.set_scan_period(period)
    return mode, period


def _set_pot_dbg_rate(idx):
    """Select a scan setting (index into _POT_DBG_RATES) and apply it."""
    global _pot_dbg_rate
    if idx < 0:
        idx = 0
    elif idx >= len(_POT_DBG_RATES):
        idx = len(_POT_DBG_RATES) - 1
    _pot_dbg_rate = idx
    return _apply_pot_dbg_rate()


def _sync_pot_dbg_rate():
    """Point the selector at whatever the driver is currently doing."""
    global _pot_dbg_rate
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "scan_period"):
        return
    cur = drv.scan_period()
    mode = "one" if getattr(drv, "single_pot", lambda: None)() is not None else "all"
    if cur is None:
        _pot_dbg_rate = len(_POT_DBG_RATES) - 1
        return
    for i, (m, p) in enumerate(_POT_DBG_RATES):
        if p == cur and m == mode:
            _pot_dbg_rate = i
            return


def _pot_dbg_label():
    mode, period = _POT_DBG_RATES[_pot_dbg_rate]
    if period is None:
        return "OFF"
    return ("1P %dms" % period) if mode == "one" else ("%dms" % period)


_POT_SETTLES = (0, 50, 100, 200, 500, 1000)


def set_pot_settle(us):
    """REPL: mux settle time in microseconds (bigger = more settling time)."""
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_mux_settle"):
        print("cynthia: no pot board with a settle control")
        return None
    us = drv.set_mux_settle(us)
    print("cynthia: mux settle = %d us" % us)
    return us


def pot_settle():
    drv = _pot_driver()
    return drv.mux_settle() if drv is not None and hasattr(drv, "mux_settle") else None


def set_pot_reverse(parity="odd"):
    """REPL: which pots have their rotation negated - "odd" (P2, P4, ...),
    "even" (P1, P3, ...) or "off".

    The pots on the back of the panel run the other way for the same physical
    turn. Which set that is, is a property of the panel, so being able to say
    "the other parity" matters: if "odd" is set and a back knob still moves a
    parameter the wrong way, the mirrored pots are the even ones.
    Persisted per board in daughterboard.json as `reverse_odd_pots`.
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_reverse_parity"):
        print("cynthia: no pot driver with a reversal control")
        return None
    p = drv.set_reverse_parity(parity)
    label = {None: "off", 0: "even (P1, P3, ..)", 1: "odd (P2, P4, ..)"}[p]
    try:
        toast("reverse %s" % label, 1200)
    except Exception:
        pass
    print("cynthia: reverse = %s" % label)
    return p


def set_pot_deadzone(counts):
    """REPL: how close to a wiper's end of travel it becomes unusable (counts,
    default DEADZONE_RAW=100).

    Each wiper's track is 340 of the 360 deg, so its ends are dead: it reads the
    rail, or worse reads plausibly while being wrong. Near an end the OTHER
    wiper always carries the angle, so raising this only decides how early the
    hand-over happens. Raise it if a range of angles is still rejected (a
    compressed wiper spoiling its partner's sample); it costs nothing but
    resolution at the ends.
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_deadzone_raw"):
        print("cynthia: no pot driver with a deadzone control")
        return None
    n = drv.set_deadzone_raw(counts)
    print("cynthia: pot deadzone_raw = %d counts" % n)
    return n


def set_led_max(v):
    """REPL: brightness ceiling for the per-pot LEDs, 0..1 (default 0.30).

    Sixteen SK6812s at full white are ~1A; the default keeps them at ~290mA
    (RGBW W-die ~96mA) because the strip shares a supply with the ADC and the
    DAC. Raise it only knowing that.
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_led_max"):
        print("cynthia: no pot driver with LED brightness control")
        return None
    got = drv.set_led_max(v)
    print("cynthia: pot LED max = %.2f" % got)
    return got


def set_led_mode(mode):
    """REPL: 'white' (level -> brightness, default), 'hue', or 'manual'."""
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_led_mode"):
        print("cynthia: no pot driver with LED control")
        return None
    drv.set_led_mode(mode)
    print("cynthia: pot LED mode = %s" % mode)
    return mode


def led_test(level=0.3, count=16):
    """REPL: freeze the strip at one static white brightness, updates stopped.

    This is the hardware/software split for "the LEDs flicker". In manual mode
    nothing rewrites the strip: no knob changes, no scans, no brightness passes.
    If the pattern is rock steady the LEDs and their wiring are fine and the
    flicker comes from our updates; if it still flickers, it is the data line,
    the 5V rail or the connector - which is what it usually is, since a 3.3V
    GPIO into a 5V SK6812 is below its 0.7*VDD input threshold.

    rt.set_led_mode("white") puts it back under normal control.
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_leds"):
        print("cynthia: no pot driver with LED control")
        return None
    if not getattr(drv, "_leds", None):
        # Say it plainly: this used to print a cheerful "16 pixels static" while
        # set_leds() returned early, so a strip that was never created looked
        # like a hardware fault.
        print("cynthia: NO LED STRIP - nothing is driving the data line"
              " (check leds.enabled in daughterboard.json and the leds setup"
              " warning printed at boot)")
        return 0
    # Same meaning as in normal use: the level is multiplied by the strip's
    # ceiling, so led_test(0.3) is exactly as bright as a parameter at 0.3.
    cap = drv.led_max() if hasattr(drv, "led_max") else 1.0
    level = max(0.0, min(1.0, float(level))) * cap
    w = int(level * 255.0 + 0.5)
    n = len(drv._leds)
    drv.set_leds([(w, w, w)] * n)
    print("cynthia: LED test - %d pixels static at %d/255; rt.set_led_mode('white')"
          " to resume" % (n, w))
    return n


def led_levels():
    """REPL: the 0..1 level each pot LED is showing (the parameter values)."""
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "led_levels"):
        return None
    return [round(v, 3) for v in drv.led_levels()]


def pot_timing():
    """REPL: the live pot timing knobs and what one sweep costs at them.

    The settle and the SPI clock are tunable at runtime, and both are applied
    to the hardware immediately - so a value left over from a scope session is
    easy to forget and changes how long everything takes.
    """
    drv = _pot_driver()
    if drv is None:
        print("cynthia: no pot driver loaded")
        return None
    settle = drv.mux_settle() if hasattr(drv, "mux_settle") else None
    baud = drv.spi_baud() if hasattr(drv, "spi_baud") else None
    per_us = drv.sweep_us() if hasattr(drv, "sweep_us") else None
    rate = drv.scan_period() if hasattr(drv, "scan_period") else None
    warn = ""
    if per_us is not None and rate is not None and per_us / 1000.0 > rate:
        warn = ("  <-- a sweep costs MORE than the scan period, so the poll can"
                " never idle: fix settle/spi first")
    rev = (drv.reverse_parity() if hasattr(drv, "reverse_parity") else None)
    print("cynthia: settle %sus, spi %s Hz, %.1f ms per sweep, scan every %s ms,"
          " reverse=%s%s"
          % (settle, baud, (per_us or 0) / 1000.0, rate, rev, warn))
    return (settle, baud, per_us, rate, rev)


def pot_step(steps=4):
    """REPL: does one counter pulse move the mux one address?

    The driver's whole address model rests on this. A working board reads
    ch0 = 8,7,6,5... and ch1 = 1,2,3,4... as k rises, because that is how the
    two muxes are wired. If the columns do not change with k, the address is not
    moving - dead CLK path, a latched mux needing a strobe, or a free-running
    counter - and nothing else the driver reports can be trusted.
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "step_probe"):
        print("cynthia: no pot driver with a step probe")
        return None
    rows = drv.step_probe(steps=steps)
    print("cynthia: k pulses -> (ch0, ch1)   expected ch0 8,7,6,5.. ch1 1,2,3,4..")
    for k, c0, c1 in rows:
        print("   k=%d   ch0=%4d  ch1=%4d" % (k, c0, c1))
    same0 = len(set(r[1] for r in rows)) == 1
    same1 = len(set(r[2] for r in rows)) == 1
    if same0 and same1:
        print("   !! neither channel changed as k rose: the address is NOT moving."
              " Both are reading the same mux position every time, which makes"
              " the sensor-to-index map meaningless.")
    else:
        print("   ok: the readings move with k, so pulses do step the address")
    return rows


def pot_bench(iters=20):
    """REPL: attribute a slow pot scan to one primitive (microseconds each).

    Bounded - each measurement gives up after 200ms. If a scan takes far longer
    than rt.pot_timing() predicts, this says which primitive is responsible:
    sleep_us() can round up to an RTOS tick, and the counter pulse sums 16
    sleeps per sweep, so that one rounding is multiplied 16x per sweep and again
    by every sweep the self-test runs.
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "bench"):
        print("cynthia: no pot driver with a bench")
        return None
    print("cynthia: pot primitive timing (microseconds each), streaming:")
    def _row(label, us, n):
        print("  %-14s %9.1f us   (%d iters)" % (label, us, n))

    rows = drv.bench(iters=iters, progress=_row)
    seen = {}
    for label, us, n in rows:
        seen[label] = us
    implied = 16 * (2 * seen.get("adc read", 0) + seen.get("counter pulse", 0))
    print("  -> a sweep costs %.1f ms by measurement, vs %.1f ms modelled"
          % (implied / 1000.0, drv.sweep_us() / 1000.0))
    # A primitive costing far more than its argument usually means the numbers
    # are being measured through the UI poll, which shares this one Python task
    # and can inflate them 200x+. Do not conclude anything about the hardware
    # until it is paused - that mistake cost a long afternoon.
    if implied > 4 * drv.sweep_us():
        print("  !! measured %.0f ms/sweep against a %.1f ms model: the UI poll"
              " shares this task (~14.8ms/frame at ~30Hz), so these numbers are"
              " inflated. Re-run with the poll paused:" % (implied / 1000.0,
                                                            drv.sweep_us() / 1000.0))
        print("     >>> rt._STOP_POLL = True; r = rt.pot_bench(); rt._STOP_POLL = False")
    for label, us, _n in rows:
        if label.startswith("sleep_us") and us > 5 * float(label[9:-1]):
            print("  !! %s costs %.0f us, far above its argument" % (label, us))
    return rows


def pot_selftest(sweeps=24, stress=40):
    """REPL: diagnose the pot path with nothing but the panel attached.

    LEAVE THE KNOBS ALONE while it runs - every comparison is against a
    reference capture, so a hand on a knob reads as a fault. Prints a report and
    returns it. Answers three questions in order:

      1. is the wrong value in the driver (values[] vs the raws it came from) or
         downstream of it?
      2. do untouched sweeps come back address-clean, and if not, do pots read a
         NEIGHBOUR's angle (address slip) or match nothing (sensing fault)?
      3. do the deliberate offset controls still trip the detector - i.e. can
         this board see a slip at all?

    Blocks for roughly 0.2 s (it is a diagnostic, not part of the poll).
    """
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "selftest"):
        print("cynthia: no pot driver with a self-test loaded")
        return None
    # Say how long it will block BEFORE it starts. A raw sweep is ~3ms at the
    # default 100us settle, but the settle and the SPI clock are both tunable at
    # runtime, and the settle dominates: 1000us settle + 100kHz SPI is ~50ms per
    # sweep, i.e. >1s of silence overall.
    settle = drv.mux_settle() if hasattr(drv, "mux_settle") else 100
    per_ms = drv.sweep_us() / 1000.0 if hasattr(drv, "sweep_us") else 3.0
    est_ms = per_ms * (sweeps + 8) + (stress * 17 * (settle + 10)) / 1000.0
    print("cynthia: pot self-test — %.1f ms/sweep modelled (settle %dus, spi %d"
          " Hz), so about %.2f s, and it is capped. Leave the knobs alone."
          " Ctrl-C stops it." % (per_ms, settle, drv.spi_baud(), est_ms / 1000.0))

    def _say(msg):
        print("cynthia:   .. %s" % msg)

    r = drv.selftest(sweeps=sweeps, stress=stress, progress=_say)
    if r.get("error"):
        print("cynthia: self-test REFUSED to run: %s" % r["error"])
        return r
    run_s, want_s, run_t, want_t = r.get("scaled", (0, 0, 0, 0))
    if (run_s, run_t) != (want_s, want_t):
        print("cynthia: scaled down to %d/%d sweeps and %d/%d stress rounds to"
              " stay inside the %d ms budget"
              % (run_s, want_s, run_t, want_t, r.get("budget_ms", 0)))
    baud, settle, verify, tol = r["scan"]
    print("cynthia: report — %d sweeps, stress %d, spi %d Hz, settle %dus,"
          " verify %s (tol %d counts)"
          % (r["sweeps"], r["stress"], baud, settle, verify, tol))
    print("  pot | raw0 raw1 | angle | rejected pairs")
    for row in r["pots"]:
        i, p0, p1, u0, u1, ang, perr = row[0], row[1], row[2], row[3], row[4], row[5], row[6]
        print("  P%02d | %4d %4d | %5.1f | %d" % (i + 1, p0, p1, ang, perr))
    if r["mismatched_values"]:
        print("  values[] disagree with their own raws -> SOFTWARE fault:")
        for pot, shown, fromraws in r["mismatched_values"]:
            print("     P%02d shows %.1f deg but its raw pair says %.1f"
                  % (pot, shown, fromraws))
    else:
        print("  values[] match the raws they came from (driver bookkeeping OK)")
    if r.get("unreadable_pots"):
        print("  POTS WITH NO VALID PAIR IN ANY SWEEP: %s  (their two wipers"
              " disagree by 140-175 deg, i.e. the channels are reading"
              " different sensors - a pot/channel fault, not an address slip;"
              " they are excluded from the census below)"
              % ", ".join("P%02d" % p for p in r["unreadable_pots"]))
    for k, c0, c1 in r.get("steps", ()):
        print("  step probe k=%d -> ch0=%4d ch1=%4d" % (k, c0, c1))
    if r.get("aliases"):
        print("  pots currently at the same angle (compare with what is shown): %s"
              % ", ".join("P%02d=P%02d" % a for a in r["aliases"]))
    if r.get("measured_us"):
        print("  timing: measured %d us/sweep vs %d us modelled%s"
              % (r["measured_us"], r.get("modelled_us", 0),
                 "  <-- the port is far slower than its arguments suggest"
                 if r["measured_us"] > 3 * max(1, r.get("modelled_us", 1))
                 else ""))
    agree, need = r["reference_agreement"]
    if agree < need:
        print("  reference agreement %d/%d — the board did NOT agree with itself"
              " on %d of %d captures, which is itself slippage evidence. The"
              " census below is labelled against the majority capture."
              % (agree, need, need - agree, need))
    else:
        print("  reference agreement %d/%d (the board agrees with itself)"
              % (agree, need))
    print("  untouched sweeps: %d/%d clean" % (r["clean"], r["sweeps"]))
    for k, n in r["classes"].items():
        print("     %d sweep(s) with prev/next/other = %s" % (n, k))
    for ex in r["examples"]:
        print("     example: prev=%d next=%d other=%d  %s"
              % (ex["prev"], ex["next"], ex["other"], ex["pots"]))
    c1, cp, st = r["ctrl_plus1"], r["ctrl_parked15"], r["stress_after"]
    print("  controls (a slip MUST trip these): +1 offset prev/next/other ="
          " %d/%d/%d | parked-15 %d/%d/%d | after stress %d/%d/%d"
          % (c1["prev"], c1["next"], c1["other"],
             cp["prev"], cp["next"], cp["other"],
             st["prev"], st["next"], st["other"]))
    print("  retries %d, fallbacks %d, pair errors %s"
          % (r["retries"], r["fallbacks"], r["pair_errors"]))
    # verdict
    if r["sweeps"] < 1 and r["stress"] < 1:
        verdict = ("INCOMPLETE: ran with sweeps=%d stress=%d - too little to"
                   " conclude anything" % (r["sweeps"], r["stress"]))
    elif r["mismatched_values"]:
        verdict = "SOFTWARE: values[] and the measurement have diverged"
    elif c1["same"] == len(r["pots"]):
        verdict = "INCONCLUSIVE: the +1 control did not trip the classifier"
    elif r["clean"] == r["sweeps"]:
        verdict = ("counter path clean while idle - the anomaly is NOT an address"
                   " slip; look at the sensing/compute path or the consumer")
    else:
        verdict = ("sweeps are being corrupted while idle: pots reading a"
                   " NEIGHBOUR = address slip, 'other' only = sensing fault")
    print("  verdict: %s" % verdict)
    return r


_POT_BAUDS = (1000000, 500000, 250000, 100000)


def _baud_label(b):
    return ("%dk" % (b // 1000)) if b < 1000000 else "1M"


def set_pot_spi_baud(baud):
    """REPL: SPI clock in Hz (the MCP3002 samples for 1.5 clock periods)."""
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_spi_baud"):
        print("cynthia: no pot board with a baud control")
        return None
    baud = drv.set_spi_baud(baud)
    print("cynthia: spi baud = %d Hz (sample window %.2fus)"
          % (baud, 1500000.0 / baud))
    return baud


def _cycle_pot_baud():
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_spi_baud"):
        return
    try:
        i = _POT_BAUDS.index(drv.spi_baud())
    except (ValueError, AttributeError):
        i = 0
    nxt = _POT_BAUDS[(i + 1) % len(_POT_BAUDS)]
    drv.set_spi_baud(nxt)
    toast("spi %s (%.1fus)" % (_baud_label(nxt), 1500000.0 / nxt), 900)


def _cycle_pot_settle():
    """Step the mux settle time and say so (no room for it on the screen)."""
    drv = _pot_driver()
    if drv is None or not hasattr(drv, "set_mux_settle"):
        return
    cur = drv.mux_settle()
    try:
        i = _POT_SETTLES.index(cur)
    except ValueError:
        i = 2
    nxt = _POT_SETTLES[(i + 1) % len(_POT_SETTLES)]
    drv.set_mux_settle(nxt)
    toast("settle %dus" % nxt, 900)


def set_pot_scan_rate(ms, single=None):
    """REPL: scan every `ms` ms, or None to stop. `single` picks the pot to
    poll exclusively (None = every address)."""
    global _pot_dbg_sel
    if single is not None:
        _pot_dbg_sel = max(0, min(15, int(single)))
    mode = "all" if single is None else "one"
    if ms is None:
        return _set_pot_dbg_rate(len(_POT_DBG_RATES) - 1)
    for i, (m, p) in enumerate(_POT_DBG_RATES):
        if p == int(ms) and m == mode:
            return _set_pot_dbg_rate(i)
    print("cynthia: (ms, single) must match one of", _POT_DBG_RATES)
    return None


def pot_scan_rate():
    drv = _pot_driver()
    return drv.scan_period() if drv is not None else None


def _handle_joystick_pot_debug(jx, jy):
    global _pot_dbg_sel
    now = time.ticks_ms()
    dx = _joy_axis(0, jx, now)
    if dx:
        _set_pot_dbg_rate(_pot_dbg_rate + dx)
        _draw_ui(force=True)
        return
    d = _joy_axis(1, jy, now)
    if d:
        new = _pot_dbg_sel - d
        if new < 0:
            new = 0
        elif new > 15:
            new = 15
        if new != _pot_dbg_sel:
            _pot_dbg_sel = new
            if _POT_DBG_RATES[_pot_dbg_rate][0] == "one":
                _apply_pot_dbg_rate()
            _draw_ui(force=True)


def open_pots(edit=False):
    global _pots_active, _pots_edit
    _pots_active = True
    _pots_edit = edit
    _joy_reset()
    _draw_ui(force=True)


def close_pots():
    global _pots_active, _pots_edit
    if _pots_edit:
        if not _save_knob_map():
            toast(t("cal_save_failed"))
        # Reassigning pots changes which parameter each virtual position points
        # at, so re-seed from the new targets (no snap on the next turn).
        _seed_pot_positions()
    _pots_active = False
    _pots_edit = False
    _joy_reset()
    _draw_ui(force=True)


def _param_name(ch):
    """Display name of engine parameter channel `ch`."""
    if _engine is not None and hasattr(_engine, "pot_name"):
        try:
            n = _engine.pot_name(ch)
            if n:
                return n
        except Exception:
            pass
    k = _POT_NAME_KEYS[ch] if ch < len(_POT_NAME_KEYS) else None
    return t(k) if k else "Ch%d" % (ch + 1)


def _draw_pots_edit(disp):
    top = max(0, min(_pots_sel - 2, 16 - panels.ROWS))
    panels.title(disp, t("knob_map"), "%d/16" % (_pots_sel + 1))
    for i in range(top, top + panels.ROWS):
        panels.row(disp, i - top, i == _pots_sel, "K%02d" % (i + 1), _param_name(_knob_map[i]))
    panels.scroll(disp, top, 16)
    panels.hint(disp, t("map_hint"))


def _move_pot(delta):
    global _pots_sel
    _pots_sel = max(0, min(15, _pots_sel + delta))
    mark_dirty()


def _assign_pot(delta):
    _knob_map[_pots_sel] = (_knob_map[_pots_sel] + delta) % 16
    mark_dirty()


def _handle_joystick_pots(jx, jy):
    dx, dy = _nav_steps(jx, jy, time.ticks_ms())
    if dy:
        _move_pot(-dy)
    elif dx:
        _assign_pot(dx)


def is_pots_active():
    return _pots_active


def _draw_pots_ui(disp):
    panels.title(disp, _name_label or _name or "CYNTHIA", t("pots"))

    kn = surface.knobs()
    n = min(16, len(kn))
    # Two columns of 8 rows, 6px each: y = 14..62; crisp divider at x=63.
    disp.vline(63, 12, 51, 1)
    for i in range(n):
        col = i // 8
        row = i % 8
        x = col * 65
        y = 14 + row * 6
        target = _knob_map[i] if i < len(_knob_map) else i
        name = _param_name(target)
        armed = (i < len(_pot_armed) and _pot_armed[i]) or _rel_pots
        shown = _pot_pos[i] if _rel_pots and i < len(_pot_pos) else kn[i]
        label = disp.fit_text(display.FONT_4X6, name, 34)
        disp.draw_str(display.FONT_4X6, x + 1, y + 5, label, 1)
        disc = None
        if _engine is not None and hasattr(_engine, "pot_display"):
            try:
                disc = _engine.pot_display(target, shown)
            except Exception:
                disc = None
        bx, bw = x + 37, 24
        if disc is not None:
            d_label, _step_idx, _num_steps = disc
            d_txt = disp.fit_text(display.FONT_4X6, str(d_label), bw)
            dw = disp.str_width(display.FONT_4X6, d_txt)
            disp.draw_str(display.FONT_4X6, bx + max(0, (bw - dw) // 2), y + 5, d_txt, 1)
        else:
            disp.rect(bx, y, bw, 5, 1)
            w = int((bw - 2) * max(0.0, min(1.0, shown)))
            if w > 0:
                disp.fill_rect(bx + 1, y + 1, w, 3, 1)
            if not armed:
                disp.pixel(bx + bw - 2, y + 1, 1)
                disp.pixel(bx + bw - 3, y + 2, 1)
# --- Patch save/load UI helpers ---

_patch_list_active = False
_patch_list_cursor = 0
_bank_positions = [0, 0]
_user_slot = None
_patch_list_user = False       # False = ROM patches, True = user patches
_patch_list_items = []          # [(idx, name), ...]
_save_menu_active = False
_save_menu_save_selected = True  # True = Save highlighted, False = Cancel


def _open_save_menu():
    """C++ System.cpp: long-press button 2 in PATCH_NAV_NORMAL enters NAV_SAVE."""
    global _save_menu_active, _save_menu_save_selected
    _save_menu_active = True
    _joy_reset()
    _save_menu_save_selected = True   # C++ defaults to Save selected
    _draw_ui(force=True)


def _close_save_menu():
    global _save_menu_active
    _save_menu_active = False
    _joy_reset()
    _draw_ui(force=True)


def _toggle_patch_list():
    global _patch_list_active, _patch_list_user, _patch_list_items, _patch_list_cursor
    _patch_list_active = not _patch_list_active
    if _patch_list_active:
        p = _provider()
        _bank_positions[0] = p.current() if hasattr(p, "current") else 0
        _bank_positions[1] = 0
        _patch_list_user = _user_slot is not None
        _rebuild_patch_list()
        if _patch_list_user:
            for i, item in enumerate(_patch_list_items):
                if item[0] == _user_slot:
                    _patch_list_cursor = i
                    break
    else:
        _patch_list_items = []
    _joy_reset()
    _draw_ui(force=True)


def _rebuild_patch_list():
    global _patch_list_items, _patch_list_cursor
    if _patch_list_user:
        _patch_list_items = list_user_patches(_name) if _name else []
    else:
        p = _provider()
        _patch_list_items = [(i, p.name(i)) for i in range(p.count())] if hasattr(p, "count") else []
    _patch_list_cursor = max(0, min(_bank_positions[_patch_list_user], len(_patch_list_items) - 1))


def _switch_bank(user):
    global _patch_list_user
    if user != _patch_list_user:
        _bank_positions[_patch_list_user] = _patch_list_cursor
        _patch_list_user = user
        _rebuild_patch_list()
        mark_dirty()


def _patch_move(delta):
    global _patch_list_cursor
    new = max(0, min(len(_patch_list_items) - 1, _patch_list_cursor + delta))
    if new != _patch_list_cursor:
        _patch_list_cursor = new
        mark_dirty()


def _do_save_current_patch():
    """Save the current instrument patch as a new user patch slot."""
    if _engine is None or _name is None:
        return None
    global _user_slot
    # Count is not a free slot if a patch was deleted. Don't overwrite a later
    # slot, even if its JSON isn't readable enough to appear in the browser.
    import os
    try:
        files = os.listdir(_patches_dir(_name))
    except OSError:
        files = ()
    idx = 0
    for name in files:
        if name.endswith(".json"):
            try:
                idx = max(idx, int(name[:-5]) + 1)
            except ValueError:
                continue
    state = _engine.save_patch_state()
    pname = _engine.get_patch_name() if hasattr(_engine, "get_patch_name") else "Patch %d" % idx
    if save_patch(_name, idx, pname, state):
        print("cynthia: patch saved as %s/%d.json (%s)" % (_name, idx, pname))
        _user_slot = idx
        toast("%s  %03d" % (t("saved"), idx + 1), 800)
        return idx
    print("cynthia: save failed")
    return None


def _draw_save_menu_ui(disp):
    """Draw SAVE PATCH dialog with inverted title bar and crisp Save/Cancel buttons."""
    title = t("save_patch")
    disp.fill_rect(0, 0, 128, 10, 1)
    title_w = disp.str_width(display.FONT_5X7, title)
    disp.draw_str(display.FONT_5X7, max(2, (128 - title_w) // 2), 8, title, 0)

    cur = _engine.get_patch_name() if _engine and hasattr(_engine, "get_patch_name") else "---"
    line = disp.fit_text(display.FONT_5X7, str(cur), 120)
    lw = disp.str_width(display.FONT_5X7, line)
    disp.draw_str(display.FONT_5X7, max(2, (128 - lw) // 2), 26, line, 1)

    panels.hint(disp, t("save_hint"))
    btn_y, btn_w, btn_h = 35, 52, 16
    btn_gap = (128 - 2 * btn_w) // 3

    save_lbl = disp.fit_text(display.FONT_5X7, t("save"), btn_w - 4)
    save_x = btn_gap
    save_tx = save_x + (btn_w - disp.str_width(display.FONT_5X7, save_lbl)) // 2
    if _save_menu_save_selected:
        disp.fill_rect(save_x, btn_y, btn_w, btn_h, 1)
        disp.draw_str(display.FONT_5X7, save_tx, btn_y + 11, save_lbl, 0)
    else:
        disp.rect(save_x, btn_y, btn_w, btn_h, 1)
        disp.draw_str(display.FONT_5X7, save_tx, btn_y + 11, save_lbl, 1)

    cancel_lbl = disp.fit_text(display.FONT_5X7, t("cancel"), btn_w - 4)
    cancel_x = 2 * btn_gap + btn_w
    cancel_tx = cancel_x + (btn_w - disp.str_width(display.FONT_5X7, cancel_lbl)) // 2
    if not _save_menu_save_selected:
        disp.fill_rect(cancel_x, btn_y, btn_w, btn_h, 1)
        disp.draw_str(display.FONT_5X7, cancel_tx, btn_y + 11, cancel_lbl, 0)
    else:
        disp.rect(cancel_x, btn_y, btn_w, btn_h, 1)
        disp.draw_str(display.FONT_5X7, cancel_tx, btn_y + 11, cancel_lbl, 1)

def _handle_joystick_save_menu(jx, jy):
    """LEFT selects Save, RIGHT selects Cancel (edge-triggered)."""
    global _save_menu_save_selected
    now = time.ticks_ms()
    dx = _joy_axis(0, jx, now, repeat_ms=0)
    if dx < 0 and not _save_menu_save_selected:
        _save_menu_save_selected = True
        _draw_ui(force=True)
    elif dx > 0 and _save_menu_save_selected:
        _save_menu_save_selected = False
        _draw_ui(force=True)


def _select_current_patch_list_item():
    global _user_slot
    if not _patch_list_items:
        return False
    idx, name = _patch_list_items[_patch_list_cursor]
    if _patch_list_user:
        data = load_patch(_name, idx)
        if not data or "state" not in data or not hasattr(_engine, "load_patch_state"):
            toast(t("load_failed"))
            return False
        _engine.load_patch_state(data["state"])
        _arm_pot_pickup()
        _user_slot = idx
        _push_led_levels()
    else:
        set_patch(idx)
    return True


def _draw_patch_list_ui(disp):
    for tab, key in enumerate(("default", "user")):
        x = tab * 64
        active = tab == _patch_list_user
        if active:
            disp.fill_rect(x, 0, 64, 10, 1)
        txt = t(key)
        tx = x + (64 - disp.str_width(display.FONT_5X7, txt)) // 2
        disp.draw_str(display.FONT_5X7, tx, 8, txt, 0 if active else 1)
    count = len(_patch_list_items)
    if not count:
        txt = t("no_patches" if _patch_list_user else "empty")
        x = (128 - disp.str_width(display.FONT_5X7, txt)) // 2
        disp.draw_str(display.FONT_5X7, x, 34, txt, 1)
    else:
        top = max(0, min(_patch_list_cursor - 2, count - panels.ROWS))
        for i in range(top, min(count, top + panels.ROWS)):
            idx, name = _patch_list_items[i]
            panels.row(disp, i - top, i == _patch_list_cursor, name, number="%03d" % (idx + 1))
        panels.scroll(disp, top, count)
    panels.hint(disp, t("patch_hint"))


def mark_dirty():
    """Request a repaint on the next poll. Call whenever state the UI shows has
    changed (instrument, patch, menu movement, a knob whose value is on screen,
    octave, mode). Cheap and idempotent."""
    global _dirty
    _dirty = True


def _draw_ui(force=False):
    """Repaint if something changed (or `force`). Returns True if it painted."""
    global _dirty, _last_paint_ms
    if not force and not _dirty:
        return False
    _dirty = False
    _last_paint_ms = time.ticks_ms()
    disp = surface.display()
    if disp is None:
        return
    disp.fill(0)

    # Full-panel screens draw their own inverted title/tab bar at y=0..10 so
    # they never stack a redundant double header above the list.
    if _quick_active:
        panels.launcher(disp, _name_label or _name or "CYNTHIA", _quick_sel,
                        _quick_enabled, _stepseq.playing, _looper.playing, _looper.length)
    elif _menu_active:
        if _menu_style() == "list":
            _draw_menu_list(disp)
        else:
            pages = _menu_page_count()
            panels.title(disp, t("instruments"), "%d/%d" % (_menu_page + 1, pages) if pages > 1 else "")
            disp.draw_instrument_grid(_menu_page_labels(), _menu_row, _menu_col)
            disp.draw_app_bar(t("settings"), selected=(_menu_row == SETTINGS_ROW))
    elif _pots_debug:
        _draw_pot_debug(disp)
    elif _confirm_clear:
        question = t("clear_track") % (_looper.track + 1) if _looper.active else t("clear_steps")
        panels.title(disp, t("looper" if _looper.active else "sequencer"))
        x = (128 - disp.str_width(display.FONT_5X7, question)) // 2
        disp.draw_str(display.FONT_5X7, x, 35, question, 1)
        panels.hint(disp, t("confirm_clear"))
    elif _seq_active or _looper.active:
        if _looper.active:
            _looper.draw(disp, _menu_knob_last if time.ticks_diff(_menu_knob_until, _last_paint_ms) > 0 else -1)
        else:
            _stepseq.draw_ui(disp)
    elif _local_active:
        _draw_local_ui(disp)
    elif _settings_active:
        _draw_settings_ui(disp)
    elif _save_menu_active:
        _draw_save_menu_ui(disp)
    elif _patch_list_active:
        _draw_patch_list_ui(disp)
    elif _pots_active:
        if _pots_edit:
            _draw_pots_edit(disp)
        else:
            _draw_pots_ui(disp)
    elif _engine is None and _sketch_mod is not None and not _toast_active() and not _gestures.active():
        # Third-party sketches can own the OLED instead of supplying draw_ui.
        return False
    else:
        _draw_play(disp)
    if not _confirm_clear and _toast_active():
        _draw_toast(disp)
    disp.show()
    return True


def _draw_play(disp):
    # Prefer the instrument's friendly name from meta.json ("Juno-106") over the
    # folder slug ("juno") — the REPL menu already shows the friendly one, so the
    # screen and the console disagreed. Fitted so a long name cannot overrun the
    # header.
    _lbl = _name_label or _name or "CYNTHIA"
    inst_title = _lbl.upper()
    # Same 54px budget as draw_header: the band is shared with the param name
    # and the percentage, so a long name would run through both.
    inst_title = disp.fit_text(display.FONT_RESOLEDBOLD, inst_title, 54)
    global _last_joy

    # Check if we should show a knob-change overlay (500ms persist).
    global _last_knob_ch, _last_knob_time
    import time as _time
    show_overlay = (_last_knob_ch >= 0 and _time.ticks_diff(_time.ticks_ms(), _last_knob_time) < 500)

    if show_overlay:
        # Clean knob overlay: left = param name (clipped so it never hits right value),
        # right = value (percentage or discrete label), bottom = 2px progress/step bar.
        if _engine is not None and hasattr(_engine, "pot_name"):
            _pname = _engine.pot_name(_last_knob_ch)
        elif 0 <= _last_knob_ch < len(_POT_NAME_KEYS):
            _pname = t(_POT_NAME_KEYS[_last_knob_ch])
        else:
            _pname = "Ch %d" % _last_knob_ch
        val = None
        if _engine is not None and _last_knob_ch >= 0 and hasattr(_engine, "get_pot"):
            try:
                val = _engine.get_pot(_last_knob_ch)
            except Exception:
                val = None
        if val is None and 0 <= _last_knob_src < len(_pot_pos):
            val = _pot_pos[_last_knob_src]
        disc = None
        if _engine is not None and _last_knob_ch >= 0 and hasattr(_engine, "pot_display"):
            try:
                disc = _engine.pot_display(_last_knob_ch, val)
            except Exception:
                disc = None
        disp.hline(0, 10, display.WIDTH, 1)
        if disc is not None:
            d_label, step_idx, num_steps = disc
            r_txt = str(d_label)
            r_w = disp.str_width(display.FONT_5X7, r_txt)
            disp.draw_str(display.FONT_5X7, max(76, 126 - r_w), 7, r_txt, 1)
            p_txt = disp.fit_text(display.FONT_5X7, _pname, max(40, 122 - r_w))
            disp.draw_str(display.FONT_5X7, 2, 7, p_txt, 1)
            if num_steps and num_steps > 0:
                gap = 1 if num_steps > 10 else 2
                seg_w = max(2, (126 - gap * (num_steps - 1)) // num_steps)
                for s_i in range(num_steps):
                    sx = 1 + s_i * (seg_w + gap)
                    if sx >= 127:
                        break
                    if s_i <= step_idx:
                        disp.fill_rect(sx, 9, seg_w, 1, 1)
            elif val is not None:
                bw = int(126 * max(0.0, min(1.0, val)))
                if bw > 0:
                    disp.fill_rect(1, 9, bw, 1, 1)
        elif val is not None:
            if val < 0.0:
                val = 0.0
            elif val > 1.0:
                val = 1.0
            v_txt = "%d%%" % int(round(val * 100))
            v_w = disp.str_width(display.FONT_5X7, v_txt)
            disp.draw_str(display.FONT_5X7, max(92, 126 - v_w), 7, v_txt, 1)
            p_txt = disp.fit_text(display.FONT_5X7, _pname, max(40, 122 - v_w))
            disp.draw_str(display.FONT_5X7, 2, 7, p_txt, 1)
            bw = int(126 * val)
            if bw > 0:
                disp.fill_rect(1, 9, bw, 1, 1)
        else:
            p_txt = disp.fit_text(display.FONT_5X7, _pname, 124)
            disp.draw_str(display.FONT_5X7, 2, 7, p_txt, 1)
    else:
        # Normal header: battery voltage, not joystick
        batt_v = None
        if hasattr(tulip, "cynthia_battery_voltage"):
            batt_v = tulip.cynthia_battery_voltage()
        disp.draw_header(octave=midi.octave_shift(), inst_name=inst_title,
                         battery_v=batt_v)
        if _ble_connected:
            # Bluetooth rune in the gap between the centered title and voltage.
            disp.vline(94, 0, 9, 1)
            disp.line(94, 0, 96, 2, 1)
            disp.line(96, 2, 92, 6, 1)
            disp.line(92, 2, 96, 6, 1)
            disp.line(96, 6, 94, 8, 1)

    _g = _gestures.active()
    if _g is not None:
        _label = _g.label() if callable(_g.label) else (_g.label or _g.name)
        disp.fill(0)
        tw = disp.str_width(display.FONT_5X7, _label)
        disp.draw_str(display.FONT_5X7, max(0, (128 - tw) // 2), 24, _label, 1)
        disp.rect(14, 34, 100, 10, 1)
        w = int(96 * _g.progress())
        if w > 0:
            disp.fill_rect(16, 36, w, 6, 1)
        return
    if _engine is None or not hasattr(_engine, "draw_ui"):
        panels.hint(disp, t("open_hint"))
        return

    # Engine UI below the header (y_offset=10 matches the C++ drawUI(10))
    try:
        _engine.draw_ui(disp, 10)
    except Exception as e:
        print("cynthia: draw_ui failed:", e)

# --- Joystick calibration with display UI ---

_STOP_POLL = False  # Prevent _poll from running during calibration
# Hold-to-calibrate chord: Octave- + Octave+ together for this long. Stored as
# the ticks_ms() when the chord was first seen, or None when not held.
CALIBRATE_CHORD_MS = 5000

# Polls a boot must survive before it counts as stable (see _poll). At ~30Hz that
# is roughly 5 seconds — the same order as the 5s task watchdog timeout, so a
# hang-every-time sketch never reaches it.
_STABLE_POLLS = 150
_stable_after = None

def _calib_screen(disp, title, line1="", line2="", progress=None):
    """One calibration screen: inverted title bar + centered prompt + progress."""
    if disp is None:
        return
    disp.fill(0)
    disp.fill_rect(0, 0, 128, 10, 1)
    tt = disp.fit_text(display.FONT_5X7, title, 122)
    tw = disp.str_width(display.FONT_5X7, tt)
    disp.draw_str(display.FONT_5X7, max(2, (128 - tw) // 2), 8, tt, 0)
    if line1:
        l1 = disp.fit_text(display.FONT_5X7, line1, 122)
        w1 = disp.str_width(display.FONT_5X7, l1)
        disp.draw_str(display.FONT_5X7, max(2, (128 - w1) // 2), 28, l1, 1)
    if progress is not None:
        disp.rect(6, 40, 116, 10, 1)
        w = int(112 * max(0.0, min(1.0, progress)))
        if w > 0:
            disp.fill_rect(8, 42, w, 6, 1)
    elif line2:
        l2 = disp.fit_text(display.FONT_5X7, line2, 122)
        w2 = disp.str_width(display.FONT_5X7, l2)
        disp.draw_str(display.FONT_5X7, max(2, (128 - w2) // 2), 46, l2, 1)
    disp.show()

def _calib_center(disp, seconds=1.5):
    """Sample the at-rest center. Returns (cx, cy) or None if no samples."""
    xs = []
    ys = []
    n = 60
    dt = int(seconds * 1000 / n)
    for i in range(n):
        if i % 5 == 0:
            _calib_screen(disp, t("calibrate"), t("cal_hold_still"),
                          progress=i / float(n))
        joy = surface._raw_joystick()
        if joy:
            x, y, _b = joy
            # 0.0/1.0 means the ADC railed: the stick is being pushed, not at
            # rest. Including those would bias the center outward.
            if 0.001 < x < 0.999 and 0.001 < y < 0.999:
                xs.append(x)
                ys.append(y)
        time.sleep_ms(dt)
    if not xs:
        return None
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _calib_range(disp, cx, cy, seconds=5.0):
    """Sample the full travel while the user sweeps the stick. Returns dict."""
    xs = []
    ys = []
    n = 100
    dt = int(seconds * 1000 / n)
    for i in range(n):
        if i % 5 == 0:
            _calib_screen(disp, t("calibrate"), t("cal_sweep"),
                          progress=i / float(n))
        joy = surface._raw_joystick()
        if joy:
            x, y, _b = joy
            if 0.001 < x < 0.999 and 0.001 < y < 0.999:
                xs.append(x)
                ys.append(y)
        time.sleep_ms(dt)
    lo_x = min(xs) if xs else cx - 0.1
    hi_x = max(xs) if xs else cx + 0.1
    lo_y = min(ys) if ys else cy - 0.1
    hi_y = max(ys) if ys else cy + 0.1
    # Reject a "sweep" that never actually moved: saving it would claim the
    # stick has no travel and the menu/param controls would feel dead. Fall
    # back to a sane default span around the measured center instead.
    if hi_x - lo_x < 0.15:
        lo_x, hi_x = max(0.0, cx - 0.3), min(1.0, cx + 0.3)
    if hi_y - lo_y < 0.15:
        lo_y, hi_y = max(0.0, cy - 0.3), min(1.0, cy + 0.3)
    return {"cx": cx, "cy": cy,
            "min_x": lo_x, "max_x": hi_x,
            "min_y": lo_y, "max_y": hi_y}


def calibrate_ui():
    """Guided joystick calibration, reachable from the settings app or by
    holding Octave- and Octave+ together for 5s.

    Runs on the UI task with the poll stopped, so it draws its own screens.
    Every exit path re-arms the watchdog and repaints, because a calibration
    that dies half way must not leave the board without a liveness signal.
    """
    global _STOP_POLL
    if _STOP_POLL:
        # Already calibrating (e.g. the chord fired twice); do not nest.
        return
    _STOP_POLL = True
    _disarm_watchdog()
    disp = surface.display()
    try:
        print("cynthia: joystick calibration — hold the stick still")
        _calib_screen(disp, t("calibrate"), t("cal_hold_still"), t("cal_start_hint"))
        time.sleep_ms(1200)

        c = _calib_center(disp)
        if c is None:
            _calib_screen(disp, t("calibrate"), t("cal_failed"), t("cal_retry"))
            print("cynthia: calibration failed — no valid samples")
            time.sleep_ms(1800)
            return
        cx, cy = c
        print("cynthia: center cx=%.3f cy=%.3f" % (cx, cy))

        cal = _calib_range(disp, cx, cy)
        if not surface.save_joystick_cal(cal):
            _calib_screen(disp, t("calibrate"), t("cal_save_failed"))
            print("cynthia: calibration could not be saved")
            time.sleep_ms(1800)
            return
        print("cynthia: calibration saved cx=%.3f cy=%.3f x=[%.3f..%.3f] y=[%.3f..%.3f]"
              % (cal["cx"], cal["cy"], cal["min_x"], cal["max_x"],
                 cal["min_y"], cal["max_y"]))

        # Verification: live readout so the user can see the result instead of
        # taking it on faith. Exits on a short press or after 6s.
        _calib_screen(disp, t("calibrate"), t("cal_test"), "")
        end = time.ticks_add(time.ticks_ms(), 6000)
        while time.ticks_diff(end, time.ticks_ms()) > 0:
            joy = surface.joystick()
            if joy is not None:
                jx, jy, jb = joy
                # Draw the calibrated position as a dot in a box.
                disp.fill(0)
                tw = disp.str_width(display.FONT_5X7, t("cal_test"))
                disp.draw_str(display.FONT_5X7, max(0, (128 - tw) // 2), 12,
                              t("cal_test"), 1)
                disp.hline(0, 16, 128, 1)
                disp.rect(24, 22, 80, 40, 1)
                px = 24 + int(jx * 78)
                py = 22 + int((1.0 - jy) * 38)
                disp.fill_rect(px - 1, py - 1, 3, 3, 1)
                disp.show()
            if hasattr(tulip, "cynthia_button_event"):
                ev = tulip.cynthia_button_event()
                if ev and ev[0] == 4:
                    break
            time.sleep_ms(30)
    finally:
        # Restore regardless of how we left: a stuck _STOP_POLL freezes the
        # whole UI (no poll = no knobs, no buttons, no watchdog feed).
        _STOP_POLL = False
        _arm_watchdog()
        mark_dirty()
        _draw_ui(force=True)


# --- Per-instrument editor -------------------------------------------------
_local_active = False
_local_row = 0
_local_count = 0
_operator_row = -1

# Physical pot -> engine parameter channel. Identity by default; persisted per
# instrument in state.json so an assignment survives a reboot and does not
# follow you to another instrument.
_knob_map = list(range(16))


def _inst_state_path():
    return "/user/instruments/%s/state.json" % _name if _name else None


def _load_knob_map():
    """Reset instrument-scoped cursors and restore the physical knob routing."""
    global _knob_map, _local_row, _user_slot, _pots_sel
    _local_row = _pots_sel = 0
    _user_slot = None
    _knob_map = list(range(16))
    path = _inst_state_path()
    if not path:
        return
    try:
        import json
        with open(path) as f:
            data = json.load(f)
        m = data.get("knobs") if isinstance(data, dict) else None
        if isinstance(m, list) and len(m) == 16:
            ok = True
            for v in m:
                if not isinstance(v, int) or v < 0 or v > 15:
                    ok = False
                    break
            if ok:
                _knob_map = m
    except (OSError, ValueError):
        pass


def _save_knob_map():
    """Persist the pot routing, preserving any other per-instrument state."""
    path = _inst_state_path()
    if not path:
        return False
    import json
    data = {}
    try:
        with open(path) as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    data["knobs"] = _knob_map
    try:
        with open(path, "w") as f:
            json.dump(data, f)
        return True
    except OSError:
        return False


def open_local_settings():
    global _local_active, _local_count, _local_row, _operator_row
    rows = _engine.local_settings_rows() if hasattr(_engine, "local_settings_rows") else ()
    if not rows:
        _open_quick()
        return
    _local_count = len(rows)
    _local_row = min(_local_row, _local_count - 1)
    _operator_row = -1
    for i, row in enumerate(rows):
        if row[0] == "dx_op_sel":
            _operator_row = i
            break
    _local_active = True
    _joy_reset()
    _draw_ui(force=True)


def close_local_settings():
    global _local_active
    _local_active = False
    _joy_reset()
    _draw_ui(force=True)


def is_local_settings_active():
    return _local_active


def _draw_local_ui(disp):
    rows = _engine.local_settings_rows()
    top = _page_top(_local_row)
    name = _name_label or _name or "CYNTHIA"
    if _operator_row >= 0:
        name = "K15: " + rows[_operator_row][2]
    panels.page(disp, name, top, len(rows))
    for ri in range(top, min(len(rows), top + panels.ROWS)):
        key, label, value = rows[ri]
        panels.row(disp, ri - top, ri == _local_row, label,
                   str(value) if value is not None else "", str(ri - top + 1))


def _local_step_row(row_idx, delta):
    rows = _engine.local_settings_rows()
    key = rows[row_idx][0]
    step = 1 if delta > 0 else -1
    for _ in range(min(abs(delta), 8)):
        if not _engine.local_settings_step(key, step):
            return
    if _rel_pots:
        _seed_pot_positions()
    _push_led_levels()
    mark_dirty()


# --- MIDI looper ------------------------------------------------------------
def open_looper():
    global _local_active
    _local_active = False
    _looper.active = True
    _looper.live = current_patch_name() or _name or "MIDI"
    _looper.refresh()
    _joy_reset()
    _push_led_levels()
    _draw_ui(force=True)


def _handle_loop_button(idx, kind):
    short = kind == "short_press"
    if (short and idx == BTN_PATCH_PREV) or (not short and idx == 4):
        # Never leave a hidden take armed. Playback continues across sketches.
        _looper.command("finish")
        _looper.active = False
        _joy_reset()
        _push_led_levels()
    elif short and idx == 4:
        message = _looper.record()
        if message:
            toast(message)
    elif idx == BTN_PATCH_NEXT:
        _looper.command("finish" if _looper.armed >= 0 else "stop" if _looper.playing else "play")
    elif idx == BTN_PATCH_PREV:
        toast(t("loop_undo") if _looper.undo() else t("loop_no_undo"), 700)
    elif idx in (BTN_OCTAVE_DOWN, BTN_OCTAVE_UP) and not _gesture_active("calibrate"):
        before = midi.octave_shift()
        _octave_feedback(before, midi.octave_shift(before + (1 if idx == BTN_OCTAVE_UP else -1)))
    _draw_ui(force=True)


# --- 16-step sequencer screen ------------------------------------------------
def open_sequencer():
    global _seq_active, _local_active
    # Switch directly without painting PLAY or briefly restoring synth bindings.
    _local_active = False
    _seq_active = True
    _stepseq.reset_rec_state()
    _joy_reset()
    _push_led_levels()
    _draw_ui(force=True)


def close_sequencer():
    global _seq_active
    _seq_active = False
    _stepseq.reset_rec_state()
    _joy_reset()
    _push_led_levels()
    _draw_ui(force=True)


def is_sequencer_active():
    return _seq_active


def sequencer():
    """Return the active StepSequencer instance (for REPL control/inspection)."""
    return _stepseq


def _handle_joystick_seq(jx, jy):
    now = time.ticks_ms()
    dx, dy = _nav_steps(jx, jy, now)
    if _stepseq.move_joy(dx, dy):
        _push_led_levels()
        mark_dirty()
# --- Gestures --------------------------------------------------------------
# Everything that is "hold X for a while": chords and axis conditions. Single
# button holds are already turned into long_press events by the C input task
# and handled in _handle_event; these cover what an event cannot express.

def _ui_free():
    return not (_quick_active or _menu_active or _settings_active or _save_menu_active
                or _patch_list_active or _pots_active or _local_active
                or _pots_debug or _seq_active or _looper.active or _STOP_POLL or not _running)


def _both_octave_held():
    b = surface.buttons()
    return bool(b.get("octave_down") and b.get("octave_up"))


_gestures = gestures.GestureSet([
    # Hold Octave- and Octave+ together to calibrate.
    gestures.HoldGesture(
        "calibrate", _both_octave_held, CALIBRATE_CHORD_MS, calibrate_ui,
        label=lambda: t("calibrate"),
        enabled=lambda: not _STOP_POLL),
])

def _gesture_active(name):
    """True while gesture `name` is being held (used to suppress its inputs)."""
    for g in _gestures.gestures:
        if g.name == name:
            return g.active()
    return False
