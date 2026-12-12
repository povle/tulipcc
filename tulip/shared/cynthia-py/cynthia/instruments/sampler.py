# cynthia/instruments/sampler.py
# Sampler instrument for CYNTHIA.
#
# Port of ~/projects/synth/src/InstrumentSampler.cpp, with one deliberate
# difference: the capture happens in C (cynthia_mic.c, because the mic is on its
# own I2S bus that AMY's single-pin-set config cannot reach), but the sample is
# loaded through AMY's *Python* sampler API - `amy.load_sample_bytes` - rather
# than the Arduino's `pcm_load`. That API handles the wire framing, the preset
# numbering and the loop points for us.
#
# Controls (matching the Arduino):
#   knob 1 -> gain 0..7x            (AMY synth volume)
#   knob 2 -> trim start 0..90%     (reloads after the knob stops)
#   knob 3 -> trim end 10..100%
#   button 2 -> record
#
# The sample plays pitched across the keyboard on synth 3, at preset 1024 with C4
# as its root note - the Arduino uses the same values, and 1024 is the first
# user PCM preset in AMY.

import time

import amy
import tulip

SYNTH = 1              # MIDI ch 1 so the 28-key keyboard plays the sample directly
PRESET = 1024          # first user PCM preset (AMY loads here)
NUM_VOICES = 8
ROOT = 60              # C4: the recorded pitch, as the Arduino assumes
MIC_RATE = 44100
DEFAULT_SECONDS = 2
GAIN_MAX = 7.0
TRIM_DEBOUNCE_MS = 150
RECORD_BUTTON = 2

class SamplerInstrument:
    """Records the mic into AMY's memory PCM and plays it across the keys.

    Implements the PatchProvider protocol (§12.1): count/name/select/current.
    There is one "patch", the recording.
    """

    def __init__(self):
        self.patch_index = 0
        self._started = False
        self._buf = None            # recorded PCM (16-bit mono LE), kept for trims
        self._length = 0            # samples
        self._rate = MIC_RATE
        self._gain = 3.5
        self._trim_start = 0.0
        self._trim_end = 1.0
        self._trim_pending = False
        self._trim_time = 0
        self._recording = False
        self._rec_sec = DEFAULT_SECONDS
        self._loop = False
        self._glide = 0.0
        self._peaks = None          # 120-column normalized peak envelope for waveform
        self._status = "BTN2: Record"
    # --- PatchProvider (§12.1) ---

    def count(self):
        return 1

    def name(self, i):
        if self._length:
            return "Sample %.1fs" % (self._length / float(self._rate))
        return "Sampler"

    def current(self):
        return 0

    def select(self, i):
        # One patch: re-selecting just re-points the synth at the sample.
        self._setup_synth()

    # --- lifecycle ---

    def start(self):
        self._started = True
        self._setup_synth()

    def stop(self):
        self._started = False
        try:
            amy.send(synth=SYNTH, vel=0.0)
        except Exception:
            pass

    def _setup_synth(self):
        """Point synth 1 at the sample so the keyboard plays it pitched."""
        try:
            amy.send(osc=0, wave=amy.PCM, preset=PRESET)
            amy.send(synth=SYNTH, patch=PRESET, num_voices=NUM_VOICES,
                     volume=self._gain)
            if self._glide >= 0.02:
                ms = int(round(20.0 * (2.0 ** (self._glide * 6.5))))
                amy.send(synth=SYNTH, osc=0, portamento=ms)
        except Exception as e:
            print("sampler: synth setup failed:", e)
    # --- recording ---

    def record(self, seconds=DEFAULT_SECONDS):
        """Capture `seconds` from the mic and load it as the sample."""
        if not hasattr(tulip, "cynthia_mic_record"):
            self._status = "no mic support in this build"
            return 0
        self._recording = True
        self._status = "recording..."
        try:
            n = tulip.cynthia_mic_record(int(seconds))
            buf = tulip.cynthia_mic_bytes() if n else None
        except Exception as e:
            self._recording = False
            self._status = "mic failed"
            print("sampler: mic capture failed:", e)
            return 0
        self._recording = False
        if not n or not buf:
            self._status = "captured nothing (mic wired?)"
            return 0
        info = None
        try:
            info = tulip.cynthia_mic_info()
        except Exception:
            pass
        if info and info[1]:
            self._rate = info[1]
        self._buf = buf
        self._length = n
        self._trim_start = 0.0
        self._trim_end = 1.0
        self._peaks = self._compute_peaks(buf, n, 120)
        self._load()
        self._status = "%.2fs READY" % (n / float(self._rate))
        return n

    @staticmethod
    def _compute_peaks(buf, n_samples, cols=120):
        """Downsample 16-bit mono LE PCM into `cols` peak bars (0..1)."""
        if not buf or n_samples <= 0:
            return None
        out = []
        step = max(1, n_samples // cols)
        # Sample at most 16 points per column to keep it instant in MicroPython
        sub = max(1, step // 16)
        max_p = 1
        raw_p = []
        for c in range(cols):
            s0 = c * step
            s1 = min(n_samples, s0 + step)
            pk = 0
            for idx in range(s0, s1, sub):
                o = idx * 2
                v = buf[o] | (buf[o + 1] << 8)
                if v >= 0x8000:
                    v = 0x10000 - v
                if v > pk:
                    pk = v
            raw_p.append(pk)
            if pk > max_p:
                max_p = pk
        inv = 1.0 / float(max_p)
        for pk in raw_p:
            out.append(pk * inv)
        return out

    def _load(self):
        """(Re)load the trimmed region into AMY's memory PCM."""
        if not self._buf or not self._length:
            return
        ls = int(self._trim_start * self._length)
        le = int(self._trim_end * self._length)
        if le <= ls:
            le = min(self._length, ls + 1)
        n_trim = le - ls
        try:
            # 16-bit mono little-endian, so two bytes per sample.
            amy.load_sample_bytes(self._buf[ls * 2:le * 2], preset=PRESET,
                                  midinote=ROOT,
                                  loopstart=0,
                                  loopend=n_trim if self._loop else 0,
                                  sr=self._rate)
        except Exception as e:
            self._status = "load failed"
            print("sampler: load_sample_bytes failed:", e)
            return
        self._setup_synth()
    def _maybe_reload(self):
        """Reload a trimmed region once the knob has been still for a moment.

        Trims are destructive - the whole sample is re-sent over the wire - so
        reloading on every knob step would flood AMY and the poll. The Arduino
        debounces the same way (TRIM_DEBOUNCE_MS)."""
        if not self._trim_pending:
            return
        if time.ticks_diff(time.ticks_ms(), self._trim_time) < TRIM_DEBOUNCE_MS:
            return
        self._trim_pending = False
        self._load()

    # --- knobs ---

    def update_pot(self, channel, value):
        self._maybe_reload()
        if channel == 0:
            self._gain = value * GAIN_MAX
            try:
                amy.send(synth=SYNTH, volume=self._gain)
            except Exception:
                pass
        elif channel == 1:
            self._trim_start = min(self._trim_end - 0.02, value * 0.9)
            if self._trim_start < 0.0:
                self._trim_start = 0.0
            self._trim_pending = True
            self._trim_time = time.ticks_ms()
        elif channel == 2:
            self._trim_end = max(self._trim_start + 0.02, 0.1 + value * 0.9)
            if self._trim_end > 1.0:
                self._trim_end = 1.0
            self._trim_pending = True
            self._trim_time = time.ticks_ms()
        elif channel == 15:
            self._glide = value
            ms = 0 if value < 0.02 else int(round(20.0 * (2.0 ** (value * 6.5))))
            try:
                amy.send(synth=SYNTH, osc=0, portamento=ms)
            except Exception:
                pass

    def pot_name(self, channel):
        if channel == 0:
            return "Gain"
        if channel == 1:
            return "Trim In"
        if channel == 2:
            return "Trim Out"
        if channel == 15:
            return "Glide"
        return "Ch %d" % channel

    def get_pot(self, channel):
        """Parameter read-back, so the header shows the real value."""
        if channel == 0:
            return self._gain / GAIN_MAX
        if channel == 1:
            return self._trim_start / 0.9
        if channel == 2:
            return (self._trim_end - 0.1) / 0.9
        if channel == 15:
            return self._glide
        return None

    def local_settings_rows(self):
        return [
            ("sm_rec",  "Record",   "Go"),
            ("sm_len",  "Rec Len",  "%ds" % self._rec_sec),
            ("sm_loop", "Loop",     "On" if self._loop else "Off"),
        ]

    def local_settings_step(self, key, delta):
        if key == "sm_rec":
            self.record(self._rec_sec)
            return True
        if key == "sm_len" and delta:
            self._rec_sec = max(1, min(5, self._rec_sec + delta))
            return True
        if key == "sm_loop":
            self._loop = not self._loop
            if self._length:
                self._load()
            return True
        return False

    # --- buttons ---

    def on_button(self, button_id):
        if button_id == RECORD_BUTTON:
            self.record(self._rec_sec)
            return True
        return False

    # --- display ---

    def draw_ui(self, disp, y_offset):
        """Waveform preview + trim window + gain/duration footer."""
        from ..display import FONT_5X7, FONT_4X6
        try:
            self._maybe_reload()
        except Exception:
            pass
        # Top status strip inside content area (y = 12..21)
        if self._recording:
            disp.fill_rect(2, y_offset + 1, 124, 9, 1)
            txt = "REC %ds..." % self._rec_sec
            tw = disp.str_width(FONT_5X7, txt)
            disp.draw_str(FONT_5X7, max(4, (128 - tw) // 2), y_offset + 8, txt, 0)
        else:
            st = disp.fit_text(FONT_5X7, self._status, 92)
            disp.draw_str(FONT_5X7, 2, y_offset + 8, st, 1)
            mode_tag = "LOOP" if self._loop else "1-SH"
            mw = disp.str_width(FONT_4X6, mode_tag)
            disp.draw_str(FONT_4X6, 126 - mw, y_offset + 8, mode_tag, 1)

        # Waveform / trim box (y = 24..51, height 28, x = 2..125, inner width 120)
        bx, by, bw, bh = 2, y_offset + 12, 124, 28
        disp.rect(bx, by, bw, bh, 1)
        mid_y = by + bh // 2
        if self._length and self._peaks:
            ix = bx + 2
            iw = 120
            a = int(iw * self._trim_start)
            b = int(iw * self._trim_end)
            # Draw waveform bars; kept region solid, trimmed tails dotted
            for c in range(iw):
                h = max(1, int(self._peaks[c] * (bh // 2 - 2)))
                if a <= c <= b:
                    disp.vline(ix + c, mid_y - h, h * 2 + 1, 1)
                elif (c & 1) == 0:
                    disp.pixel(ix + c, mid_y, 1)
            # Trim markers
            disp.vline(ix + a, by + 1, bh - 2, 1)
            disp.vline(ix + min(iw - 1, b), by + 1, bh - 2, 1)
        else:
            disp.hline(bx + 2, mid_y, bw - 4, 1)
            hint = "BTN2 to record"
            hw = disp.str_width(FONT_4X6, hint)
            disp.draw_str(FONT_4X6, (128 - hw) // 2, mid_y - 3, hint, 1)

        # Footer: Gain | Kept duration
        fy = 62
        disp.draw_str(FONT_4X6, 2, fy, "GAIN %.1fx" % self._gain, 1)
        if self._length:
            kept_s = (self._trim_end - self._trim_start) * self._length / float(self._rate)
            rt = "%.2fs" % kept_s
            rw = disp.str_width(FONT_4X6, rt)
            disp.draw_str(FONT_4X6, 126 - rw, fy, rt, 1)
        else:
            rt = "%ds MAX" % self._rec_sec
            rw = disp.str_width(FONT_4X6, rt)
            disp.draw_str(FONT_4X6, 126 - rw, fy, rt, 1)
