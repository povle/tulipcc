# cynthia/instruments/sampler.py
# Sampler instrument for CYNTHIA.
#
# Records the ICS-43434 mic asynchronously on Core 0 (cynthia_mic.c) while
# holding the "Next Preset" button (BTN3 / patch_next), draws the waveform in
# real time on Core 1 with zero UI freeze, and loads the trimmed sample into
# AMY's memory-PCM pool via direct C zero-copy (`tulip.cynthia_mic_load_amy`).
#
# Controls:
#   Hold Next Preset (BTN3) -> record while held (up to 5s); release to finish
#   Pot 0  -> Gain (0..7x)
#   Pot 1  -> Trim In (0..90%)
#   Pot 2  -> Trim Out (10..100%)
#   Pot 3  -> Loop (Off / On)
#   Pot 7  -> Cutoff (LPF)
#   Pot 8  -> Resonance
#   Pot 9  -> Attack
#   Pot 10 -> Decay
#   Pot 11 -> Sustain
#   Pot 12 -> Release
#   Pot 13 -> Delay Lvl
#   Pot 14 -> Delay Time
#   Pot 15 -> Glide (portamento)

import time

import amy
import tulip
from ..i18n import t

SYNTH = 1              # MIDI ch 1 so the 28-key keyboard plays the sample
PRESET = 1024          # first user memory-PCM preset
PATCH_NUM = 1024       # user AMY patch storing the PCM voice recipe
NUM_VOICES = 8
ROOT = 60              # C4: recorded root pitch
MIC_RATE = 44100
MAX_SECONDS = 5
GAIN_MAX = 7.0
TRIM_DEBOUNCE_MS = 140
CLICK_TRIM_SAMPLES = MIC_RATE // 20   # trim ~50ms button click on start/end
WAVE_COLS = 124

POT_NAMES = [
    "Gain",         # 0
    "Trim In",      # 1
    "Trim Out",     # 2
    "Loop",         # 3
    "LFO Rate",     # 4
    "LFO Depth",    # 5
    "Root Note",    # 6
    "Cutoff",       # 7
    "Resonance",    # 8
    "Attack",       # 9
    "Decay",        # 10
    "Sustain",      # 11
    "Release",      # 12
    "Delay Lvl",    # 13
    "Delay Time",   # 14
    "Glide",        # 15
]


class SamplerInstrument:
    """Async real-time mic sampler with live waveform and pitched poly playback."""

    def __init__(self):
        self.patch_index = 0
        self._started = False
        self._length = 0            # total captured samples
        self._trim_len = 0          # currently loaded trimmed samples
        self._preset = PRESET
        self._rate = MIC_RATE
        self._root = ROOT
        self._gain = 3.5            # 0..7x amp_coefs[0]
        self._trim_start = 0.0      # 0..0.95 of _length
        self._trim_end = 1.0        # 0.05..1.0 of _length
        self._trim_pending = False
        self._trim_time = 0
        self._recording = False
        self._btn_was_held = False
        self._rec_sec = MAX_SECONDS
        self._loop = False
        self._cutoff = 1.0          # 0..1 -> 80..18000 Hz
        self._res = 0.0             # 0..1 -> Q 0.7..8.0
        self._env_a = 0.0           # 0..1 -> 0..1500 ms
        self._env_d = 0.25          # 0..1 -> 20..4000 ms
        self._env_s = 1.0           # 0..1
        self._env_r = 0.15          # 0..1 -> 10..3000 ms
        self._delay_lvl = 0.0
        self._delay_time = 0.25
        self._glide = 0.0
        self._peaks = bytearray(WAVE_COLS)
        self._filled_cols = 0
        self._last_live_ms = 0
        self._status = ""

    # --- PatchProvider (§12.1) ---

    def count(self):
        return 1

    def name(self, i):
        if self._trim_len:
            return "Sample %.1fs" % (self._trim_len / float(self._rate))
        return "Sampler"

    def current(self):
        return 0

    def select(self, i):
        if self._length:
            self._setup_synth()

    # --- lifecycle ---

    def start(self):
        self._started = True
        self._btn_was_held = False
        self._recording = False
        # Clear any previous instrument on synth 1 so keys are silent until recorded
        try:
            amy.send(synth=SYNTH, reset='')
        except Exception:
            pass
        if self._length:
            self._load()

    def stop(self):
        self._started = False
        if self._recording and hasattr(tulip, "cynthia_mic_stop"):
            try:
                tulip.cynthia_mic_stop()
            except Exception:
                pass
        self._recording = False
        self._btn_was_held = False
        try:
            amy.send(synth=SYNTH, reset='')
        except Exception:
            pass

    # --- AMY voice configuration ---

    def _cutoff_hz(self):
        return 80.0 * (225.0 ** self._cutoff)  # 80 Hz .. 18000 Hz

    def _resonance_q(self):
        return 0.7 * (2.0 ** (3.5 * self._res))

    def _bp_str(self):
        a = 0 if self._env_a < 0.02 else int(round(1500.0 * (self._env_a ** 2)))
        d = int(round(20.0 + 3980.0 * (self._env_d ** 2)))
        s = self._env_s
        r = int(round(10.0 + 2990.0 * (self._env_r ** 2)))
        return "%d,1,%d,%.3f,%d,0" % (a, d, s, r)

    def _setup_synth(self):
        """Load patch 1024 with the live sample, not a looper-owned preset."""
        if not self._trim_len:
            return
        try:
            mode = 2 if self._loop else 0  # PCM_LOOP=2, PCM_PLAY_STOP=0
            # Reset & define patch 1024 explicitly: AMY requires a stored patch
            # definition for `synth=1, patch=1024` (otherwise it logs "0 num_deltas,
            # ignored" and leaves synth 1 unallocated / silent!).
            amy.send(patch=PATCH_NUM, reset=amy.RESET_PATCH)
            amy.send(
                patch=PATCH_NUM,
                osc=0,
                wave=amy.PCM,
                preset=self._preset,
                mode=mode,
                amp="%.3f,0,1,1,0" % self._gain,
                freq="0,1,0,0,0,0,1",
                filter_type=amy.FILTER_LPF,
                filter_freq="%.1f" % self._cutoff_hz(),
                resonance=round(self._resonance_q(), 3),
                bp0=self._bp_str(),
            )
            amy.send(synth=SYNTH, patch=PATCH_NUM, num_voices=NUM_VOICES)
            if self._glide >= 0.02:
                self._apply_glide()
        except Exception as e:
            print("sampler: synth setup failed:", e)

    def _send_live_amp(self):
        if not self._trim_len:
            return
        try:
            amy.send(synth=SYNTH, osc=0, amp="%.3f,0,1,1,0" % self._gain)
        except Exception:
            pass

    def _send_live_filter(self):
        if not self._trim_len:
            return
        try:
            amy.send(synth=SYNTH, osc=0,
                     filter_freq="%.1f" % self._cutoff_hz(),
                     resonance=round(self._resonance_q(), 3))
        except Exception:
            pass

    def _send_live_env(self):
        if not self._trim_len:
            return
        try:
            amy.send(synth=SYNTH, osc=0, bp0=self._bp_str())
        except Exception:
            pass

    def _apply_glide(self):
        if not self._trim_len:
            return
        ms = 0 if self._glide < 0.02 else int(round(20.0 * (2.0 ** (self._glide * 6.5))))
        try:
            amy.send(synth=SYNTH, osc=0, portamento=ms)
        except Exception:
            pass

    # --- Async Core-0 recording + real-time waveform ---

    def start_recording(self):
        """Start non-blocking Core-0 mic capture."""
        if self._recording:
            return True
        if not hasattr(tulip, "cynthia_mic_start"):
            self._status = t("sm_no_mic")
            return False
        # Silence synth while recording
        try:
            amy.send(synth=SYNTH, vel=0.0)
        except Exception:
            pass
        for i in range(WAVE_COLS):
            self._peaks[i] = 0
        self._filled_cols = 0
        self._trim_pending = False
        if not tulip.cynthia_mic_start(int(self._rec_sec)):
            self._status = t("sm_init")
            return False
        self._recording = True
        self._last_live_ms = 0
        self._status = ""
        return True

    def finish_recording(self):
        """Stop async capture, trim click edges, load into AMY, refresh waveform."""
        if not self._recording:
            return 0
        n = 0
        if hasattr(tulip, "cynthia_mic_stop"):
            try:
                n = tulip.cynthia_mic_stop()
            except Exception:
                n = 0
        self._recording = False
        if not n or n < 256:
            self._status = t("sm_short")
            return 0
        info = None
        if hasattr(tulip, "cynthia_mic_info"):
            try:
                info = tulip.cynthia_mic_info()
            except Exception:
                info = None
        if info and info[1]:
            self._rate = info[1]
        self._length = n
        # Trim ~50ms button click off start/end if recording is long enough
        if n > CLICK_TRIM_SAMPLES * 4:
            self._trim_start = CLICK_TRIM_SAMPLES / float(n)
            self._trim_end = (n - CLICK_TRIM_SAMPLES) / float(n)
        else:
            self._trim_start = 0.0
            self._trim_end = 1.0
        self._refresh_peaks()
        self._load()
        return self._trim_len

    def record(self, seconds=None):
        """Blocking REPL / local-settings trigger for fixed-length capture."""
        if seconds is not None:
            self._rec_sec = max(1, min(MAX_SECONDS, int(seconds)))
        if not self.start_recording():
            return 0
        while hasattr(tulip, "cynthia_mic_recording") and tulip.cynthia_mic_recording():
            time.sleep_ms(15)
        return self.finish_recording()

    def _refresh_peaks(self):
        """Recompute waveform columns for the currently trimmed region."""
        if not self._length or not hasattr(tulip, "cynthia_mic_peaks"):
            return
        ls = int(self._trim_start * self._length)
        le = int(self._trim_end * self._length)
        if le <= ls:
            le = min(self._length, ls + 1)
        try:
            self._filled_cols = tulip.cynthia_mic_peaks(self._peaks, ls, le, False)
        except Exception:
            pass

    def _load(self):
        """Reuse the first memory-PCM slot not pinned by a recorded track."""
        if not self._length:
            return
        ls = int(self._trim_start * self._length)
        le = int(self._trim_end * self._length)
        if le <= ls:
            le = min(self._length, ls + 1)
        loaded = 0
        if hasattr(tulip, "cynthia_mic_load_amy"):
            try:
                preset = tulip.cynthia_loop_preset()
                loaded = tulip.cynthia_mic_load_amy(
                    preset, ls, le, float(self._root), bool(self._loop))
            except Exception as e:
                print("sampler: cynthia_mic_load_amy failed:", e)
                loaded = 0
        if loaded <= 0:
            self._status = t("load_failed")
            return
        self._preset = preset
        self._trim_len = loaded
        self._status = ""
        self._setup_synth()

    # --- Runtime poll hook (hold Next Preset = BTN3 to record, live waveform) ---

    def handles_button(self, idx, kind):
        """Claim BTN3 (Next Preset) in PLAY so holding it records instead of
        opening the patch list (Sampler has only one patch)."""
        return idx == 3

    def poll(self, now_ms, buttons, ui_free):
        """Called every runtime tick (~90 Hz). Returns True when display needs repaint."""
        dirty = False
        held = bool(buttons.get("patch_next")) if (ui_free and buttons) else False

        if held and not self._btn_was_held:
            # Pressed Next Preset -> start async Core-0 recording immediately
            self._btn_was_held = True
            self.start_recording()
            dirty = True
        elif not held and self._btn_was_held:
            # Released Next Preset -> finish recording & load into AMY
            self._btn_was_held = False
            if self._recording:
                self.finish_recording()
                dirty = True
        elif self._recording:
            # Auto-finish when max duration is reached while still holding
            still_rec = (hasattr(tulip, "cynthia_mic_recording")
                         and tulip.cynthia_mic_recording())
            if not still_rec:
                self.finish_recording()
                dirty = True
            elif time.ticks_diff(now_ms, self._last_live_ms) >= 40:
                # ~25 fps live growing waveform while recording
                self._last_live_ms = now_ms
                if hasattr(tulip, "cynthia_mic_peaks"):
                    try:
                        self._filled_cols = tulip.cynthia_mic_peaks(
                            self._peaks, 0, 0, True)
                    except Exception:
                        pass
                dirty = True

        # Debounced trim reload after turning Trim In / Trim Out knobs
        if self._trim_pending and not self._recording:
            if time.ticks_diff(now_ms, self._trim_time) >= TRIM_DEBOUNCE_MS:
                self._trim_pending = False
                self._load()
                dirty = True

        return dirty

    def on_button(self, button_id):
        # BTN3 is handled continuously via poll(); suppress patch-next/prev no-op
        return button_id == 3

    # --- 16-knob control ---

    def update_pot(self, channel, value):
        if value < 0.0:
            value = 0.0
        elif value > 1.0:
            value = 1.0
        if channel == 0:
            self._gain = value * GAIN_MAX
            self._send_live_amp()
        elif channel == 1:
            self._trim_start = min(self._trim_end - 0.02, value * 0.9)
            if self._trim_start < 0.0:
                self._trim_start = 0.0
            self._refresh_peaks()
            self._trim_pending = True
            self._trim_time = time.ticks_ms()
        elif channel == 2:
            self._trim_end = max(self._trim_start + 0.02, 0.1 + value * 0.9)
            if self._trim_end > 1.0:
                self._trim_end = 1.0
            self._refresh_peaks()
            self._trim_pending = True
            self._trim_time = time.ticks_ms()
        elif channel == 3:
            # Hysteresis around 0.5 so resting near midpoint never flickers Loop
            if value > 0.56 and not self._loop:
                self._loop = True
                if self._length:
                    self._load()
            elif value < 0.44 and self._loop:
                self._loop = False
                if self._length:
                    self._load()
        elif channel == 6:
            # Hysteresis (±0.7 semitone) + debounced reload so Root Note never
            # flickers between adjacent semitones or spams pcm_load().
            raw_note = 36.0 + value * 48.0
            if abs(raw_note - self._root) >= 0.72:
                new_root = max(36, min(84, int(round(raw_note))))
                if new_root != self._root:
                    self._root = new_root
                    if self._length:
                        self._trim_pending = True
                        self._trim_time = time.ticks_ms()
        elif channel == 7:
            self._cutoff = value
            self._send_live_filter()
        elif channel == 8:
            self._res = value
            self._send_live_filter()
        elif channel == 9:
            self._env_a = value
            self._send_live_env()
        elif channel == 10:
            self._env_d = value
            self._send_live_env()
        elif channel == 11:
            self._env_s = value
            self._send_live_env()
        elif channel == 12:
            self._env_r = value
            self._send_live_env()
        elif channel == 13:
            self._delay_lvl = value
            if value < 0.05:
                amy.echo(level=0)
            else:
                amy.echo(level=value,
                         delay_ms=max(20, int(self._delay_time * 2000)),
                         max_delay_ms=3000,
                         feedback=value * 0.8)
        elif channel == 14:
            self._delay_time = value
            if self._delay_lvl >= 0.05:
                amy.echo(level=self._delay_lvl,
                         delay_ms=max(20, int(value * 2000)),
                         max_delay_ms=3000,
                         feedback=self._delay_lvl * 0.8)
        elif channel == 15:
            self._glide = value
            self._apply_glide()

    def pot_name(self, channel):
        if 0 <= channel < len(POT_NAMES):
            return POT_NAMES[channel]
        return "Ch %d" % channel

    def pot_display(self, channel, value=None):
        if channel == 3:
            return ("ON" if self._loop else "OFF", 1 if self._loop else 0, 2)
        if channel == 6:
            notes = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
            nm = "%s%d" % (notes[self._root % 12], (self._root // 12) - 1)
            return (nm, 0, 0)
        return None

    def get_pot(self, channel):
        if channel == 0:
            return self._gain / GAIN_MAX
        if channel == 1:
            return self._trim_start / 0.9
        if channel == 2:
            return (self._trim_end - 0.1) / 0.9
        if channel == 3:
            return 1.0 if self._loop else 0.0
        if channel == 6:
            return (self._root - 36) / 48.0
        if channel == 7:
            return self._cutoff
        if channel == 8:
            return self._res
        if channel == 9:
            return self._env_a
        if channel == 10:
            return self._env_d
        if channel == 11:
            return self._env_s
        if channel == 12:
            return self._env_r
        if channel == 13:
            return self._delay_lvl
        if channel == 14:
            return self._delay_time
        if channel == 15:
            return self._glide
        return None

    # --- Per-instrument local settings ---

    def local_settings_rows(self):
        return [
            ("sm_loop", t("sm_loop"), t("ble_on" if self._loop else "ble_off")),
            ("sm_len", t("sm_length"), "%ds" % self._rec_sec),
            ("sm_root", t("sm_root"), "MIDI %d" % self._root),
        ]

    def local_settings_step(self, key, delta):
        if key == "sm_loop":
            self._loop = not self._loop
            if self._length:
                self._load()
            return True
        if key == "sm_len" and delta:
            self._rec_sec = max(1, min(MAX_SECONDS, self._rec_sec + delta))
            return True
        if key == "sm_root" and delta:
            self._root = max(24, min(96, self._root + delta))
            if self._length:
                self._load()
            return True
        return False

    # --- Display UI ---

    def _draw_wave(self, disp, bx, by, bw, bh, n_cols):
        """Draw symmetric waveform inside (bx, by, bw, bh) using self._peaks."""
        mid_y = by + bh // 2
        max_h = bh // 2 - 2
        disp.hline(bx + 1, mid_y, bw - 2, 1)
        peaks = self._peaks
        scale = max_h / 255.0
        gain_vis = max(0.3, min(2.5, self._gain / 3.5))
        cols = min(n_cols, bw - 4, WAVE_COLS)
        x0 = bx + 2
        for c in range(cols):
            p = peaks[c]
            if p == 0:
                continue
            h = int(p * scale * gain_vis + 0.5)
            if h < 1:
                h = 1
            elif h > max_h:
                h = max_h
            disp.vline(x0 + c, mid_y - h, h * 2 + 1, 1)

    def draw_ui(self, disp, y_offset):
        """Live recording waveform, trimmed sample waveform, or idle prompt."""
        from ..display import FONT_5X7, FONT_4X6

        bx, by, bw, bh = 0, y_offset + 12, 128, 32

        if self._recording:
            cur_n = tulip.cynthia_mic_len() if hasattr(tulip, "cynthia_mic_len") else 0
            cur_s = cur_n / float(self._rate)
            # Inverted REC strip
            disp.fill_rect(0, y_offset + 1, 128, 9, 1)
            disp.draw_str(FONT_5X7, 3, y_offset + 8, t("loop_rec"), 0)
            t_txt = "%.1f / %ds" % (cur_s, self._rec_sec)
            tw = disp.str_width(FONT_5X7, t_txt)
            disp.draw_str(FONT_5X7, 125 - tw, y_offset + 8, t_txt, 0)

            # Live growing waveform frame + playhead
            disp.rect(bx, by, bw, bh, 1)
            self._draw_wave(disp, bx, by, bw, bh, self._filled_cols)
            if 0 < self._filled_cols < (bw - 4):
                disp.vline(bx + 2 + self._filled_cols, by + 1, bh - 2, 1)

            # Bottom progress bar
            disp.rect(0, 59, 128, 5, 1)
            max_n = self._rec_sec * self._rate
            pw = int(126 * min(1.0, cur_n / float(max_n))) if max_n else 0
            if pw > 0:
                disp.fill_rect(1, 60, pw, 3, 1)
            return

        if not self._length:
            # Clean idle prompt showing 4 control buttons with BTN3 highlighted
            msg = self._status or t("sm_record")
            mw = disp.str_width(FONT_5X7, msg)
            disp.draw_str(FONT_5X7, max(0, (128 - mw) // 2), y_offset + 14, msg, 1)

            # 4 button icons (Oct-, Oct+, Prev, Next) — Next filled
            xs = (28, 52, 76, 100)
            cy = y_offset + 31
            for i, cx in enumerate(xs):
                if i == 3:
                    disp.fill_rect(cx - 5, cy - 5, 11, 11, 1)
                    disp.fill_rect(cx - 2, cy - 2, 5, 5, 0)
                else:
                    disp.rect(cx - 4, cy - 4, 9, 9, 1)
            hint = t("sm_release")
            hw = disp.str_width(FONT_4X6, hint)
            disp.draw_str(FONT_4X6, (128 - hw) // 2, 61, hint, 1)
            return

        # Loaded sample view: top info strip + full-width zoomed trimmed waveform + footer
        t0 = self._trim_start * self._length / float(self._rate)
        t1 = self._trim_end * self._length / float(self._rate)
        dur = max(0.0, t1 - t0)
        left_s = "%.2fs" % dur
        disp.draw_str(FONT_5X7, 2, y_offset + 8, left_s, 1)
        if self._status:
            st = disp.fit_text(FONT_4X6, self._status, 56)
            sw = disp.str_width(FONT_4X6, st)
            disp.draw_str(FONT_4X6, (128 - sw) // 2, y_offset + 8, st, 1)
        else:
            root = "MIDI %d" % self._root
            disp.draw_str(FONT_4X6, (128 - disp.str_width(FONT_4X6, root)) // 2, y_offset + 8, root, 1)
        badge = "LOOP" if self._loop else "1-SH"
        bw_t = disp.str_width(FONT_4X6, badge)
        if self._loop:
            disp.fill_rect(126 - bw_t - 2, y_offset + 1, bw_t + 3, 8, 1)
            disp.draw_str(FONT_4X6, 126 - bw_t, y_offset + 7, badge, 0)
        else:
            disp.draw_str(FONT_4X6, 126 - bw_t, y_offset + 8, badge, 1)

        disp.rect(bx, by, bw, bh, 1)
        self._draw_wave(disp, bx, by, bw, bh, self._filled_cols)

        # Footer: trim range + gain
        fy = 62
        disp.draw_str(FONT_4X6, 2, fy, "%s %.2f-%.2fs" % (t("sm_trim"), t0, t1), 1)
        g_txt = "x%.1f" % self._gain
        gw = disp.str_width(FONT_4X6, g_txt)
        disp.draw_str(FONT_4X6, 126 - gw, fy, g_txt, 1)
