# cynthia/stepseq.py
# 16-step polyphonic step sequencer for CYNTHIA with 16-LED integration.
#
# Hardware pairing:
#   - 16 NeoPixels under the 16 pots map 1:1 to steps 0..15.
#   - In Sequencer view:
#       Active playhead step : bright green   (0, 255, 40)
#       Selected cursor step : white          (or ice-cyan if playhead)
#       Programmed step      : cool cyan/blue (0, 110, 255)
#       Empty step in length : dim warm white (16, 16, 16)
#       Beyond loop length   : off            (0, 0, 0)
#   - In Instrument PLAY view (while sequencer runs in background):
#       Only the active playhead LED overlays green (0, 255, 40), while all
#       other 15 LEDs continue showing live synth knob parameter levels!
#
# Direct access from PLAY: push joystick UP and hold its click for 800 ms.
# Short click opens the tool menu; Next on Steps toggles background playback.
# Controls inside the Sequencer screen:
#   - 28-key keyboard      : press a key (or chord!) to record it onto the
#                            selected step and auto-advance to the next step.
#                            Release all keys to finish a chord.
#   - Joystick Left/Right  : move cursor across steps 1..16 (or adjust focused
#                            transport parameter: BPM / LEN / DIV / GATE).
#   - Joystick Up/Down     : switch between 16-step grid rows & transport bar.
#   - Joystick Click (B4)  : Play / Stop transport.
#   - BTN3 (Next)          : Clear current step (rest) and advance cursor;
#                            Long-press BTN3 then click = clear entire pattern.
#   - BTN2 (Prev), or long joystick click: return to instrument; playback stays on.
#   - Oct- / Oct+          : adjust the focused transport parameter, or change
#                            keyboard octave while the step grid is focused.
#   - K1..K6               : BPM, length, division, gate, step cursor, velocity.
#   - K7..K16              : continue tweaking the live instrument.

import time
import tulip
from . import midi
from . import display
from .i18n import t
MAX_STEPS = 16
MAX_POLY_PER_STEP = 6

# Clock divisions: (label, steps_per_quarter_note)
#   1/16 = 4 steps/beat (classic 1-bar 16-step groove)
#   1/8  = 2 steps/beat (2-bar melody)
#   1/8T = 3 steps/beat (triplet feel)
#   1/4  = 1 step/beat  (4-bar chord progression)
DIVISIONS = (
    ("1/16", 4.0),
    ("1/8",  2.0),
    ("1/8T", 3.0),
    ("1/4",  1.0),
)

_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

# LED RGB colors (0..255, scaled by driver's led_max ceiling).
# High-contrast palette avoiding purple/magenta for colorblind clarity:
#   Blue   = programmed step
#   Yellow = menu-owned parameter/nav knob (K1..K6)
#   Green  = live playhead
#   White  = cursor / active turn flash
_COL_PLAY_ON    = (0, 255, 64)     # playhead on a programmed step: bright green
_COL_PLAY_EMPTY = (0, 175, 45)     # playhead on an empty step: softer green
_COL_PLAY_CUR   = (180, 255, 255)  # playhead == cursor: bright ice-cyan
_COL_CUR_ON     = (255, 255, 255)  # cursor on a programmed step: crisp white
_COL_CUR_EMPTY  = (180, 180, 180)  # cursor on an empty step: dim white
_COL_STEP_ON    = (0, 110, 255)    # programmed step: vivid blue
_COL_STEP_EMPTY = (12, 12, 12)     # empty step within length: subtle guide dot
_COL_OFF        = (0, 0, 0)        # step beyond loop length: off
_COL_KNOB_PARAM = (255, 220, 0)    # K1..K4 (BPM/Len/Div/Gate), K6 (Vel): yellow
_COL_KNOB_NAV   = (255, 130, 0)    # K5 (Step cursor scrub): warm amber
_COL_KNOB_ACT   = (255, 255, 90)   # recently turned menu knob: bright lemon-yellow

def note_name(n):
    """MIDI note number (0..127) -> compact string like 'C4', 'F#3'."""
    if n < 0 or n > 127:
        return "--"
    return "%s%d" % (_NOTE_NAMES[n % 12], (n // 12) - 1)


class StepSequencer:
    """16-step polyphonic sequencer with live background play & RGB LEDs."""

    def __init__(self):
        # Each step holds a sorted list of unique MIDI note numbers (empty = rest).
        self.steps = [[] for _ in range(MAX_STEPS)]
        self.length = MAX_STEPS
        self.bpm = 120
        self.div_idx = 0       # index into DIVISIONS ("1/16")
        self.gate_pct = 75     # 10..95% of step duration
        self.velocity = 100

        # Transport state (microsecond precision so BPM/div changes never drift
        # or lose phase when turning knobs while playing).
        self.playing = False
        self.play_step = -1    # currently sounding step index (0..length-1) or -1
        self._step_start_us = 0
        self._next_step_us = 0
        self._cur_period_us = 125000
        self._gate_off_us = 0
        self._sounding = []    # [(ch, note), ...] currently held by sequencer
        self._c_gen = 0        # last seen C audio-clock step generation

        # UI navigation state
        # focus_row: 0 = transport bar (BPM/LEN/DIV/GATE), 1 = steps 0..7, 2 = steps 8..15
        self.focus_row = 1
        self.bar_col = 0       # 0=BPM, 1=LEN, 2=DIV, 3=GATE
        self.cursor = 0        # selected step 0..15

        # Chord step-recording state: keys pressed together before all are released
        # land on the same step, then the cursor advances automatically.
        self._rec_held = set()
        self._rec_step = -1
        # Fractional rotation accumulators for direct knob control (K1..K6)
        self._knob_acc = [0.0] * 6
        self._last_knob = -1
        self._last_knob_until = 0
        # Preallocated 16-entry LED overlay buffers (zero allocation in poll)
        self._led_buf_ui = [_COL_OFF] * MAX_STEPS
        self._led_buf_bg = [None] * MAX_STEPS

    # --- Timing helpers ------------------------------------------------------

    def step_us(self):
        """Duration of one step in microseconds (exact, zero ms rounding drift)."""
        spq = DIVISIONS[self.div_idx][1]
        us = int(round(60000000.0 / (self.bpm * spq)))
        return us if us >= 20000 else 20000

    def step_ms(self):
        """Duration of one step in milliseconds."""
        return (self.step_us() + 500) // 1000

    def div_label(self):
        return DIVISIONS[self.div_idx][0]

    def has_notes(self):
        for s in self.steps[:self.length]:
            if s:
                return True
        return False

    def _now_us(self, now_ms=None):
        if now_ms is not None:
            return now_ms * 1000
        return time.ticks_us()

    def _rescale_clock(self, now_us=None):
        """Proportionally rescale remaining step & gate time when BPM/div changes
        live so tempo changes take effect smoothly mid-step with zero glitch."""
        if not self.playing:
            return
        if now_us is None:
            now_us = time.ticks_us()
        old_p = self._cur_period_us
        new_p = self.step_us()
        if old_p <= 0 or new_p == old_p:
            return
        elapsed = time.ticks_diff(now_us, self._step_start_us)
        if elapsed < 0:
            elapsed = 0
        elif elapsed > old_p:
            elapsed = old_p
        rem_old = old_p - elapsed
        rem_new = (rem_old * new_p) // old_p
        self._step_start_us = time.ticks_add(now_us, -(new_p - rem_new))
        self._next_step_us = time.ticks_add(now_us, rem_new)
        self._cur_period_us = new_p
        if self._sounding and self._gate_off_us:
            gate_dur = (new_p * self.gate_pct) // 100
            if gate_dur < 15000:
                gate_dur = 15000
            self._gate_off_us = time.ticks_add(self._step_start_us, gate_dur)

    # --- C sample-locked backend sync (172.3 Hz audio clock on firmware) -----

    def _has_c(self):
        return hasattr(tulip, "cynthia_seq_start")

    def _sync_c_params(self):
        if self._has_c():
            tulip.cynthia_seq_set_params(
                self.bpm, self.length, DIVISIONS[self.div_idx][1],
                self.gate_pct, self.velocity, midi.channel() & 0x0F)

    def _sync_c_step(self, idx):
        if self._has_c():
            tulip.cynthia_seq_set_step(idx, self.steps[idx])

    def _sync_c_all(self):
        if not self._has_c():
            return
        for i in range(MAX_STEPS):
            tulip.cynthia_seq_set_step(i, self.steps[i])
        self._sync_c_params()

    # --- Transport -----------------------------------------------------------

    def start(self, now=None):
        """Start playback from step 0."""
        if self._has_c():
            self._sync_c_all()
            tulip.cynthia_seq_start()
            pl, ps, gen = tulip.cynthia_seq_status()
            self.playing = bool(pl)
            self.play_step = ps
            self._c_gen = gen
            return
        now_us = self._now_us(now)
        self._release_sounding()
        self.playing = True
        self.play_step = -1
        self._cur_period_us = self.step_us()
        self._step_start_us = now_us
        self._next_step_us = now_us
        self._gate_off_us = 0
        self._advance_step(now_us)

    def stop(self):
        """Stop playback and cleanly release any sequencer-held notes."""
        if self._has_c():
            tulip.cynthia_seq_stop()
            self.playing = False
            self.play_step = -1
            return
        self.playing = False
        self.play_step = -1
        self._gate_off_us = 0
        self._release_sounding()

    def toggle_play(self, now=None):
        if self.playing:
            self.stop()
        else:
            self.start(now)
        return self.playing
    def _release_sounding(self):
        if not self._sounding:
            return
        for ch, note in self._sounding:
            midi.inject(bytes((0x80 | (ch & 0x0F), note & 0x7F, 0)), dedupe=False)
        self._sounding.clear()

    def _trigger_step(self, idx, now_us, period_us):
        self._release_sounding()
        notes = self.steps[idx]
        if not notes:
            self._gate_off_us = 0
            return
        ch = midi.channel() & 0x0F
        vel = self.velocity & 0x7F
        for n in notes:
            n7 = n & 0x7F
            midi.inject(bytes((0x90 | ch, n7, vel)), dedupe=False)
            self._sounding.append((ch, n7))
        dur = (period_us * self.gate_pct) // 100
        if dur < 15000:
            dur = 15000
        self._gate_off_us = time.ticks_add(now_us, dur)

    def _advance_step(self, now_us):
        self.play_step = (self.play_step + 1) % self.length
        period = self.step_us()
        self._cur_period_us = period
        grid_t = self._next_step_us
        if time.ticks_diff(now_us, grid_t) > (period + (period >> 1)):
            grid_t = now_us
        self._step_start_us = grid_t
        self._next_step_us = time.ticks_add(grid_t, period)
        self._trigger_step(self.play_step, now_us, period)

    def tick(self, now=None):
        """Advance playback & gate note-offs. Returns True if playhead stepped.

        On CYNTHIA firmware, timing runs sample-locked inside AMY's 172.3 Hz
        C audio-block hook (immune to Core-1 knob/UI/OLED/LED load), so tick()
        just reads the current play_step & generation from C. On host tests
        without the C hook, it advances using the microsecond clock.
        """
        if self._has_c():
            pl, ps, gen = tulip.cynthia_seq_status()
            self.playing = bool(pl)
            self.play_step = ps
            if gen != self._c_gen:
                self._c_gen = gen
                return True
            return False
        if not self.playing:
            return False
        now_us = self._now_us(now)
        stepped = False
        if self._sounding and self._gate_off_us \
                and time.ticks_diff(now_us, self._gate_off_us) >= 0:
            self._release_sounding()
            self._gate_off_us = 0
        if time.ticks_diff(now_us, self._next_step_us) >= 0:
            self._advance_step(now_us)
            stepped = True
        return stepped

    def on_midi_key(self, msg):
        """Feed a live MIDI tuple from the 28-key tap while sequencer UI is open.

        Pressing one key writes that note to `cursor`; pressing multiple keys
        before releasing them records a chord onto the same step. When the last
        held key is released, `cursor` advances to the next step automatically.
        Returns True if the pattern or cursor changed (needs repaint).
        """
        if not msg or len(msg) < 2:
            return False
        st = msg[0] & 0xF0
        note = msg[1] & 0x7F
        vel = msg[2] if len(msg) > 2 else 0

        if st == 0x90 and vel > 0:
            if not self._rec_held:
                # Start a fresh step capture at the current cursor.
                self._rec_step = self.cursor
                self.steps[self._rec_step] = [note]
                self._sync_c_step(self._rec_step)
            else:
                # Chord overdub onto the step started by the first held key.
                target = self._rec_step if 0 <= self._rec_step < MAX_STEPS else self.cursor
                cur = self.steps[target]
                if note not in cur and len(cur) < MAX_POLY_PER_STEP:
                    cur.append(note)
                    cur.sort()
                    self._sync_c_step(target)
            self._rec_held.add(note)
            return True

        if st == 0x80 or (st == 0x90 and vel == 0):
            if note in self._rec_held:
                self._rec_held.discard(note)
                if not self._rec_held and self._rec_step >= 0:
                    # All keys released -> auto-advance cursor for rapid entry.
                    self.cursor = (self._rec_step + 1) % self.length
                    self._rec_step = -1
                    self._sync_focus_to_cursor()
                    return True
        return False

    def clear_step(self, advance=True):
        """Make current step a rest (empty) and optionally advance cursor."""
        self.steps[self.cursor] = []
        self._sync_c_step(self.cursor)
        self._rec_held.clear()
        self._rec_step = -1
        if advance:
            self.cursor = (self.cursor + 1) % self.length
            self._sync_focus_to_cursor()

    def clear_all(self):
        """Wipe all 16 steps cleanly."""
        for i in range(MAX_STEPS):
            self.steps[i] = []
        if self._has_c():
            tulip.cynthia_seq_clear_all()
        self._rec_held.clear()
        self._rec_step = -1
        self.cursor = 0
        self._sync_focus_to_cursor()

    def reset_rec_state(self):
        self._rec_held.clear()
        self._rec_step = -1

    def _sync_focus_to_cursor(self):
        if self.focus_row in (1, 2):
            self.focus_row = 1 if self.cursor < 8 else 2

    # --- Parameter & navigation helpers --------------------------------------

    def step_bpm(self, delta, now_us=None):
        old = self.bpm
        self.bpm = max(40, min(240, self.bpm + delta))
        if self.bpm != old:
            if self._has_c():
                self._sync_c_params()
            else:
                self._rescale_clock(now_us)

    def step_length(self, delta):
        self.length = max(1, min(MAX_STEPS, self.length + delta))
        if self.cursor >= self.length:
            self.cursor = self.length - 1
            self._sync_focus_to_cursor()
        if self.play_step >= self.length:
            self.play_step = 0
        self._sync_c_params()

    def step_div(self, delta, now_us=None):
        old = self.div_idx
        self.div_idx = (self.div_idx + delta) % len(DIVISIONS)
        if self.div_idx != old:
            if self._has_c():
                self._sync_c_params()
            else:
                self._rescale_clock(now_us)

    def step_gate(self, delta):
        self.gate_pct = max(15, min(95, self.gate_pct + delta * 5))
        if self._has_c():
            self._sync_c_params()
        elif self.playing and self._sounding and self._gate_off_us:
            dur = (self._cur_period_us * self.gate_pct) // 100
            if dur < 15000:
                dur = 15000
            self._gate_off_us = time.ticks_add(self._step_start_us, dur)

    def step_velocity(self, delta):
        self.velocity = max(16, min(127, self.velocity + delta))
        self._sync_c_params()

    def handle_knob(self, ch, delta, now=None):
        """Direct endless-knob control for Sequencer screen (knobs 0..5).

        Returns True if knob `ch` is owned by the sequencer (consumed), False
        if it should fall through to the live synth engine (knobs 6..15 remain
        live so you can tweak cutoff/res/ADSR/FX while programming!).
          K1 (0): BPM       (40..240, ~120 BPM/turn)
          K2 (1): Length    (1..16,   ~18 steps/turn)
          K3 (2): Division  (1/16, 1/8, 1/8T, 1/4, ~8 steps/turn)
          K4 (3): Gate      (15..95%, ~100%/turn in 5% steps)
          K5 (4): Cursor    (scrubs steps 0..length-1, ~16 steps/turn)
          K6 (5): Velocity  (16..127, ~112/turn in steps of 4)
        """
        if ch < 0 or ch > 5:
            return False
        if now is None:
            now = time.ticks_ms()
        now_us = time.ticks_us()
        acc = self._knob_acc[ch] + delta
        if ch == 0:
            step_sz = 1.0 / 120.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                self.step_bpm(n, now_us)
        elif ch == 1:
            step_sz = 1.0 / 18.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                self.step_length(n)
        elif ch == 2:
            step_sz = 1.0 / 8.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                self.step_div(1 if n > 0 else -1, now_us)
        elif ch == 3:
            step_sz = 1.0 / 20.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                self.step_gate(n)
        elif ch == 4:
            step_sz = 1.0 / 16.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                self.cursor = (self.cursor + n) % self.length
                self.focus_row = 1 if self.cursor < 8 else 2
        elif ch == 5:
            step_sz = 1.0 / 28.0
            n = int(acc / step_sz)
            if n:
                acc -= n * step_sz
                self.step_velocity(n * 4)
        self._knob_acc[ch] = acc
        self._last_knob = ch
        self._last_knob_until = time.ticks_add(now, 700)
        return True

    def move_joy(self, dx, dy):
        """Handle discrete joystick steps (-1/0/+1). Returns True if UI changed."""
        changed = False
        if dy:
            # dy > 0 = stick UP (focus_row - 1), dy < 0 = stick DOWN (focus_row + 1)
            new_row = max(0, min(2, self.focus_row - dy))
            if new_row != self.focus_row:
                self.focus_row = new_row
                if new_row == 1 and self.cursor >= 8:
                    self.cursor -= 8
                elif new_row == 2 and self.cursor < 8:
                    self.cursor += 8
                changed = True
        if dx:
            if self.focus_row == 0:
                self.bar_col = (self.bar_col + dx) % 4
                changed = True
            else:
                row_base = 0 if self.focus_row == 1 else 8
                col = (self.cursor - row_base + dx) % 8
                self.cursor = row_base + col
                changed = True
        return changed

    def adjust_bar_param(self, delta):
        """Step the focused transport-bar parameter (when focus_row == 0)."""
        if self.bar_col == 0:
            self.step_bpm(delta * 5)
        elif self.bar_col == 1:
            self.step_length(delta)
        elif self.bar_col == 2:
            self.step_div(delta)
        elif self.bar_col == 3:
            self.step_gate(delta)

    # --- LED integration -----------------------------------------------------

    def led_overlay(self, ui_open, now=None):
        """Return a 16-element LED overlay list, or None if LEDs shouldn't change.

        - When the sequencer screen is open (`ui_open=True`), all 16 pot LEDs
          show the 16 sequencer steps (green playhead, gold cursor, cyan active
          steps, dim empty steps, off past length). Knobs 0..5 are owned by the
          sequencer menu (BPM/Len/Div/Gate/Cursor/Vel) and show magenta/purple
          on empty steps or when actively turned, while preserving playhead
          green and cursor gold so the 16-LED chaser stays readable.
        - When the sequencer screen is closed but playback is running in the
          background, only the active playhead LED lights vivid green while
          the other 15 LEDs stay `None` (showing live synth knob brightness!).
        - When stopped and closed, returns `None` (zero impact on pot LEDs).
        """
        if ui_open:
            if now is None:
                now = time.ticks_ms()
            buf = self._led_buf_ui
            ps = self.play_step if self.playing else -1
            cur = self.cursor
            ln = self.length
            steps = self.steps
            turn_k = self._last_knob if (self._last_knob >= 0
                and time.ticks_diff(self._last_knob_until, now) > 0) else -1
            for i in range(MAX_STEPS):
                has = bool(steps[i])
                if i == turn_k:
                    buf[i] = _COL_KNOB_ACT
                elif i == ps and i == cur:
                    buf[i] = _COL_PLAY_CUR
                elif i == ps:
                    buf[i] = _COL_PLAY_ON if has else _COL_PLAY_EMPTY
                elif i == cur:
                    buf[i] = _COL_CUR_ON if has else _COL_CUR_EMPTY
                elif i < 6 and not has:
                    buf[i] = _COL_KNOB_NAV if i == 4 else _COL_KNOB_PARAM
                elif i >= ln:
                    buf[i] = _COL_OFF
                elif has:
                    buf[i] = _COL_STEP_ON
                else:
                    buf[i] = _COL_STEP_EMPTY
            return buf

        if self.playing and 0 <= self.play_step < MAX_STEPS:
            buf = self._led_buf_bg
            ps = self.play_step
            has = bool(self.steps[ps])
            col = _COL_PLAY_ON if has else _COL_PLAY_EMPTY
            for i in range(MAX_STEPS):
                buf[i] = col if i == ps else None
            return buf

        return None
    # --- OLED UI (128x64) ----------------------------------------------------

    def draw_ui(self, disp):
        """Render the full 128x64 16-step sequencer screen.

        Layout:
          y=0..9   : Inverted header ("SEQ" + play/stop badge + BPM + length)
          y=12..21 : Transport param bar: [120] [16st] [1/16] [G75%]
          y=24..37 : Steps  1..8  (8 cells x 15px, centered at x=4..123)
          y=39..52 : Steps  9..16 (8 cells x 15px, centered at x=4..123)
          y=55..63 : Footer showing cursor step notes (e.g. "S01: C4 E4 G4")
        """
        # 1. Inverted title bar
        disp.fill_rect(0, 0, 128, 10, 1)
        status = ">" if self.playing else "[]"
        hdr_l = "%s %s" % (status, t("sequencer"))
        hdr_r = t("seq_stop" if self.playing else "seq_start")
        rw = disp.str_width(display.FONT_5X7, hdr_r)
        disp.draw_str(display.FONT_5X7, 2, 8, disp.fit_text(display.FONT_5X7, hdr_l, 120 - rw), 0)
        disp.draw_str(display.FONT_5X7, 126 - rw, 8, hdr_r, 0)

        # 2. Transport parameter strip mapped 1:1 to Custom knobs K1..K4
        now = time.ticks_ms()
        active_k = self._last_knob if (self._last_knob >= 0
            and time.ticks_diff(self._last_knob_until, now) > 0) else -1
        items = (
            "1:%d" % self.bpm,
            "2:L%d" % self.length,
            "3:%s" % self.div_label(),
            "4:G%d" % self.gate_pct,
        )
        col_x = (1, 33, 65, 97)
        col_w = (30, 30, 30, 30)
        for ci in range(4):
            sel = (self.focus_row == 0 and self.bar_col == ci) or (active_k == ci)
            cx = col_x[ci]
            cw = col_w[ci]
            txt = items[ci]
            tw = disp.str_width(display.FONT_4X6, txt)
            tx = cx + max(1, (cw - tw) // 2)
            if sel:
                disp.fill_rect(cx, 12, cw, 9, 1)
                disp.draw_str(display.FONT_4X6, tx, 19, txt, 0)
            else:
                disp.rect(cx, 12, cw, 9, 1)
                disp.draw_str(display.FONT_4X6, tx, 19, txt, 1)
        cell_w = 14
        cell_h = 13
        gap_x = 1
        start_x = 4   # 8*14 + 7*1 = 119px -> centered cleanly on 128px
        ps = self.play_step if self.playing else -1
        for i in range(MAX_STEPS):
            row = 0 if i < 8 else 1
            col = i & 7
            x = start_x + col * (cell_w + gap_x)
            y = 24 + row * (cell_h + 2)
            in_len = i < self.length
            has = bool(self.steps[i])
            is_cur = (self.focus_row in (1, 2) and i == self.cursor)
            is_play = (i == ps)

            if not in_len:
                # Out-of-length step: tiny corner dot only
                disp.pixel(x + cell_w // 2, y + cell_h // 2, 1)
                if is_cur:
                    disp.rect(x, y, cell_w, cell_h, 1)
                continue

            if is_cur:
                # Solid inverted cell for cursor
                disp.fill_rect(x, y, cell_w, cell_h, 1)
                if has:
                    # Inner filled box in inverted color shows programmed step
                    disp.fill_rect(x + 3, y + 3, cell_w - 6, cell_h - 6, 0)
                if is_play:
                    disp.pixel(x + 1, y + 1, 0)
                    disp.pixel(x + cell_w - 2, y + 1, 0)
            else:
                disp.rect(x, y, cell_w, cell_h, 1)
                if has:
                    # Filled inner pad for active note/chord
                    disp.fill_rect(x + 3, y + 3, cell_w - 6, cell_h - 6, 1)
                if is_play:
                    # Bright top+bottom playhead tick marks around the cell
                    disp.hline(x + 1, y - 1, cell_w - 2, 1)
                    disp.fill_rect(x + 1, y + 1, cell_w - 2, 2, 1)

            # Beat marker dots under steps 1, 5, 9, 13 (quarter-note anchors)
            if (col & 3) == 0 and row == 0:
                disp.pixel(x + cell_w // 2, y - 2, 1)

        # 4. Footer: selected step summary or contextual hint
        disp.hline(0, 54, 128, 1)
        if self.focus_row == 0 and active_k != 5:
            prefix = ("BPM", "LEN", "DIV", "GATE")[self.bar_col]
            hint = t("seq_edit")
        else:
            hint = t("seq_clear_hint")
            if active_k == 5:
                prefix = "VEL %d" % self.velocity
            elif self.steps[self.cursor]:
                names = " ".join(note_name(n) for n in self.steps[self.cursor])
                prefix = "%02d:%s" % (self.cursor + 1, names)
            else:
                prefix = "%02d %s" % (self.cursor + 1, t("seq_keys"))
        hw = disp.str_width(display.FONT_4X6, hint)
        disp.draw_str(display.FONT_4X6, 2, 62,
                      disp.fit_text(display.FONT_4X6, prefix, 120 - hw), 1)
        disp.draw_str(display.FONT_4X6, 126 - hw, 62, hint, 1)
