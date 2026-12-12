# cynthia/instruments/dx7.py
# DX7 instrument for CYNTHIA.
#
# Port of ~/projects/synth/src/InstrumentDX7.cpp, extended with live 16-knob
# editing and full 6-operator editing in the instrument local-settings panel.
# DX7 patches live at AMY built-in patch numbers 128..255 (index + 128).
#
# AMY DX7 voice osc layout (see amy/amy/fm.py and amy/src/patches.h):
#   osc 0 = ALGO carrier/combiner (algorithm, feedback, pitch LFO, portamento)
#   osc 1 = LFO (wave, freq)
#   osc 2 = OP6, osc 3 = OP5, osc 4 = OP4, osc 5 = OP3, osc 6 = OP2, osc 7 = OP1

import math
import amy
import tulip
from ..patchdata import DX7_PATCHES, DX7_ALGOS

NUM_PATCHES = 128
SYNTH = 1
NUM_VOICES = 8
PATCH_OFFSET = 128

POT_NAMES = [
    "Algorithm",    # 0: 1..32
    "Feedback",     # 1: 0..7 (0..0.16)
    "Op Select",    # 2: OP1..OP6 (edit target for ops / quick op controls)
    "Op Level",     # 3: selected op output level
    "LFO Rate",     # 4: LFO Hz (0.1..25)
    "LFO Depth",    # 5: pitch LFO depth
    "Op Ratio",     # 6: selected op coarse/ratio
    "Mod Index",    # 7: global modulator level scale (brightness/cutoff feel)
    "Op Detune",    # 8: selected op fine detune
    "Attack",       # 9: envelope attack scale (or op R1)
    "Decay",        # 10: envelope decay scale (or op R2)
    "Sustain",      # 11: envelope sustain level (or op L3)
    "Release",      # 12: envelope release scale (or op R4)
    "Delay Lvl",    # 13: global echo level
    "Delay Time",   # 14: global echo time
    "Glide",        # 15: portamento (ms)
]

# Standard DX7 coarse ratios for quick musical selection (0..1 -> index).
_OP_RATIOS = (
    0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0, 7.0,
    8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 18.0, 20.0, 24.0,
)

_LFO_WAVES = (
    (amy.TRIANGLE, "Tri"),
    (amy.SAW_DOWN, "SawD"),
    (amy.SAW_UP, "SawU"),
    (amy.PULSE, "Sqr"),
    (amy.SINE, "Sin"),
    (amy.NOISE, "S&H"),
)


def _parse_wire_val(cmd, prefix):
    """Extract the value token after a single-letter wire code (e.g. 'I', 'b', 'o')."""
    # Walk top-level tokens respecting multi-char codes (i*, p*, G*, z*)
    i = 0
    n = len(cmd)
    while i < n:
        c = cmd[i]
        if c == 'Z':
            break
        j = i + 1
        # Skip second letter for two-letter codes
        if c in ('i', 'G', 'p', 'z') and j < n and cmd[j].isalpha():
            j += 1
        k = j
        while k < n and not cmd[k].isalpha():
            k += 1
        code = cmd[i:j]
        if code == prefix:
            return cmd[j:k]
        i = k
    return None


def _default_op(op_num):
    """Default state dict for DX7 operator `op_num` (1..6)."""
    # AMY osc index: OP6=2, OP5=3, OP4=4, OP3=5, OP2=6, OP1=7
    return {
        "op": op_num,
        "osc": 8 - op_num,
        "amp": 1.0,          # linear op amp (0..2.0)
        "base_amp": 1.0,     # original patch op amp (for Mod Index scaling)
        "ratio": 1.0,        # frequency ratio
        "detune": 0.0,       # fine detune (-0.05..+0.05 relative)
        "enabled": True,     # mute/unmute toggle
        "ams": 0.0,          # amp mod sensitivity (LFO -> op amp)
        # 4-stage DX7 EG: [t0, l0, t1, l1, t2, l2, t3, l3, t4, l4]
        "bp": [0, 0.0002, 10, 1.0, 200, 0.7, 500, 0.5, 150, 0.0002],
        "base_bp": [0, 0.0002, 10, 1.0, 200, 0.7, 500, 0.5, 150, 0.0002],
    }


class DX7Instrument:
    """DX7 instrument with 128 built-in patches (AMY patches 128-255),
    16 live front-panel knobs, and full 6-operator editor in local settings.

    Implements the PatchProvider protocol (§12.1):
        count() -> int
        name(i) -> str
        select(i) -> None
        current() -> int
    """

    def __init__(self):
        self.patch_index = 0
        self._started = False
        self._algo = 1
        self._feedback = 0.08          # 0..0.16 (DX7 0..7)
        self._lfo_rate = 5.0           # Hz
        self._lfo_wave_idx = 0         # index into _LFO_WAVES
        self._lfo_depth = 0.0          # pitch LFO coef (0..0.08)
        self._mod_index = 0.5          # 0..1 (0.5 = patch default, 0..2x scale)
        self._env_a = 0.5              # 0..1 scale around patch base (0.5 = 1x)
        self._env_d = 0.5
        self._env_s = 0.5
        self._env_r = 0.5
        self._delay_lvl = 0.0
        self._delay_time = 0.25
        self._glide = 0.0              # 0..1 portamento
        self._sel_op = 0               # 0..5 -> OP1..OP6
        self._ops = [_default_op(i + 1) for i in range(6)]

    # --- PatchProvider protocol (§12.1) ---

    def count(self):
        return NUM_PATCHES

    def name(self, i):
        if 0 <= i < len(DX7_PATCHES):
            return DX7_PATCHES[i][0]
        return "Patch %d" % i

    def select(self, i):
        self.set_patch(i)

    def current(self):
        return self.patch_index

    def _sync_from_amy(self):
        """Read live operator & algorithm state from AMY after loading a patch."""
        if self.patch_index < len(DX7_PATCHES):
            self._algo = DX7_PATCHES[self.patch_index][1]
        else:
            self._algo = 1
        self._feedback = 0.08
        self._lfo_rate = 5.0
        self._lfo_wave_idx = 0
        self._lfo_depth = 0.0
        self._mod_index = 0.5
        self._env_a = 0.5
        self._env_d = 0.5
        self._env_s = 0.5
        self._env_r = 0.5
        self._glide = 0.0
        self._ops = [_default_op(i + 1) for i in range(6)]

        if not hasattr(tulip, "amy_get_synth_commands"):
            return
        try:
            cmds = tulip.amy_get_synth_commands(SYNTH)
        except Exception:
            return
        for cmd in cmds:
            if not cmd:
                continue
            v_str = _parse_wire_val(cmd, 'v')
            if v_str is None:
                continue
            try:
                osc = int(v_str)
            except ValueError:
                continue
            if osc == 0:
                o_s = _parse_wire_val(cmd, 'o')
                if o_s:
                    try:
                        self._algo = max(1, min(32, int(o_s)))
                    except ValueError:
                        pass
                b_s = _parse_wire_val(cmd, 'b')
                if b_s:
                    try:
                        self._feedback = max(0.0, min(0.32, float(b_s)))
                    except ValueError:
                        pass
                f_s = _parse_wire_val(cmd, 'f')
                if f_s:
                    parts = f_s.split(',')
                    if len(parts) > 5 and parts[5]:
                        try:
                            self._lfo_depth = max(0.0, float(parts[5]))
                        except ValueError:
                            pass
            elif osc == 1:
                f_s = _parse_wire_val(cmd, 'f')
                if f_s:
                    parts = f_s.split(',')
                    if parts[0]:
                        try:
                            self._lfo_rate = max(0.1, min(30.0, float(parts[0])))
                        except ValueError:
                            pass
                w_s = _parse_wire_val(cmd, 'w')
                if w_s:
                    try:
                        w = int(w_s)
                        for wi, (wc, _wn) in enumerate(_LFO_WAVES):
                            if wc == w:
                                self._lfo_wave_idx = wi
                                break
                    except ValueError:
                        pass
            elif 2 <= osc <= 7:
                # osc 2 = OP6 (idx 5), ..., osc 7 = OP1 (idx 0)
                op_idx = 7 - osc
                op = self._ops[op_idx]
                a_s = _parse_wire_val(cmd, 'a')
                if a_s:
                    parts = a_s.split(',')
                    if parts[0]:
                        try:
                            op["amp"] = float(parts[0])
                            op["base_amp"] = op["amp"]
                        except ValueError:
                            pass
                    if len(parts) > 5 and parts[5]:
                        try:
                            op["ams"] = float(parts[5])
                        except ValueError:
                            pass
                r_s = _parse_wire_val(cmd, 'I')
                if r_s:
                    try:
                        op["ratio"] = max(0.05, float(r_s))
                    except ValueError:
                        pass
                bp_s = _parse_wire_val(cmd, 'A')
                if bp_s:
                    parts = bp_s.split(',')
                    if len(parts) >= 10:
                        bp = []
                        ok = True
                        for k in range(10):
                            try:
                                bp.append(int(float(parts[k])) if (k & 1) == 0 else float(parts[k]))
                            except ValueError:
                                ok = False
                                break
                        if ok:
                            op["bp"] = bp
                            op["base_bp"] = list(bp)

    def init(self):
        amy.send(synth=SYNTH, num_voices=NUM_VOICES,
                 patch=self.patch_index + PATCH_OFFSET)
        self._started = True
        self._sync_from_amy()

    def start(self):
        if not self._started:
            self.init()

    def stop(self):
        amy.send(synth=SYNTH, reset='')
        self._started = False

    def set_patch(self, idx):
        """Load a new patch by index (0-127)."""
        self.patch_index = idx % NUM_PATCHES
        if self._started:
            amy.send(synth=SYNTH, patch=self.patch_index + PATCH_OFFSET)
            self._sync_from_amy()
        else:
            self._algo = DX7_PATCHES[self.patch_index][1] if self.patch_index < len(DX7_PATCHES) else 1

    def get_patch_name(self):
        if self.patch_index < len(DX7_PATCHES):
            return DX7_PATCHES[self.patch_index][0]
        return "Patch %d" % self.patch_index

    def get_algo(self):
        """Live algorithm number (1-32), reflects live edits."""
        return self._algo

    def _carriers(self):
        if 1 <= self._algo <= 32:
            return DX7_ALGOS[self._algo - 1][2]
        return ()

    def _mod_scale(self):
        # _mod_index in [0..1]: 0 -> 0.0x, 0.5 -> 1.0x, 1.0 -> 2.5x
        if self._mod_index <= 0.5:
            return self._mod_index * 2.0
        return 1.0 + (self._mod_index - 0.5) * 3.0

    def _send_op_amp(self, op_idx):
        op = self._ops[op_idx]
        is_carrier = op_idx in self._carriers()
        amp = 0.0 if not op["enabled"] else op["amp"] * (1.0 if is_carrier else self._mod_scale())
        if amp > 4.0:
            amp = 4.0
        amy.send(synth=SYNTH, osc=op["osc"],
                 amp="%.4f,0,0,1,0,%.4f" % (amp, op["ams"]))

    def _send_op_ratio(self, op_idx):
        op = self._ops[op_idx]
        r = op["ratio"] * (1.0 + op["detune"])
        if r < 0.05:
            r = 0.05
        amy.send(synth=SYNTH, osc=op["osc"], ratio=round(r, 5))

    def _send_op_bp(self, op_idx):
        op = self._ops[op_idx]
        bp = op["bp"]
        s = "%d,%.4f,%d,%.4f,%d,%.4f,%d,%.4f,%d,%.4f" % (
            int(bp[0]), bp[1], int(bp[2]), bp[3],
            int(bp[4]), bp[5], int(bp[6]), bp[7],
            int(bp[8]), bp[9],
        )
        amy.send(synth=SYNTH, osc=op["osc"], bp0=s)

    def _send_all_op_amps(self):
        for i in range(6):
            self._send_op_amp(i)

    def _apply_env_scale(self, stage):
        """Scale Attack (t1), Decay (t2/t3), Sustain (l3), or Release (t4) across all 6 ops."""
        # Exponential time multiplier: 0 -> 0.1x, 0.5 -> 1.0x, 1.0 -> 8.0x
        for i in range(6):
            op = self._ops[i]
            base = op["base_bp"]
            bp = op["bp"]
            if stage == "a":
                mul = 2.0 ** ((self._env_a - 0.5) * 6.0)
                t1 = int(round(max(2, base[2]) * mul)) if self._env_a > 0.02 else 0
                bp[2] = min(15000, max(0, t1))
            elif stage == "d":
                mul = 2.0 ** ((self._env_d - 0.5) * 6.0)
                bp[4] = min(30000, max(0, int(round(max(10, base[4]) * mul))))
                bp[6] = min(30000, max(0, int(round(max(10, base[6]) * mul))))
            elif stage == "s":
                # Scale sustain level (l3 = bp[7])
                if self._env_s <= 0.5:
                    bp[7] = max(0.0002, base[7] * (self._env_s * 2.0))
                else:
                    f = (self._env_s - 0.5) * 2.0
                    bp[7] = base[7] + (1.0 - base[7]) * f
            elif stage == "r":
                mul = 2.0 ** ((self._env_r - 0.5) * 6.0)
                bp[8] = min(30000, max(5, int(round(max(20, base[8]) * mul))))
            self._send_op_bp(i)

    # --- User patch persistence (runtime §12) ---

    def save_patch_state(self):
        """Persist full DX7 state including live operator/algorithm edits."""
        return {
            "patch_index": self.patch_index,
            "algo": self._algo,
            "feedback": self._feedback,
            "lfo_rate": self._lfo_rate,
            "lfo_wave_idx": self._lfo_wave_idx,
            "lfo_depth": self._lfo_depth,
            "mod_index": self._mod_index,
            "glide": self._glide,
            "ops": [
                {
                    "amp": op["amp"],
                    "ratio": op["ratio"],
                    "detune": op["detune"],
                    "enabled": op["enabled"],
                    "ams": op["ams"],
                    "bp": list(op["bp"]),
                }
                for op in self._ops
            ],
        }

    def load_patch_state(self, state):
        """Restore a saved user DX7 patch and all operator edits."""
        if not state:
            return
        self.patch_index = state.get("patch_index", 0) % NUM_PATCHES
        if not self._started:
            self.init()
        else:
            amy.send(synth=SYNTH, patch=self.patch_index + PATCH_OFFSET)
            self._sync_from_amy()
        if "algo" in state:
            self._algo = max(1, min(32, int(state["algo"])))
            amy.send(synth=SYNTH, osc=0, algorithm=self._algo)
        if "feedback" in state:
            self._feedback = float(state["feedback"])
            amy.send(synth=SYNTH, osc=0, feedback=round(self._feedback, 4))
        if "lfo_wave_idx" in state:
            self._lfo_wave_idx = int(state["lfo_wave_idx"]) % len(_LFO_WAVES)
        if "lfo_rate" in state:
            self._lfo_rate = float(state["lfo_rate"])
            amy.send(synth=SYNTH, osc=1, wave=_LFO_WAVES[self._lfo_wave_idx][0],
                     freq=round(self._lfo_rate, 3))
        if "lfo_depth" in state:
            self._lfo_depth = float(state["lfo_depth"])
            amy.send(synth=SYNTH, osc=0, freq="0,1,0,1,0,%.4f" % self._lfo_depth)
        if "mod_index" in state:
            self._mod_index = float(state["mod_index"])
        if "glide" in state:
            self._glide = float(state["glide"])
            self._apply_glide()
        saved_ops = state.get("ops")
        if isinstance(saved_ops, list) and len(saved_ops) == 6:
            for i, sop in enumerate(saved_ops):
                if not isinstance(sop, dict):
                    continue
                op = self._ops[i]
                for k in ("amp", "ratio", "detune", "enabled", "ams"):
                    if k in sop:
                        op[k] = sop[k]
                if "bp" in sop and len(sop["bp"]) == 10:
                    op["bp"] = list(sop["bp"])
                    op["base_bp"] = list(sop["bp"])
                self._send_op_amp(i)
                self._send_op_ratio(i)
                self._send_op_bp(i)

    # --- 16-knob front-panel control ---

    def pot_name(self, channel):
        if 0 <= channel < len(POT_NAMES):
            if channel in (3, 6, 8):
                return "OP%d %s" % (self._sel_op + 1, ("Lvl", "Rat", "Det")[
                    0 if channel == 3 else (1 if channel == 6 else 2)])
            return POT_NAMES[channel]
        return "Pot %d" % channel

    def pot_display(self, channel, value=None):
        if channel == 0:
            return ("ALG %d" % self._algo, self._algo - 1, 32)
        if channel == 1:
            fb_step = min(7, max(0, int(round(self._feedback / 0.16 * 7.0))))
            return ("FB %d" % fb_step, fb_step, 8)
        if channel == 2:
            return ("OP %d" % (self._sel_op + 1), self._sel_op, 6)
        if channel == 6:
            r = self._ops[self._sel_op]["ratio"]
            return ("%.2gx" % r, 0, 0)
        return None

    def get_pot(self, channel):
        op = self._ops[self._sel_op]
        if channel == 0:
            return (self._algo - 1) / 31.0
        if channel == 1:
            return min(1.0, self._feedback / 0.16)
        if channel == 2:
            return self._sel_op / 5.0
        if channel == 3:
            return min(1.0, op["amp"] / 2.0)
        if channel == 4:
            return min(1.0, max(0.0, math.log(max(0.1, self._lfo_rate) / 0.1) / math.log(250.0)))
        if channel == 5:
            return min(1.0, self._lfo_depth / 0.08)
        if channel == 6:
            # Closest index in _OP_RATIOS
            best_i = 0
            best_d = 999.0
            for i, rv in enumerate(_OP_RATIOS):
                d = abs(rv - op["ratio"])
                if d < best_d:
                    best_d = d
                    best_i = i
            return best_i / float(len(_OP_RATIOS) - 1)
        if channel == 7:
            return self._mod_index
        if channel == 8:
            return min(1.0, max(0.0, (op["detune"] + 0.05) / 0.10))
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

    def _apply_glide(self):
        ms = 0 if self._glide < 0.02 else int(round(20.0 * (2.0 ** (self._glide * 6.5))))
        amy.send(synth=SYNTH, osc=0, portamento=ms)

    def update_pot(self, channel, value):
        if value < 0.0:
            value = 0.0
        elif value > 1.0:
            value = 1.0
        if channel == 0:
            new_algo = 1 + int(round(value * 31.0))
            if new_algo != self._algo:
                self._algo = new_algo
                amy.send(synth=SYNTH, osc=0, algorithm=self._algo)
                self._send_all_op_amps()
        elif channel == 1:
            self._feedback = value * 0.16
            amy.send(synth=SYNTH, osc=0, feedback=round(self._feedback, 4))
        elif channel == 2:
            self._sel_op = min(5, max(0, int(round(value * 5.0))))
        elif channel == 3:
            op = self._ops[self._sel_op]
            op["amp"] = value * 2.0
            op["enabled"] = True
            self._send_op_amp(self._sel_op)
        elif channel == 4:
            # Exponential 0.1..25 Hz
            self._lfo_rate = 0.1 * (250.0 ** value)
            amy.send(synth=SYNTH, osc=1, freq=round(self._lfo_rate, 3))
        elif channel == 5:
            self._lfo_depth = value * 0.08
            amy.send(synth=SYNTH, osc=0, freq="0,1,0,1,0,%.4f" % self._lfo_depth)
        elif channel == 6:
            idx = int(round(value * (len(_OP_RATIOS) - 1)))
            op = self._ops[self._sel_op]
            new_r = _OP_RATIOS[idx]
            if new_r != op["ratio"]:
                op["ratio"] = new_r
                self._send_op_ratio(self._sel_op)
        elif channel == 7:
            self._mod_index = value
            self._send_all_op_amps()
        elif channel == 8:
            op = self._ops[self._sel_op]
            op["detune"] = (value - 0.5) * 0.10
            self._send_op_ratio(self._sel_op)
        elif channel == 9:
            self._env_a = value
            self._apply_env_scale("a")
        elif channel == 10:
            self._env_d = value
            self._apply_env_scale("d")
        elif channel == 11:
            self._env_s = value
            self._apply_env_scale("s")
        elif channel == 12:
            self._env_r = value
            self._apply_env_scale("r")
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

    # --- Full 6-operator editor in Instrument Settings (local settings) ---

    def local_settings_rows(self):
        """DX7 algorithm, LFO, and per-operator full parameter editor rows."""
        op = self._ops[self._sel_op]
        bp = op["bp"]
        role = "CAR" if self._sel_op in self._carriers() else "MOD"
        fb_step = min(7, max(0, int(round(self._feedback / 0.16 * 7.0))))
        return [
            ("dx_algo",   "Algorithm", "%d" % self._algo),
            ("dx_fb",     "Feedback",  "%d/7" % fb_step),
            ("dx_lfo_w",  "LFO Wave",  _LFO_WAVES[self._lfo_wave_idx][1]),
            ("dx_op_sel", "Operator",  "OP%d %s" % (self._sel_op + 1, role)),
            ("dx_op_en",  "OP%d State" % (self._sel_op + 1), "ON" if op["enabled"] else "MUTE"),
            ("dx_op_lvl", "OP%d Level" % (self._sel_op + 1), "%d%%" % int(round(min(100, op["amp"] * 50.0)))),
            ("dx_op_rat", "OP%d Ratio" % (self._sel_op + 1), "%.3gx" % op["ratio"]),
            ("dx_op_det", "OP%d Detune" % (self._sel_op + 1), "%+.1f%%" % (op["detune"] * 100.0)),
            ("dx_op_ams", "OP%d LFO>A" % (self._sel_op + 1), "%d%%" % int(round(op["ams"] * 100.0))),
            ("dx_op_t1",  "OP%d Atk" % (self._sel_op + 1),   "%dms" % int(bp[2])),
            ("dx_op_l1",  "OP%d Peak" % (self._sel_op + 1),  "%d%%" % int(round(bp[3] * 100.0))),
            ("dx_op_t2",  "OP%d Dec1" % (self._sel_op + 1),  "%dms" % int(bp[4])),
            ("dx_op_l2",  "OP%d Lvl2" % (self._sel_op + 1),  "%d%%" % int(round(bp[5] * 100.0))),
            ("dx_op_t3",  "OP%d Dec2" % (self._sel_op + 1),  "%dms" % int(bp[6])),
            ("dx_op_l3",  "OP%d Sust" % (self._sel_op + 1),  "%d%%" % int(round(bp[7] * 100.0))),
            ("dx_op_t4",  "OP%d Rel" % (self._sel_op + 1),   "%dms" % int(bp[8])),
        ]

    @staticmethod
    def _step_time(ms, delta):
        """Logarithmic step for envelope time in ms (0..15000)."""
        ms = int(ms)
        if delta > 0:
            if ms < 10:
                return ms + 2
            if ms < 100:
                return ms + 10
            if ms < 500:
                return ms + 50
            if ms < 2000:
                return ms + 200
            return min(15000, ms + 500)
        else:
            if ms <= 10:
                return max(0, ms - 2)
            if ms <= 100:
                return max(0, ms - 10)
            if ms <= 500:
                return max(0, ms - 50)
            if ms <= 2000:
                return max(0, ms - 200)
            return max(0, ms - 500)

    def local_settings_step(self, key, delta):
        """Step one DX7 local/operator setting by `delta` (-1/+1)."""
        if not delta:
            return False
        op = self._ops[self._sel_op]
        bp = op["bp"]
        if key == "dx_algo":
            self._algo = ((self._algo - 1 + delta) % 32) + 1
            amy.send(synth=SYNTH, osc=0, algorithm=self._algo)
            self._send_all_op_amps()
            return True
        if key == "dx_fb":
            step = min(7, max(0, int(round(self._feedback / 0.16 * 7.0)) + delta))
            self._feedback = (step / 7.0) * 0.16
            amy.send(synth=SYNTH, osc=0, feedback=round(self._feedback, 4))
            return True
        if key == "dx_lfo_w":
            self._lfo_wave_idx = (self._lfo_wave_idx + delta) % len(_LFO_WAVES)
            amy.send(synth=SYNTH, osc=1, wave=_LFO_WAVES[self._lfo_wave_idx][0])
            return True
        if key == "dx_op_sel":
            self._sel_op = (self._sel_op + delta) % 6
            return True
        if key == "dx_op_en":
            op["enabled"] = not op["enabled"]
            self._send_op_amp(self._sel_op)
            return True
        if key == "dx_op_lvl":
            op["amp"] = max(0.0, min(2.0, round(op["amp"] + delta * 0.10, 2)))
            op["enabled"] = True
            self._send_op_amp(self._sel_op)
            return True
        if key == "dx_op_rat":
            # Step through _OP_RATIOS
            best_i = 0
            best_d = 999.0
            for i, rv in enumerate(_OP_RATIOS):
                d = abs(rv - op["ratio"])
                if d < best_d:
                    best_d = d
                    best_i = i
            ni = max(0, min(len(_OP_RATIOS) - 1, best_i + delta))
            op["ratio"] = _OP_RATIOS[ni]
            self._send_op_ratio(self._sel_op)
            return True
        if key == "dx_op_det":
            op["detune"] = max(-0.05, min(0.05, round(op["detune"] + delta * 0.005, 4)))
            self._send_op_ratio(self._sel_op)
            return True
        if key == "dx_op_ams":
            op["ams"] = max(0.0, min(1.0, round(op["ams"] + delta * 0.05, 2)))
            self._send_op_amp(self._sel_op)
            return True
        if key == "dx_op_t1":
            bp[2] = self._step_time(bp[2], delta)
            op["base_bp"][2] = bp[2]
            self._send_op_bp(self._sel_op)
            return True
        if key == "dx_op_l1":
            bp[3] = max(0.0002, min(1.0, round(bp[3] + delta * 0.05, 2)))
            op["base_bp"][3] = bp[3]
            self._send_op_bp(self._sel_op)
            return True
        if key == "dx_op_t2":
            bp[4] = self._step_time(bp[4], delta)
            op["base_bp"][4] = bp[4]
            self._send_op_bp(self._sel_op)
            return True
        if key == "dx_op_l2":
            bp[5] = max(0.0002, min(1.0, round(bp[5] + delta * 0.05, 2)))
            op["base_bp"][5] = bp[5]
            self._send_op_bp(self._sel_op)
            return True
        if key == "dx_op_t3":
            bp[6] = self._step_time(bp[6], delta)
            op["base_bp"][6] = bp[6]
            self._send_op_bp(self._sel_op)
            return True
        if key == "dx_op_l3":
            bp[7] = max(0.0002, min(1.0, round(bp[7] + delta * 0.05, 2)))
            op["base_bp"][7] = bp[7]
            self._send_op_bp(self._sel_op)
            return True
        if key == "dx_op_t4":
            bp[8] = self._step_time(bp[8], delta)
            op["base_bp"][8] = bp[8]
            self._send_op_bp(self._sel_op)
            return True
        return False

    def on_button(self, button_id):
        # Patch navigation is handled by the runtime (buttons 2/3).
        pass

    # --- Display UI (ported from InstrumentDX7::drawUI + draw_algo) ---

    def draw_ui(self, disp, y_offset):
        """Draw patch name (large) and the algorithm diagram."""
        from ..display import FONT_SPLEEN12X24

        # Patch name in FONT_SPLEEN12X24 matching InstrumentDX7::drawUI
        # setCursor(0, y_offset + 18) in C++
        patch_name = self.get_patch_name()
        disp.draw_str(FONT_SPLEEN12X24, 0, y_offset + 18, patch_name, 1)

        algo_num = self.get_algo()
        if 1 <= algo_num <= 32:
            top, bottom, carriers = DX7_ALGOS[algo_num - 1]
        else:
            top, bottom, carriers = [], [], ()
        self._draw_algo(disp, top, bottom, carriers, 9)

    def _draw_algo(self, disp, top_connections, bottom_connections, carriers, bottom_offset):
        from ..display import FONT_TENFATGUYS

        base_y = 63

        # 1. Draw operators (6 boxes, 16x16, spaced 21px).
        # In C++:
        # textCenteredAtX(u8g2, x_0+8, y_0 + 13, buffer) in u8g2_font_tenfatguys_tf
        # if is_carrier: drawBox with XOR mode (color=2)
        # else: drawFrame
        for op in range(6):
            x_0 = 2 + op * 21
            w = 16
            h = 16
            y_0 = base_y - bottom_offset - h

            num = str(op + 1)
            num_w = disp.str_width(FONT_TENFATGUYS, num)
            text_x = x_0 + 8 - num_w // 2
            text_y = y_0 + 13

            is_carrier = op in carriers
            if is_carrier:
                # Fill box white, draw black number on top
                disp.fill_rect(x_0, y_0, w, h, 1)
                disp.draw_str(FONT_TENFATGUYS, text_x, text_y, num, 0)
            else:
                disp.rect(x_0, y_0, w, h, 1)
                disp.draw_str(FONT_TENFATGUYS, text_x, text_y, num, 1)
        # 2. Top connections (modulator outputs above the operators).
        for a, b in top_connections:
            x_a = 2 + a * 21
            y_hline = base_y - bottom_offset - 16 - 4

            disp.vline(x_a + 8, y_hline, 3, 1)

            if a != b:
                x_b = 2 + b * 21
                disp.vline(x_b + 8, y_hline, 3, 1)
                start_x = min(x_a, x_b)
                width = abs(x_b - x_a) + 1
                disp.hline(start_x + 8, y_hline, width, 1)
            else:
                # Feedback loop
                disp.hline(x_a + 17, base_y - bottom_offset - 8, 2, 1)
                disp.vline(x_a + 18, y_hline, 12, 1)
                disp.hline(x_a + 8, y_hline, 11, 1)

        # 3. Bottom connections (carrier outputs below the operators).
        for a, b in bottom_connections:
            x_a = 2 + a * 21
            y_hline = base_y - bottom_offset + 3

            disp.vline(x_a + 8, y_hline - 2, 3, 1)

            if a != b:
                x_b = 2 + b * 21
                disp.vline(x_b + 8, y_hline - 2, 3, 1)
                start_x = min(x_a, x_b)
                width = abs(x_b - x_a) + 1
                disp.hline(start_x + 8, y_hline, width, 1)
            else:
                # Feedback loop
                disp.hline(x_a + 17, base_y - bottom_offset - 8, 2, 1)
                disp.vline(x_a + 18, y_hline - 12, 12, 1)
                disp.hline(x_a + 8, y_hline, 11, 1)