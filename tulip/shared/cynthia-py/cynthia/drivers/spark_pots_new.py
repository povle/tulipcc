# cynthia/drivers/spark_pots_new.py
# Spark pot board (new) driver (§10.2).
#
# Port of /Users/pasha/projects/synth/angle_test/angle_test.ino (the working
# Arduino prototype).
#
# Hardware:
#   - 16 endless (360 deg) pots (Alps RDC803101A), each with TWO wipers
#     (phases) offset 180 deg. Each wiper spans 340 deg of electrical travel;
#     together they cover the full 360 deg. Absolute angle is recovered by
#     mapping each wiper to its 340 deg segment and picking/averaging the one
#     outside its end-of-travel dead zone.
#   - 74HC393D 4-bit counter drives the address lines of TWO multiplexers.
#     The muxes are wired differently, so at a given counter address the two
#     ADC channels come from DIFFERENT sensors:
#       mux_0 (-> MCP3002 CH0, phase 0): addr 0..15 = sensors 8,7,6,5,4,3,2,1,16,15,14,13,12,11,10,9
#       mux_1 (-> MCP3002 CH1, phase 1): addr 0..15 = sensors 1,2,3,4,5,6,7,8,16,15,14,13,12,11,10,9
#     Therefore the full 16-address cycle is scanned and stored first, and
#     angles are computed afterwards.
#   - MCP3002 2-ch 10-bit ADC over hardware SPI (GPIO matrix, §3.1).
#   - 16 NeoPixels under the pots (SK6812 mini), driven from the parameter
#     values: one LED per pot, white with brightness proportional to the value.
#     Config (daughterboard.json, "leds"):
#       pin         slot pin letter (E = GPIO12)
#       count       number of LEDs (16)
#       bpp         3 = RGB (GRB), 4 = RGBW (GRBW) - an RGBW part MUST say 4 or
#                   its W die never lights
#       brightness  ceiling 0..1 (default 0.30: 16 white LEDs at full are ~1A,
#                   and the strip shares a supply with the ADC and the DAC)
#       timing      SK6812 bit timing ns (T0H, T0L, T1H, T1L), default
#                   (300, 900, 600, 600); pass 1 for the driver's WS2812B set
#       mode        "white" (level -> brightness), "hue", "manual"
#
# Slot pin assignments (from angle_test.ino / Board.h, slot 2):
#   IO_A_2 = ADDR_CLK             -> slot pin A  (net name on the board)
#   IO_G_2 = ADDR_SHDN            -> slot pin G  (board's net name; the driver
#                                   drives it as an active-HIGH reset: idle 0,
#                                   10us high = address 0)
#   IO_B_2 = MCP3002 DIN  (MOSI)  -> slot pin B
#   IO_C_2 = MCP3002 DOUT (MISO)  -> slot pin C
#   IO_D_2 = MCP3002 CLK  (SCK)   -> slot pin D
#   IO_F_2 = MCP3002 ~CS          -> slot pin F
# Slot 1 (0-based) = mainboard DB_2 = GPIO48/47/21/11/12/13/14 for A..G
# (tulip/amyboard/boards/CYNTHIA/pins.h). Nothing else claims A or G: the pot
# board's own NeoPixels are on E, and spark_main lives on slot 0.
#
# §8 discipline: hardware SPI, pre-allocated buffers, zero allocation in the
# scan path, paced by the caller (never busy-loop).

import machine
import array
import time

NUM_POTS = 16

# Measured across mid-track pots on the CYNTHIA panel: mean |raw0 - raw1| =
# 548.2 counts -> 336.0 deg electrical span (RMS wiper agreement 0.66 deg vs
# 2.29 deg at the nominal 340 deg). The two wipers are offset 180 deg.
WIPER_RANGE_DEG = 336.0
# Raw-counts threshold for rail deadzone (outer ~33 deg of each wiper's track).
DEADZONE_RAW = 100
# Partner deadzone sits at raw 475..548 (~156..180 deg); +-75 counts (~25 deg)
# margin gives [400..623]. Whenever one wiper is inside this band, its partner
# is in its open-circuit deadzone (railed OR floating mid-range, e.g. P06/P09).
CENTER_LO = 400
CENTER_HI = 623

# How closely the two wiper estimates must agree to be distance-blended.
AVG_DEG = 12.0

# Disagreement threshold for fallback pair check outside center zones.
MISPAIR_DEG = 45.0

def _wiper_dist(raw):
    """Distance from a wiper's own end of travel, in counts (0..511).

    Each wiper's track is 340 deg long, so its dead zones are at raw near 0 and
    near 1023 and BOTH ends matter. Measuring from one end only made a wiper
    sitting just off raw=0 look maximally safe and win the tie.
    """
    other = 1023 - raw
    return raw if raw < other else other

# While BOTH wipers are on-track they describe the same physical angle, 180 deg
# apart, so their two estimates must agree. Mechanical play and wiper tolerance
# are a few degrees; a disagreement of tens of degrees means the channels are
# reading different sensors (bad mux address bit, floating/crosstalk channel,
# broken wiper). Such samples are rejected rather than reconciled into a
# plausible but wrong angle, which is what made a bad pot jump.
#
# Done in the ANGLE domain on purpose: the raw-count relationship is +-541.6
# depending on which side of the wrap the wiper is on, so a modulo-1023 test is
# wrong near 0/360.
# 20 deg: above the measured noise/spike amplitude so a normal turn is never
# falsely rejected, far below the 140-175 deg disagreement a genuinely
# mis-paired channel shows.
PAIR_TOL_DEG = 20.0

# A counter that gains or loses a step shifts every later address in that scan,
# so the data stored for sensor N actually belongs to a neighbour. Which way it
# goes is diagnostic, and the two muxes being wired in different orders is what
# makes it readable:
#
#   extra step, mid-sweep  -> pots 10..16 ALL show the previous pot's value
#   missed step, mid-sweep -> pots 10..16 ALL show the next pot's value
#   either, at the SWEEP START -> a MIXED pattern (some pots show the previous
#                              neighbour, some the next, some unchanged)
#
# (Measured, not assumed - see the harness notes in PORT_NOTES.md.)
# Because the two muxes disagree for addresses 0..7, one shifted address
# mis-pairs the sensors it touches there, so a slip that starts in the first
# half shows up as several inconsistent pairs at once - a far louder signal than
# the single-pair noise the per-pot check deals with. Above this many bad pairs
# the whole scan is treated as address-corrupt and thrown away rather than
# allowed to poison the values.
SHIFT_BAD_PAIRS = 3
SCAN_RETRIES = 3

# Hard cap on how long the on-device self-test may block. One raw sweep is ~3ms
# at the default 100us mux settle, but mux_settle and spi_baud are both tunable
# at runtime and the settle dominates: at 1000us settle + 100kHz SPI a sweep is
# ~22ms, and a hand-set settle of tens of ms turns the whole test into minutes
# of silence that looks exactly like a hang. The test therefore scales its own
# work down to fit, and refuses outright if even the minimum cannot fit.
SELFTEST_BUDGET_MS = 2000
SELFTEST_MIN_SWEEPS = 4

# A mux settle this long is a misconfiguration, not a setting: a sweep is 16
# addresses, so 5ms each already costs ~80ms per sweep and cannot keep up with
# the 20ms scan period - and the self-test would spend seconds discovering that.
# Checked before ANY hardware access (even the calibration sweep).
SETTLE_SANE_US = 5000

# The pair check cannot see a slip in the SECOND half of the sweep: for
# addresses 8..15 both muxes select the same sensor (see MUX0_MAP/MUX1_MAP), so
# a one-step shift still yields a perfectly consistent pair - it is just filed
# under the neighbouring pot, which is exactly the "value jumps to the previous
# pot" symptom. Those addresses are therefore re-read and compared.
VERIFY_TOL_RAW = 30
VERIFY_BAD_MAX = 1
# Mux/counter settle times (from the prototype).
# Mux/analog settle after the counter moves. 74HC4051-class propagation is
# ~100ns and the source RC ~0.2us, so 100us was ~300x margin; 25us is still ~80x
# and saves 1.2ms across the 16 addresses.
MUX_SETTLE_US = 25

# How many of the 16 sensors must show a sane wiper pair on the C sweep's first
# run before the driver trusts it. A wrong SPI mode or pin mapping gives garbage
# everywhere; pots parked at a rail legitimately fail, so this is deliberately
# loose - it is a "did the bus come up" check, not a health check.
C_SWEEP_MIN_VALID = 8
# Time between the dummy and the real conversion. The dummy exists because the
# MCP3002's sample cap holds the PREVIOUS channel's voltage; the cap is ~20pF and
# the pot source ~10k, so it recharges in ~0.2us. 20us was 100x margin; 5us is
# still 25x and the dummy itself is a full conversion of settling.
ADC_SETTLE_US = 5

# Minimum gap between full scans, MEASURED rather than assumed.
#
# The whole CYNTHIA UI - input, display AND this scan - runs as one Python
# sequencer callback in the one MicroPython task (cynthia/runtime.py:903), so
# the budget is shared and every millisecond here is taken from the UI. Measured
# with the poll stopped: a sweep is 11.8ms (16 x (2 x 273us ADC reads + 146us
# counter pulse)). At the old 20ms period that was 59% of the task, against the
# UI poll's own 14.8ms per frame - ~103% together, i.e. saturated, which is why
# the panel felt sluggish and why anything added here (the read-repair logic)
# made it worse.
#
# 33ms (30Hz). A full sweep is 16 addresses x (settle + dummy + real) = ~12ms
# measured on the panel, so the rate is set by the sweep, not by taste: 20ms
# would be ~59% of the CPU and the UI poll's own 14.8ms per frame adds ~44%,
# i.e. saturated - which is why the panel went sluggish at 50Hz before. All 16
# pots are populated, so there is no cheap subset to sweep. Going faster needs
# the sweep in C (32 SPI transactions at hardware speed ~3.5ms) rather than
# stealing from the UI. Runtime-tunable via rt.set_pot_scan_rate().
SCAN_PERIOD_MS = 33

# Auto-pacing. A fixed period cannot be right for every build: the sweep is
# whatever MicroPython + the SPI path cost on THIS board, and that has varied by
# an order of magnitude (a PM-enabled build made it look like 3.5s). So the
# driver times its own sweep and paces at AUTO_PACE_FACTOR x that: half the
# thread, whatever the absolute number is. That is the fastest the pots can go
# without starving the UI draw they share a thread with. set_scan_period() still
# overrides it explicitly (and disables auto).
AUTO_PACE_FACTOR = 2.0
MIN_SCAN_PERIOD_MS = 8
MAX_SCAN_PERIOD_MS = 50

# Hot-pot polling. A full sweep costs ~7ms because it visits all 16 addresses;
# polling ONE pot costs ~0.4ms because it seeks to just its two addresses. So a
# pot that is being turned does not have to share the budget with 15 still ones:
# while any pot is hot, poll those at HOT_SCAN_PERIOD_MS and sweep everything
# else at IDLE_SCAN_PERIOD_MS. A still pot cannot be missed at the slower rate -
# the deadband means nothing happens until it moves - and the 40ms sweep is what
# notices it starting to.
# How long the boot sweep holds at full brightness before the parameters take
# the strip over. Long enough to read as "it is up", short enough not to delay
# anything visible.
BOOT_HOLD_MS = 700
HOT_MS = 250                  # how long a pot stays hot after its last movement
# 2ms, not 3: a single-pot poll costs ~0.4ms, so this is ~20% of the thread, and
# the point is SAMPLES PER DEGREE. The angle noise is per sample, so more samples
# across a given amount of travel averages it down - which is what linearity at
# high speed needs. (Raising the deadband cannot do that; it only adds lag.)
HOT_SCAN_PERIOD_MS = 2        # ~500Hz for the pot in your hand
IDLE_SCAN_PERIOD_MS = 40      # full sweep cadence while something is hot
# Brightness ceiling for the per-pot LEDs, 0..1 of full white.
#
# One SK6812 at 5V full white draws ~60mA (three dies) or ~20mA on its W die, so
# sixteen of them is ~1A at full tilt - far more than this board's 3V3/5V rails
# want to supply from the panel, and enough to brown out the ADC next to them.
# 0.30 gives a clearly readable white at ~290mA (or ~96mA on RGBW W dies) while
# leaving the supply alone. Runtime-tunable via set_led_max().
LED_WHITE_MAX = 0.30

# NeoPixel bit timing (T0H, T0L, T1H, T1L) in nanoseconds.
#
# The frozen neopixel driver's `timing=1` is WS2812B: (400, 850, 800, 450). The
# strip here is SK6812 mini, which specifies T1H = 600ns +-150, so an 800ns
# high is ABOVE its upper bound - out of spec, and the kind of marginal thing
# that works on the bench and glitches once the ribbon warms up. SK6812 also
# tolerates a 400ns T0H fine, so its own numbers are safe for both parts.
LED_TIMING = (300, 900, 600, 600)

# Endless knobs: rotation is reported as DELTAS, not an absolute position.
#
# Absolute mapping is wrong for a 360-degree pot on an absolute parameter: the
# knob's physical angle has nothing to do with the patch's value, so touching it
# snapped the parameter to the knob, and turning past the wrap point slammed it
# from max to min. Deltas fix both: the value only moves by the amount the knob
# turns.
#
# Emitted in 2-degree steps. That is the hysteresis that keeps ADC/wiper noise
# from accumulating into a slow drift while the knob sits still: the anchor only
# advances when a step is emitted, so noise below the threshold is discarded
# rather than integrated.
# Measured on the sample board: the raw counts drift about +-10 (3.3 deg), so
# peak-to-peak is ~6.6 deg. A 5 deg threshold sat inside that and emitted
# spurious deltas while the knobs were untouched; 7 deg clears it while still
# tracking a 90-degree turn to within 0.001 turns. Lower this
# (rt.set_pot_deadband) once the panel is reflowed if the signal is clean -
# every degree here is one degree of end-of-turn lag.
# 7 deg was the bar chosen when 5 deg was measured to sit inside the +-3.3 deg
# noise and emitted spurious deltas with nothing touched. That measurement is
# STALE: it predates the median-of-3 filter, the widened wiper deadzone and the
# read-repair/mispair work, after which the panel reports the signal as much
# steadier. 5 deg is the new still bar, which needs the untouched signal under
# ~2.5 deg peak-to-peak: the harness shows +-3.3 deg (the OLD measured noise)
# still leaks through 5 and through 4. If the knobs drift untouched, raise it
# with rt.set_pot_deadband(); if they are rock steady, 4 works.
#
# It is, however, pure lag while the knob IS moving: a hand at a comfortable
# 120 deg/s crosses 7 deg in 58ms, so the parameter advanced only every second
# or third scan and stepped instead of following the hand (reported as
# "choppy"). So the bar drops to DELTA_DEADBAND_MOVING_DEG once a turn is under
# way, until the knob has been quiet for MOVING_HOLD_SCANS.
# Tunable at runtime with rt.set_pot_deadband_moving().
#
# It must stay ABOVE the noise, though. 2 deg was tried on the theory that noise
# no longer matters while moving - it does: the +-3.3 deg noise ADDS to the real
# movement, and a sub-noise bar emits the noise as movement, so a SLOW turn
# gained rotation (fewer degrees for a full parameter sweep) while a fast one
# did not, because there the real movement swamps it. Measured: 2 deg gave 58%
# emitted-per-travel on a slow turn against 93% on a fast one. 4 deg is above
# the noise and still half the lag of the still bar.
DELTA_DEADBAND_DEG = 4.5
DELTA_DEADBAND_MOVING_DEG = 0.9
MOVING_HOLD_SCANS = 4

# Rotation per scan that no hand can produce: 90 deg in a 20ms scan is 12.5
# turns/second. Anything bigger is a sensing glitch (typically the two wipers
# being reconciled 180 degrees apart), so it is dropped and counted instead of
# slammed into a parameter. `debug()` exposes the count.
#
# 90 deg is the FLOOR: the real limit scales with the time since the last
# committed sample (GLITCH_DEG_PER_S), because a fixed bar is wrong whenever the
# scan is slower than assumed - it was written for 20ms, the scan ran at 33ms
# for a while, and the UI poll can delay a scan further. At 33ms, 90 deg is only
# 2.7 turns/s, so a quick flick tripped it and the sample was DISCARDED with the
# value held - a whole turn silently lost, which is what "it skips a turn when
# turned quickly" was.
GLITCH_DEG = 90.0
GLITCH_DEG_PER_S = 3000.0   # 8.3 turns/second, beyond any hand

# A jump that REVERSES the direction the knob was moving is held to a much
# tighter bar than one that continues it. A hand cannot reverse at the speed a
# wiper artifact can: a real reversal starts from near zero, so at a 16ms scan
# even 5 turns/second is ~29 deg. Without this, a wiper artifact of up to 90 deg
# in the opposite direction passed the guard and became real parameter movement
# - which is how a rapid turn still ended up going the wrong way.
REVERSE_GLITCH_DEG = 30.0

# Deadband applied to movement AGAINST the last emitted direction. Noise is
# symmetric, so on a very fast turn (6 deg per 3ms poll) a +-3.3 deg excursion
# can sum with the noise to cross a 4 deg bar the wrong way and show as a tiny
# inversion. Requiring 12 deg to reverse cannot be reached by noise, and a real
# reversal accumulates that within a few polls (3ms each), so it costs a few
# milliseconds and nothing else.
REVERSE_DEADBAND_DEG = 12.0


def _median3(a, b, c):
    """Median of three, tolerating missing history (None -> return c).

    A single corrupted ADC read is the dominant failure on this board (a stale
    wiper count, or both channels railed for one scan). The median of the last
    three samples discards it without adding latency to real movement: a ramp
    passes through unchanged, a one-sample spike disappears.
    """
    if a is None or b is None:
        return c
    if a > b:
        a, b = b, a
    if b > c:
        b = c
    if a > b:
        b = a
    return b


def _ticks_diff(a, b):
    """Wrap-safe tick difference."""
    return time.ticks_diff(a, b)


def _circ_diff(a, b):
    """Shortest angular distance between two angles in degrees (0..180)."""
    d = (a - b) % 360.0
    if d > 180.0:
        d = 360.0 - d
    return d

# MUX0_MAP[addr] = sensor number (1-based) routed to MCP3002 CH0 (phase 0)
# MUX1_MAP[addr] = sensor number (1-based) routed to MCP3002 CH1 (phase 1)
MUX0_MAP = (8, 7, 6, 5, 4, 3, 2, 1, 16, 15, 14, 13, 12, 11, 10, 9)
MUX1_MAP = (1, 2, 3, 4, 5, 6, 7, 8, 16, 15, 14, 13, 12, 11, 10, 9)

# Counter address that selects each sensor (1-based) on each mux. A pot's two
# wipers live at DIFFERENT addresses because the muxes are wired in different
# orders, which is why single-pot mode has to seek twice.
_ADDR0 = tuple(MUX0_MAP.index(s) for s in range(1, NUM_POTS + 1))
_ADDR1 = tuple(MUX1_MAP.index(s) for s in range(1, NUM_POTS + 1))

# MCP3002 control bytes: single-ended, MSB first.
_CMD_CH0 = 0x68
_CMD_CH1 = 0x78


class Driver:
    def __init__(self, slot, cfg_entry):
        self.slot = slot
        self.cfg = cfg_entry
        self._clk = None      # counter CLK
        self._rst = None      # counter RST
        self._cs = None       # MCP3002 ~CS
        self._spi = None
        # Pre-allocated scan state (zero-alloc, §8).
        self._phase0 = [0] * NUM_POTS
        self._phase1 = [0] * NUM_POTS
        # Every counter address, ascending (the C sweep wants them in order).
        self._all_addrs = list(range(NUM_POTS))
        self._tx = bytearray(2)
        self._rx = bytearray(2)
        self._drx = bytearray(2)
        # |real - dummy| of the last conversion: how much the reading moves
        # between two samples taken 20us apart. Large values mean the node is
        # still settling (or is noisy); zero means the ADC/pot are quiet.
        self._last_delta = 0
        self._sd0 = [0] * NUM_POTS
        self._sd1 = [0] * NUM_POTS
        # Count of sweeps thrown away because the counter appeared to slip.
        self._scan_retries = 0
        self._v0 = [0] * NUM_POTS      # second-pass raws (reallocated never)
        self._v1 = [0] * NUM_POTS
        self._verify = bool(cfg_entry.get("verify_sweeps", True))
        self._verify_tol = int(cfg_entry.get("verify_tol", VERIFY_TOL_RAW))
        self._verify_fallbacks = 0
        # Knob values 0..1 (angle / 360), exposed via knobs().
        self.values = [0.0] * NUM_POTS
        # Rotation accumulation for relative mode (see DELTA_DEADBAND_DEG).
        self._anchor = [None] * NUM_POTS   # last angle a delta was emitted at
        # Last two raw samples per wiper, for the median filter.
        self._r0p1 = [None] * NUM_POTS
        self._r0p2 = [None] * NUM_POTS
        self._r1p1 = [None] * NUM_POTS
        self._r1p2 = [None] * NUM_POTS
        self._delta = [0.0] * NUM_POTS     # pending turns since last read
        self._has_delta = False
        self._glitches = 0
        self._stale = [False] * NUM_POTS   # waiting for a valid pair again
        self._pair_err = [0] * NUM_POTS   # rejected pair count per pot
        # Last raw pair actually used for each accepted angle (for debug output).
        self._used0 = [0] * NUM_POTS
        self._used1 = [0] * NUM_POTS
        # Odd-indexed pots are mounted on the back of the board and turn the
        # other way; flip their deltas so every knob feels the same.
        # Which index parity is mechanically mirrored is a property of the
        # panel, so it is a parity (None / 0 / 1), not a bool: "the odd ones are
        # backwards" and "the even ones are backwards" are both real cases and
        # only one of them is the default.
        self._reverse_parity = 1 if cfg_entry.get("reverse_odd_pots", True) else None
        # Per-board override for noise hysteresis; see debug()/set_delta_deadband.
        try:
            self._deadband = float(cfg_entry.get("delta_deadband_deg",
                                                 DELTA_DEADBAND_DEG))
        except (TypeError, ValueError):
            self._deadband = DELTA_DEADBAND_DEG
        # Last values the LED strip was told about. A 16-LED WS2812 write is
        # ~0.5ms of blocking, so pushing every scan (50Hz) wasted 2.5% of the
        # frame to redraw colours that had not changed.
        self._led_shown = [None] * NUM_POTS
        # Last brightness byte actually written per LED: gating on the OUTPUT
        # byte rather than on the 0.004 level step means every visible change is
        # sent and nothing invisible is.
        self._led_byte = [None] * NUM_POTS
        # Per-LED level, 0..1: what the LED should SHOW, which is the
        # PARAMETER's value, not the knob's physical angle (an endless knob's
        # angle means nothing - the same trap as the header readout). The
        # runtime pushes these with set_led_levels().
        self._led_level = [0.0] * NUM_POTS
        # Per-LED end-stop glow expiry (ticks_ms) and side (+1 = >100% red, -1 = <0% blue).
        self._led_limit_until = [0] * NUM_POTS
        self._led_limit_dir = [0] * NUM_POTS
        # Optional per-LED (r, g, b) overlay (0..255 pre-scaled or None for normal
        # parameter-white LED). Used by the 16-step sequencer to colorize steps
        # and show the moving playhead without breaking normal pot LED mode.
        self._led_overlay = None
        self._led_overlay_key = [None] * NUM_POTS
        # Rotation not yet turned into a delta (inside the deadband), in turns.
        self._resid = [0.0] * NUM_POTS
        # Deadband state: narrow bar while a turn is under way, wide bar once
        # the knob has been quiet for MOVING_HOLD_SCANS (see the constants).
        try:
            self._deadband_moving = float(cfg_entry.get(
                "delta_deadband_moving_deg", DELTA_DEADBAND_MOVING_DEG))
        except (TypeError, ValueError):
            self._deadband_moving = DELTA_DEADBAND_MOVING_DEG
        self._moving = [False] * NUM_POTS
        self._idle = [0] * NUM_POTS
        # +1/-1: the direction of the last emitted delta, for the reverse guard.
        self._last_dir = [0] * NUM_POTS
        # Conservation accounting: degrees of knob travel seen vs degrees turned
        # into parameter movement, plus how often a sample was thrown away as a
        # resync. If travel >> emitted the knob is losing movement, and the ratio
        # says how much; if resyncs climb, that is where it went.
        self._travel_deg = [0.0] * NUM_POTS
        self._emit_deg = [0.0] * NUM_POTS
        self._resyncs = [0] * NUM_POTS
        # Boot LED sweep state (see _boot_tick); phase 0 = not running.
        self._anim_phase = 0
        self._anim_i = 0
        self._anim_next = 0
        self._anim_on = (0, 0, 0)
        self._anim_off = (0, 0, 0)
        # Per-pot "hot until" ticks (see HOT_MS) and the hot-poll pacing state.
        self._hot_until = [0] * NUM_POTS
        self._hot_ms = 0
        self._hot_rot = 0
        # Which wiper produced the angle last scan (None = they were averaged),
        # so the source does not flip between scans across a compressed wiper.
        self._src = [None] * NUM_POTS
        # Time since the previous scan, for the time-scaled glitch guard.
        self._dt_ms = SCAN_PERIOD_MS
        self._led_max = float(cfg_entry.get("led_brightness", LED_WHITE_MAX))
        self._led_bpp = 3
        self._last_scan_ms = None
        # Scan pacing, adjustable at runtime (the pot scope exposes it): None
        # means stopped, which parks the mux so a channel can be probed with a
        # meter while it is not being switched.
        self._scan_period_ms = SCAN_PERIOD_MS
        self._scan_saved_ms = SCAN_PERIOD_MS
        # Measured cost of one scan, and whether the period follows it.
        self._sweep_ms = SCAN_PERIOD_MS / AUTO_PACE_FACTOR
        # Where that time goes: bus reads, per-pot maths, LED write. Printed by
        # pots_report() - guessing at the split wasted a round trip already.
        self._raw_ms = 0.0
        self._update_ms = 0.0
        self._leds_ms = 0.0
        self._auto_pace = bool(cfg_entry.get("auto_pace", True))
        # None = visit every address; an index = only poll that pot.
        self._single_pot = None
        # NeoPixels (optional, §10.2) — only if configured.
        self._leds = None
        # "white" (level -> brightness of white, the default), "hue" (the old
        # position-colour map) or "manual" (explicit set_leds).
        self._led_mode = str(cfg_entry.get("led_mode", "white"))
        # Core-0 C background scanner state (see _start_c_sweep / poll).
        self._c_bg = False
        self._c_tulip = None
        # Contiguous float32 buffers: cynthia_pots_poll writes them via memcpy
        # with zero MicroPython heap allocation per poll.
        self._c_deltas = array.array('f', [0.0] * NUM_POTS)
        self._c_angles = array.array('f', [0.0] * NUM_POTS)
        self._c_resids = array.array('f', [0.0] * NUM_POTS)
        self._c_sweep = None
    # --- lifecycle ---

    def start(self):
        # Claim the slot from the legacy C pot scanner. cynthia_input.c still
        # carries a direct-address scanner (4 GPIOs bit-banging a mux address +
        # an ADS conversion) from the old board; on this board those same pins
        # are ADDR_CLK and the MCP3002 SPI bus, so if it runs we get spurious
        # counter edges (values slide to a neighbouring pot) and it drives MISO
        # as an output during our transfers. It defaults to off - this makes the
        # ownership explicit and also catches it being switched on by hand.
        try:
            import tulip
            if hasattr(tulip, "cynthia_pot_scan"):
                tulip.cynthia_pot_scan(False)
        except Exception:
            pass
        self._clk = self.slot.pin("A", machine.Pin.OUT)
        self._rst = self.slot.pin("G", machine.Pin.OUT)
        self._cs = self.slot.pin("F", machine.Pin.OUT)
        self._clk.value(0)
        self._rst.value(0)
        self._cs.value(1)
        # Timing knobs, overridable per board in daughterboard.json: if the
        # panel is glitchy, try a slower SPI clock (signal integrity over the
        # FFC) or a longer mux settle (analog settling) before changing hardware.
        try:
            self._mux_settle_us = int(self.cfg.get("mux_settle_us", MUX_SETTLE_US))
        except (TypeError, ValueError):
            self._mux_settle_us = MUX_SETTLE_US
        try:
            self._spi_baud = int(self.cfg.get("spi_baudrate", 1000000))
        except (TypeError, ValueError):
            self._spi_baud = 1000000
        # Fast path first: the C sweep (boards/CYNTHIA/cynthia_pots.c). Measured
        # on the panel, the Python sweep is 17.2ms - ~560 VM operations at ~17us
        # each, of which only ~1ms is SPI wire time - and because it shares a
        # thread with the UI draw that caps the whole control loop near 30Hz.
        # The C does the same protocol in ~3ms.
        #
        # It CLAIMS the SPI host, so machine.SPI must not be created while it is
        # up. The first sweep is validated before we commit: a wrong mode or pin
        # produces garbage that would otherwise look like 16 dead knobs.
        self._c_sweep = None
        self._spi = None
        if self.cfg.get("c_sweep", True):
            self._start_c_sweep()
        if self._spi is None and self._c_sweep is None:
            self._spi = self.slot.spi(sck="D", mosi="B", miso="C", baudrate=self._spi_baud)
            self._reset_counter()
        time.sleep_ms(10)  # supply ramp for muxes/ADC (from the prototype)
        # The stock new pot board HAS one SK6812 under every pot, so the strip
        # defaults ON. It used to require an "leds" block in
        # daughterboard.json, which meant a config file written before that key
        # existed silently left the strip undriven - and an undriven SK6812 data
        # line floats and picks up noise, which reads as "the LEDs flash
        # sporadically, first bright, second barely".
        led_cfg = self.cfg.get("leds")
        if led_cfg is None:
            led_cfg = {}
        if led_cfg.get("enabled", True):
            # LEDs are optional. A missing module, a wrong pin or an unpopulated
            # strip must leave the pots working, so this is best-effort: losing
            # the whole driver over a decorative feature is a bad trade.
            try:
                import neopixel
                n = led_cfg.get("count", NUM_POTS)
                # SK6812 mini comes in RGB and RGBW. MicroPython's neopixel
                # writes GRB for bpp=3 and GRBW for bpp=4, so an RGBW part must
                # be told bpp=4 or its W die never lights and every colour is
                # one channel short.
                self._led_bpp = int(led_cfg.get("bpp", 3))
                timing = led_cfg.get("timing", LED_TIMING)
                if isinstance(timing, list):
                    timing = tuple(timing)
                self._leds = neopixel.NeoPixel(
                    self.slot.pin(led_cfg.get("pin", "E"), machine.Pin.OUT), n,
                    bpp=self._led_bpp, timing=timing)
            except Exception as e:
                self._leds = None
                print("cynthia: pot-board LEDs unavailable:", e)
        if self._leds is not None:
            # Clear the strip FIRST. An SK6812 latches whatever its shift
            # registers held at power-on, and shows it until something writes -
            # which is the flash of random colours before the boot sweep. One
            # black frame as soon as the object exists gets rid of it.
            off = (0, 0, 0, 0) if self._led_bpp >= 4 else (0, 0, 0)
            for i in range(len(self._leds)):
                self._leds[i] = off
            # Twice, with a gap: a frame sent while the strip's 5V rail is still
            # ramping is dropped, and the strip keeps displaying the LAST frame
            # of the previous power cycle until a good one arrives.
            self._leds.write()
            time.sleep_ms(30)
            self._leds.write()
            if self.cfg.get("boot_animation", True):
                w = int(self._led_max * 255.0 + 0.5)
                self._anim_on = (0, 0, 0, w) if self._led_bpp >= 4 else (w, w, w)
                self._anim_off = off
                self._anim_i = 0
                self._anim_phase = 1
                self._anim_next = time.ticks_ms()

    def stop(self):
        # Stop the Core-0 C background scanner and release its SPI host first.
        if self._c_bg and self._c_tulip is not None:
            try:
                self._c_tulip.cynthia_pots_deinit()
            except Exception:
                pass
            self._c_bg = False
            self._c_sweep = None
            self._c_tulip = None
        # Release the SPI host too: machine.SPI(id) cannot be created twice, so
        # a stop()/start() pair (instrument switch, driver reload) would fail
        # with "SPI host already in use" if the peripheral stayed claimed.
        if self._spi is not None:
            try:
                self._spi.deinit()
            except Exception:
                pass
            self._spi = None
        for i in range(NUM_POTS):
            self._anchor[i] = None
            self._delta[i] = 0.0
        self._has_delta = False
        self.slot.release()
    # --- MCP3002 ---

    def _read_adc(self, channel):
        """Read one MCP3002 channel (0/1) -> 10-bit raw. Matches the
        prototype's dummy-then-real transaction + parse for 0x68/0x78."""
        cmd = _CMD_CH0 if channel == 0 else _CMD_CH1
        self._tx[0] = cmd
        self._tx[1] = 0x00
        # Dummy transaction to clear internal state and settle the mux. Its
        # result is kept, not discarded: the difference between it and the real
        # conversion is a direct measurement of residual settling.
        self._cs.value(0)
        self._spi.write_readinto(self._tx, self._drx)
        self._cs.value(1)
        time.sleep_us(ADC_SETTLE_US)
        # Real transaction.
        self._cs.value(0)
        self._spi.write_readinto(self._tx, self._rx)
        self._cs.value(1)
        # b0 contains 6 leading zeros + B9, B8; b1 contains B7..B0.
        dummy = ((self._drx[0] & 0x03) << 8) | self._drx[1]
        real = ((self._rx[0] & 0x03) << 8) | self._rx[1]
        self._last_delta = real - dummy
        return real

    # --- 74HC393D counter ---

    def _reset_counter(self):
        self._rst.value(1)
        time.sleep_us(10)
        self._rst.value(0)
        time.sleep_us(self._mux_settle_us)

    def _pulse_counter(self):
        # 74HC393 counts on the falling edge of CLK.
        self._clk.value(1)
        time.sleep_us(10)
        self._clk.value(0)
        time.sleep_us(self._mux_settle_us)

    def _seek(self, addr):
        """Reset the counter and step to `addr`, settling only at the target.

        Passing THROUGH addresses costs nothing electrically (nothing reads
        them), so intermediate steps skip the settle and the caller settles
        once before reading. That is what makes single-pot polling cheap.
        """
        self._reset_counter()
        for _ in range(addr):
            self._clk.value(1)
            time.sleep_us(10)
            self._clk.value(0)
            time.sleep_us(10)
        time.sleep_us(self._mux_settle_us)

    # --- angle math (ported from computeAngle) ---

    def _compute_angle(self, raw0, raw1):
        """Angle only; see _compute_angle_ex. Kept pure for the scope/self-test
        callers, which must not disturb the driver's continuity state."""
        return self._compute_angle_ex(raw0, raw1)[0]

    def _compute_angle_ex(self, raw0, raw1, prefer=None, prev_ang=None):
        """Smooth, deadzone-immune angle reconstruction matching cynthia_pots.c.

        Returns (angle_deg, src) where src is None when blended, 0 for wiper 0,
        1 for wiper 1. Weights taper smoothly to 0 at DEADZONE_RAW and at the
        partner's center zone [CENTER_LO..CENTER_HI], eliminating handoff steps
        and handling open-circuit floating wipers (e.g. P06/P09) cleanly.
        """
        ang0 = (raw0 / 1023.0) * WIPER_RANGE_DEG
        ang1 = (raw1 / 1023.0) * WIPER_RANGE_DEG + 180.0
        if ang1 >= 360.0:
            ang1 -= 360.0
        d0 = _wiper_dist(raw0)
        d1 = _wiper_dist(raw1)
        in_c0 = (CENTER_LO <= raw0 <= CENTER_HI)
        in_c1 = (CENTER_LO <= raw1 <= CENTER_HI)
        diff = ang1 - ang0
        if diff > 180.0:
            diff -= 360.0
        elif diff < -180.0:
            diff += 360.0

        if d0 > DEADZONE_RAW and d1 > DEADZONE_RAW and -AVG_DEG <= diff <= AVG_DEG:
            span = float(CENTER_LO - DEADZONE_RAW)
            w0 = 0.0 if in_c1 else min(1.0, (d0 - DEADZONE_RAW) / span)
            w1 = 0.0 if in_c0 else min(1.0, (d1 - DEADZONE_RAW) / span)
            wsum = w0 + w1
            if wsum > 0.0:
                return (ang0 + diff * (w1 / wsum)) % 360.0, None

        alive0 = d0 > DEADZONE_RAW
        alive1 = d1 > DEADZONE_RAW
        if prev_ang is not None and alive0 and alive1:
            e0 = _circ_diff(ang0, prev_ang)
            e1 = _circ_diff(ang1, prev_ang)
            if e0 < 25.0 and e1 > 35.0:
                return ang0, 0
            if e1 < 25.0 and e0 > 35.0:
                return ang1, 1

        if in_c1 and not in_c0:
            return ang1, 1
        if in_c0 and not in_c1:
            return ang0, 0
        if in_c0 and in_c1:
            if prev_ang is not None:
                if _circ_diff(ang0, prev_ang) <= _circ_diff(ang1, prev_ang):
                    return ang0, 0
                return ang1, 1
            return (ang0, 0) if d0 >= d1 else (ang1, 1)

        if alive0 and not alive1:
            return ang0, 0
        if alive1 and not alive0:
            return ang1, 1
        if alive0 and alive1:
            if prefer == 0:
                return ang0, 0
            if prefer == 1:
                return ang1, 1
            if -MISPAIR_DEG <= diff <= MISPAIR_DEG:
                return (ang0, 0) if d0 >= d1 else (ang1, 1)
        return None, None
    # --- scan ---

    def scan(self):
        """One scan: either every address, or just the selected pot.

        Call at a paced rate (§8). Full mode is 32 SPI reads + settles (~3.4ms);
        single-pot mode touches only that pot's two addresses.
        """
        now = time.ticks_ms()
        if self._last_scan_ms is None:
            dt = self._scan_period_ms
        else:
            dt = time.ticks_diff(now, self._last_scan_ms)
        # A scan delayed past a second means we lost the thread; treat it as a
        # normal period so one hiccup does not unlock the glitch guard.
        if dt <= 0 or dt > 1000:
            dt = self._scan_period_ms
        self._dt_ms = dt
        self._last_scan_ms = now
        t_start = time.ticks_us()
        if self._single_pot is None:
            self._scan_all()
        else:
            self._scan_one(self._single_pot)
        self._sweep_ms = time.ticks_diff(time.ticks_us(), t_start) / 1000.0
        t_led = time.ticks_us()
        if self._leds and self._led_mode != "manual":
            self._update_leds()
        self._leds_ms = time.ticks_diff(time.ticks_us(), t_led) / 1000.0

    def _push_c_config(self):
        """Mirror current runtime-tunable settings into the Core-0 C task."""
        if not self._c_bg or self._c_tulip is None:
            return
        try:
            self._c_tulip.cynthia_pots_config(
                self._deadband,
                self._deadband_moving,
                self._mux_settle_us,
                ADC_SETTLE_US,
                -1 if self._single_pot is None else int(self._single_pot),
                1 if self._scan_period_ms is None else 0,
            )
        except Exception:
            pass

    def _start_c_sweep(self):
        """Claim the SPI host for the C sweep, prove it works, and launch the
        Core-0 FreeRTOS background scanner task.

        Leaves self._c_bg=True on success; releases the bus and falls back to
        Python if hardware init or validation fails.
        """
        try:
            import tulip
            from .. import pins as _pins
        except Exception as e:
            print("cynthia: C pot sweep unavailable (%s), using Python" % e)
            return
        if not hasattr(tulip, "cynthia_pots_init"):
            print("cynthia: firmware has no C pot sweep, using Python")
            return
        g = _pins.SLOT_GPIOS[self.slot.id]
        rc = None
        for host in (self.slot.id + 2, 5 - self.slot.id):
            try:
                rc = tulip.cynthia_pots_init(host, g["A"], g["G"], g["F"],
                                             g["D"], g["B"], g["C"])
            except Exception as e:
                print("cynthia: C pot sweep init raised %s, using Python" % e)
                return
            if rc == 0:
                break
            print("cynthia: C pot sweep: SPI%d unavailable (rc=%d)"
                  % (host, rc))
        if rc != 0:
            print("cynthia: C pot sweep init failed (rc=%d: -1 host, -2 bus, "
                  "-3 device), using Python" % rc)
            return

        def sweep(addrs=None):
            tulip.cynthia_pots_sweep(addrs if addrs is not None else self._all_addrs,
                                     self._phase0, self._phase1,
                                     ADC_SETTLE_US, self._mux_settle_us)

        self._c_sweep = sweep
        ok = 0
        try:
            sweep()
            for i in range(NUM_POTS):
                if self._pair_ok(self._phase0[i], self._phase1[i]):
                    ok += 1
        except Exception:
            ok = 0
        if ok >= C_SWEEP_MIN_VALID:
            self._verify = False
            if hasattr(tulip, "cynthia_pots_start") and self.cfg.get("c_bg_task", True):
                if tulip.cynthia_pots_start():
                    self._c_bg = True
                    self._c_tulip = tulip
                    self._push_c_config()
                    print("cynthia: pot scanner running in C on Core 0 (%d/%d sensors sane)"
                          % (ok, NUM_POTS))
                    return
            print("cynthia: pot sweep in C (%d/%d sensors sane)" % (ok, NUM_POTS))
            return
        print("cynthia: C pot sweep failed validation (%d/%d), using Python"
              % (ok, NUM_POTS))
        self._c_sweep = None
        try:
            tulip.cynthia_pots_deinit()
        except Exception:
            pass
    def _read_all_raw(self, reset=True):
        """One sweep of every address, into _phase0/_phase1. No derived state.

        Address contract: reset to 0, then EXACTLY 15 pulses, so the counter
        walks 0..15 and never wraps - the last pulse is deliberately skipped and
        the counter PARKS at 15. Reaching address 0 again therefore depends
        entirely on _reset_counter() at the top of the next sweep; nothing in
        the sweep itself returns the counter to 0. A stop()/scan() sequence that
        never re-resets would start the next sweep at 15.

        `reset=False` sweeps from wherever the counter is - used by the
        self-test to build a deliberate offset, never by the scan path.
        """
        if self._c_sweep is not None:
            # The C sweep always re-homes the counter, so `reset` is implicit.
            self._c_sweep()
            return
        if reset:
            self._reset_counter()  # address 0
        for addr in range(NUM_POTS):
            ch1 = self._read_adc(1)
            ch0 = self._read_adc(0)
            self._phase0[MUX0_MAP[addr] - 1] = ch0
            self._sd0[MUX0_MAP[addr] - 1] = self._last_delta
            self._phase1[MUX1_MAP[addr] - 1] = ch1
            self._sd1[MUX1_MAP[addr] - 1] = self._last_delta
            if addr < NUM_POTS - 1:
                self._pulse_counter()

    def _pair_ok(self, raw0, raw1):
        """Side-effect-free twin of _compute_angle's validity rule."""
        return self._compute_angle_ex(raw0, raw1)[0] is not None
    def _bad_pair_count(self):
        """How many sensors' two wipers disagree (the slip/crosstalk gate).

        Only sensors whose raw counts CHANGED since the previous sweep are
        checked. An address slip shifts what every touched address holds, so a
        slipped pot always reads differently - a still pot cannot have become a
        different sensor without its counts moving. With 16 pots that turns ~320
        VM operations per scan into ~50 on an untouched panel, which was ~2ms of
        the scan for no information.
        """
        n = 0
        p0 = self._r0p1
        p1 = self._r1p1
        for i in range(NUM_POTS):
            r0 = self._phase0[i]
            r1 = self._phase1[i]
            if r0 == p0[i] and r1 == p1[i]:
                continue
            if not self._pair_ok(r0, r1):
                n += 1
        return n

    def _verify_sweep(self):
        """Re-read the LAST address and count how many channels disagree with
        pass one.

        A slip anywhere in the sweep (an edge gained or lost at any point)
        changes what the final address holds, so one address gives full coverage
        of the upper half - the half where the pair check is blind, because for
        addresses 8..15 both muxes select the same sensor and a slipped read is
        still a self-consistent pair filed under the neighbour.

        One address, not eight, because this runs inside the UI poll: _seek()
        steps with 20us pulses and a single settle, so the whole check is ~0.6ms
        against ~2ms for re-reading the half. Folded into a bigger scan you
        cannot spend that on every sweep and keep the UI responsive.
        """
        addr = NUM_POTS - 1
        self._seek(addr)
        ch1 = self._read_adc(1)
        ch0 = self._read_adc(0)
        i = MUX0_MAP[addr] - 1          # == MUX1_MAP[addr] - 1 for 8..15
        bad = 0
        d = self._phase0[i] - ch0
        if d < 0:
            d = -d
        if d > self._verify_tol:
            bad += 1
        else:
            self._phase0[i] = (self._phase0[i] + ch0) // 2
        d = self._phase1[i] - ch1
        if d < 0:
            d = -d
        if d > self._verify_tol:
            bad += 1
        else:
            self._phase1[i] = (self._phase1[i] + ch1) // 2
        return bad

    def _scan_all(self):
        # Read, validate the whole sweep, and only then commit it. A missed
        # counter step shifts the data by one sensor: the pair check catches
        # that in the first half, and the second half is re-read and compared.
        for _attempt in range(SCAN_RETRIES):
            t_raw = time.ticks_us()
            self._read_all_raw()
            self._raw_ms = time.ticks_diff(time.ticks_us(), t_raw) / 1000.0
            if self._bad_pair_count() > SHIFT_BAD_PAIRS:
                self._scan_retries += 1
                continue
            if self._verify and self._verify_sweep() > VERIFY_BAD_MAX:
                self._scan_retries += 1
                continue
            t_upd = time.ticks_us()
            for i in range(NUM_POTS):
                self._update_pot(i)
            self._update_ms = time.ticks_diff(time.ticks_us(), t_upd) / 1000.0
            return True
        # Every attempt looked address-corrupt. Commit the last sweep anyway
        # rather than nothing: a board that trips the checks every time would
        # otherwise freeze all 16 pots, which is a worse failure than a jump the
        # 3-sample median absorbs. `verify_fallbacks()` counts these.
        self._verify_fallbacks += 1
        for i in range(NUM_POTS):
            self._update_pot(i)
        return False

    def _scan_one(self, n):
        """Poll a single pot: seek to each of its two addresses and read it.

        The mux only ever visits those two positions, so a probe on that
        channel sees a stable selection instead of a 50Hz sweep. Other pots keep
        their last values.
        """
        if self._c_sweep is not None:
            a0, a1 = _ADDR0[n], _ADDR1[n]
            self._c_sweep([a0, a1] if a0 < a1 else [a1, a0])
            self._update_pot(n)
            return
        self._seek(_ADDR0[n])
        self._phase0[n] = self._read_adc(0)
        self._sd0[n] = self._last_delta
        self._seek(_ADDR1[n])
        self._phase1[n] = self._read_adc(1)
        self._sd1[n] = self._last_delta
        self._update_pot(n)

    def _update_pot(self, i):
        r0 = self._phase0[i]
        r1 = self._phase1[i]
        m0 = _median3(self._r0p2[i], self._r0p1[i], r0)
        m1 = _median3(self._r1p2[i], self._r1p1[i], r1)
        self._r0p2[i] = self._r0p1[i]
        self._r0p1[i] = r0
        self._r1p2[i] = self._r1p1[i]
        self._r1p1[i] = r1

        # Fast path: if the MEDIAN-FILTERED reading is unchanged, the angle is
        # unchanged, so there is no delta, no anchor move and nothing to apply.
        # Skipping here is worth ~40 VM operations per still pot per scan, and
        # with 16 pots that is most of the scan: the median absorbs the +-1 count
        # jitter, so an untouched panel takes this path almost every time.
        if m0 == self._used0[i] and m1 == self._used1[i]:
            self._idle[i] += 1
            if self._idle[i] >= MOVING_HOLD_SCANS:
                self._moving[i] = False
                self._last_dir[i] = 0
            return

        prev_ang = (self.values[i] * 360.0) if self._anchor[i] is not None else None
        ang, src = self._compute_angle_ex(m0, m1, self._src[i], prev_ang)
        resync = False
        if ang is not None:
            prev_src = self._src[i]
            self._src[i] = src
            if prev_src is not None and src is not None and src != prev_src:
                # The source wiper flipped. Where the two disagree their
                # estimates differ by tens of degrees, so the angle steps - and
                # with the moving deadband at 2 deg that step was emitted as
                # real parameter movement, so a rapid turn could read as the
                # knob going BACKWARDS (turn left from 50%, land on 60%). Take
                # the new angle as the reference without emitting it.
                resync = True
        if ang is None:
            # Pair rejected: hold the last good angle so the knob does not
            # jump, and count it. A climbing count for one pot is a hardware
            # fault report, not noise.
            self._pair_err[i] += 1
            self._stale[i] = True
            ang = self.values[i] * 360.0
        elif resync:
            # Source flip: re-seed from this sample, no delta for the step.
            self._stale[i] = False
            self._used0[i] = m0
            self._used1[i] = m1
        elif self._stale[i]:
            # RECOVERING from a bad stretch. Do not treat the catch-up as a
            # glitch: holding here left the anchor behind, so every later
            # sample also looked like a jump and the pot stayed stuck while
            # the real value moved on (the "wiper stops tracking" symptom).
            # Re-seed instead, and emit no delta for the jump.
            self._stale[i] = False
            resync = True
            self._used0[i] = m0
            self._used1[i] = m1
        elif self._anchor[i] is not None:
            # Temporal plausibility: nothing a hand can do moves 90 deg in
            # one 20ms scan.
            dd = ang - self.values[i] * 360.0
            if dd > 180.0:
                dd -= 360.0
            elif dd < -180.0:
                dd += 360.0
            # Temporal plausibility, scaled by the time since the last sample:
            # GLITCH_DEG is the floor for a normal scan, and the limit grows
            # with a slow one. A fixed bar lost real fast turns (see GLITCH_DEG).
            lim = GLITCH_DEG_PER_S * self._dt_ms / 1000.0
            if lim < GLITCH_DEG:
                lim = GLITCH_DEG
            # Reversing is held to a tighter bar than continuing (see
            # REVERSE_GLITCH_DEG): a wiper artifact against the direction of
            # travel is what made rapid turns land the wrong way.
            d_prev = self._last_dir[i]
            if d_prev < 0:
                if dd >= REVERSE_GLITCH_DEG:
                    dd = lim
            elif d_prev > 0:
                if dd <= -REVERSE_GLITCH_DEG:
                    dd = -lim
            if dd >= lim or dd <= -lim:
                self._glitches += 1
                self._stale[i] = True
                ang = self.values[i] * 360.0
            else:
                self._used0[i] = m0
                self._used1[i] = m1
        else:
            self._used0[i] = m0
            self._used1[i] = m1

        self.values[i] = ang / 360.0

        if resync:
            # Position jumped while the sensor was bad: take the new angle
            # as the reference but do NOT turn it into parameter movement.
            self._resyncs[i] += 1
            self._anchor[i] = ang
            return

        anchor = self._anchor[i]
        if anchor is None:
            self._anchor[i] = ang
            return
        d = ang - anchor
        if d > 180.0:
            d -= 360.0
        elif d < -180.0:
            d += 360.0
        self._travel_deg[i] += d
        # Remember the sub-deadband rotation: the LED shows it so the strip
        # tracks the hand continuously, while the PARAMETER keeps its 7 degree
        # hysteresis (that hysteresis is what stops noise accumulating).
        # While the knob is turning, use the narrow bar: the wide one is there to
        # reject noise on a still knob, and on a moving one it is just lag (see
        # DELTA_DEADBAND_MOVING_DEG).
        db = self._deadband_moving if self._moving[i] else self._deadband
        # Reversing has to clear a higher bar than continuing (see
        # REVERSE_DEADBAND_DEG): this is what stops noise on a very fast turn
        # from emitting as a small inversion.
        prev_dir = self._last_dir[i]
        if (prev_dir > 0 and d < 0.0) or (prev_dir < 0 and d > 0.0):
            db = REVERSE_DEADBAND_DEG
        self._resid[i] = 0.0 if (d >= db or d <= -db) else d / 360.0
        if d >= db or d <= -db:
            self._moving[i] = True
            self._idle[i] = 0
            turns = d / 360.0
            # Odd-indexed pots sit on the back of the board, so their
            # rotation is mechanically inverted. Flip the DELTA rather than
            # the angle: the angle stays the physical position (what the
            # scope and the pair checks reason about).
            if self._reverse_parity is not None and (i & 1) == self._reverse_parity:
                turns = -turns
            self._delta[i] += turns
            self._emit_deg[i] += turns * 360.0 if turns > 0.0 else -turns * 360.0
            self._has_delta = True
            self._last_dir[i] = 1 if d > 0 else -1
            self._hot_until[i] = time.ticks_ms() + HOT_MS
            self._anchor[i] = ang
        else:
            # Nothing emitted: after a few quiet scans the knob counts as
            # still again and the wide noise bar comes back.
            self._idle[i] += 1
            if self._idle[i] >= MOVING_HOLD_SCANS:
                self._moving[i] = False

    def poll(self, now_ms=None):
        """Scan at a PACED rate, not on every call.

        A full scan is 16 addresses x (mux settle + 2 ADC reads): ~3.2ms of
        BLOCKING time.sleep_us settles plus 64 SPI transactions driven from
        Python, ~12ms measured on the panel. surface.poll() runs from the UI
        poll, whose own frame is ~14.8ms, so scanning every call (or on a 20ms
        period) saturates the CPU and the panel goes sluggish — that is why the
        period is 33ms and why going faster needs the sweep in C, not a shorter
        period here. Pots are mechanical; nobody can turn 16 of them faster
        than ~50Hz. Pace it so a scan costs at most a fraction of the budget.
        """
        if now_ms is None:
            now_ms = time.ticks_ms()
        if self._anim_phase:
            self._boot_tick(now_ms)
        if self._c_bg and self._c_tulip is not None:
            # Core-0 C task scans all 16 pots continuously at ~200-250 Hz,
            # completely decoupled from Core-1 OLED I2C flushes and Python VM
            # overhead. Here we drain its pre-accumulated turns + residuals
            # into preallocated float arrays (~15 us, zero allocation).
            mask = self._c_tulip.cynthia_pots_poll(
                self._c_angles, self._c_deltas, self._c_resids)
            rev = self._reverse_parity
            angles = self._c_angles
            vals = self.values
            for i in range(NUM_POTS):
                vals[i] = angles[i]
            if mask:
                deltas = self._c_deltas
                for i in range(NUM_POTS):
                    if mask & (1 << i):
                        turns = deltas[i]
                        if rev is not None and (i & 1) == rev:
                            turns = -turns
                        self._delta[i] += turns
                        self._has_delta = True
            return
        period = self._scan_period_ms
        if period is None:
            return
        if self._auto_pace:
            period = self.effective_period_ms()
        # Any hot pot? Then the budget goes to it and the full sweep drops to
        # the idle cadence (it is only there to notice the NEXT pot moving).
        hot = None
        for k in range(NUM_POTS):
            i = (self._hot_rot + k) % NUM_POTS
            if self._hot_until[i] and _ticks_diff(self._hot_until[i], now_ms) > 0:
                hot = i
                break
        if hot is not None:
            if _ticks_diff(now_ms, self._hot_ms) >= HOT_SCAN_PERIOD_MS:
                self._hot_ms = now_ms
                self._hot_rot = (hot + 1) % NUM_POTS
                self._scan_one(hot)
                t_led = time.ticks_us()
                if self._leds and self._led_mode != "manual":
                    self._update_leds()
                self._leds_ms = time.ticks_diff(time.ticks_us(), t_led) / 1000.0
            last = self._last_scan_ms
            if last is not None and _ticks_diff(now_ms, last) < IDLE_SCAN_PERIOD_MS:
                return
            self._last_scan_ms = now_ms
            self.scan()
            return

        last = self._last_scan_ms
        if last is not None and _ticks_diff(now_ms, last) < period:
            return
        self._last_scan_ms = now_ms
        self.scan()

    def knobs(self):
        """16 knob positions 0..1 (absolute angle / 360), for the knob map."""
        return self.values

    def set_spi_baud(self, baud):
        """Change the SPI clock live.

        The MCP3002 samples for 1.5 clock periods, so the clock rate IS the
        sample window: 1.5us at 1MHz, 3.75us at 400kHz, 15us at 100kHz. If a
        wiper's source impedance is high, the sample capacitor cannot charge
        from the newly selected channel in time and the reading is pulled toward
        whatever the mux was showing before - which is exactly a disturbance
        introduced by moving the mux rather than by the pot itself.
        """
        baud = int(baud)
        if baud < 10000:
            baud = 10000
        self._spi_baud = baud
        if self._spi is not None:
            try:
                self._spi.init(baudrate=baud)
            except Exception:
                try:
                    self._spi.deinit()
                except Exception:
                    pass
                self._spi = self.slot.spi(sck="D", mosi="B", miso="C",
                                          baudrate=baud)
        return baud

    def spi_baud(self):
        return self._spi_baud

    def verify_fallbacks(self):
        """Sweeps committed despite failing verification (noisy board / slips
        on every attempt). A rising count means the checks are not buying
        anything here; see also scan_retries()."""
        return self._verify_fallbacks

    def scan_retries(self):
        """Sweeps discarded because too many pairs disagreed (address slip)."""
        if self._c_bg and self._c_tulip is not None:
            return self._c_tulip.cynthia_pots_stats()[4]
        return self._scan_retries

    # --- on-device self-test -------------------------------------------------
    #
    # Everything here allocates and blocks; it is a diagnostic, never part of
    # the scan path. The point is to answer "where is the wrong value?" with
    # only the panel attached - no scope, no host.

    def _capture(self, reset=True, extra=0):
        """One raw sweep as per-pot angles (None where the pair was rejected).

        No median, no anchors, no deltas: safe to call between normal scans.
        `extra` pulses the counter after the reset, which builds a deliberate
        whole-sweep offset - the controlled version of a counter slip.
        """
        if reset:
            self._reset_counter()
        for _ in range(extra):
            self._pulse_counter()
        self._read_all_raw(reset=False)
        out = []
        for i in range(NUM_POTS):
            out.append(self._compute_angle(self._phase0[i], self._phase1[i]))
        return out

    @staticmethod
    def _classify(ref, got, tol=6.0):
        """Compare two captures pot by pot.

        `prev`/`next` count pots now reading the neighbouring pot's angle - the
        fingerprint of an address slip. `other` counts pots whose pair was
        rejected or that match nothing, which is what a sensing fault
        (railed/pinned wiper, dead channel) looks like instead.
        """
        same = prev = nxt = other = 0
        for i in range(NUM_POTS):
            g = got[i]
            if g is None:
                other += 1
                continue
            r = ref[i]
            if r is not None and _circ_diff(g, r) <= tol:
                same += 1
                continue
            rp = ref[(i - 1) % NUM_POTS]
            rn = ref[(i + 1) % NUM_POTS]
            if rp is not None and _circ_diff(g, rp) <= tol:
                prev += 1
            elif rn is not None and _circ_diff(g, rn) <= tol:
                nxt += 1
            else:
                other += 1
        return {"same": same, "prev": prev, "next": nxt, "other": other}

    def _consistency(self):
        """Pots whose committed angle does not match the raw pair it came from.

        values[i] is always _compute_angle(m0, m1)/360 with m0/m1 also stored in
        _used0/_used1, so recomputing from _used0/_used1 must reproduce it. A
        mismatch means values[] has diverged from the measurement - the wrong
        number being shown for the right reading - which is a software fault,
        not a counter or wiring fault. Returns [(pot 1-based, shown, from raws)].
        """
        bad = []
        for i in range(NUM_POTS):
            got = self._compute_angle(self._used0[i], self._used1[i])
            if got is None:
                continue          # never used a pair yet (or held a reject)
            want = self.values[i] * 360.0
            if _circ_diff(got, want) > 1.0:
                bad.append((i + 1, round(want, 1), round(got, 1)))
        return bad

    @staticmethod
    def _aliases(cap, tol=6.0):
        """Pot pairs currently showing the same angle - candidate aliasing."""
        out = []
        for i in range(NUM_POTS):
            a = cap[i]
            if a is None:
                continue
            for j in range(i + 1, NUM_POTS):
                b = cap[j]
                if b is not None and _circ_diff(a, b) <= tol:
                    out.append((i + 1, j + 1))
        return out

    def step_probe(self, steps=4):
        """Read both channels after k counter pulses, for k = 0..steps-1.

        The entire driver rests on "one pulse = one address step, and a reset
        puts us at 0". This checks that directly and assumption-free: for a
        working counter ch0 walks 8,7,6,5... and ch1 walks 1,2,3,4... as k
        rises. If the readings do not change with k, the address is not moving
        (dead CLK path, a latched mux needing a strobe, or a free-running
        counter), and every conclusion about sensor-to-index mapping is void.

        Returns [(k, ch0_raw, ch1_raw)].
        """
        out = []
        for k in range(int(steps)):
            self._reset_counter()
            for _ in range(k):
                self._pulse_counter()
            out.append((k, self._read_adc(0), self._read_adc(1)))
        self._reset_counter()
        return out

    def bench(self, iters=20, cap_us=200000, progress=None):
        """Time the pot path's primitives in microseconds each.

        When a scan is much slower than sweep_us() predicts, the argument says
        which primitive is to blame - sleep_us() rounding up to an RTOS tick,
        the SPI transfer, or the counter pulse (which sums 16 sleeps per sweep).
        Every measurement stops after `cap_us` so this is bounded even when the
        answer is "this primitive is catastrophically slow".
        """
        out = []

        def timed(label, fn, n, cap):
            t0 = time.ticks_us()
            done = 0
            for _ in range(n):
                fn()
                done += 1
                if time.ticks_diff(time.ticks_us(), t0) > cap:
                    break
            us_each = time.ticks_diff(time.ticks_us(), t0) / done
            out.append((label, us_each, done))
            if progress is not None:
                progress(label, us_each, done)
                # Report each primitive as it is measured. Delivery of this
                # board's output can be starved by the very busy-waits being
                # measured, so a result held until the end may never arrive - and
                # this also lets a partial answer be read off. sleep_ms yields.
                time.sleep_ms(1)

        timed("sleep_us(10)", lambda: time.sleep_us(10), iters, cap_us)
        timed("sleep_us(100)", lambda: time.sleep_us(100), iters, cap_us)
        timed("adc read", lambda: self._read_adc(0), iters, cap_us)
        timed("counter reset", self._reset_counter, iters, cap_us)
        timed("counter pulse", self._pulse_counter, iters, cap_us)
        timed("raw sweep", self._capture, 4, 3 * cap_us)
        return out

    def sweep_us(self):
        """Modelled duration of one raw sweep in microseconds.

        One address costs two ADC reads (each = two SPI transactions of 16
        bit-times plus ADC_SETTLE_US) plus one counter pulse (10us high plus the
        mux settle). Used only to warn how long the self-test will block - the
        74HC393's settle is the dominant term and it is tunable at runtime.
        """
        per_read = (2 * 8 * 1000000.0) / self._spi_baud + ADC_SETTLE_US
        return int(16 * (2 * per_read + self._mux_settle_us + 10))

    def _consensus_capture(self, n=5):
        """The capture the board agrees with itself about.

        One reference is not enough: if the counter slips during the reference
        sweep, every later comparison comes out inverted (the clean sweeps look
        like the faulty ones). Take `n` and keep the one matching the most of
        the others. Returns (capture, agreements, n).
        """
        caps = []
        for _ in range(n):
            caps.append(self._capture())
        best = caps[0]
        best_score = -1
        for i in range(n):
            score = 0
            for j in range(n):
                if i != j and self._classify(caps[i], caps[j])["same"] == NUM_POTS:
                    score += 1
            if score > best_score:
                best_score = score
                best = caps[i]
        return best, best_score, n

    def _reseed(self):
        """Re-seed the filter and the anchor from a clean sweep and drop any
        pending rotation, so running a diagnostic cannot itself look like a turn.
        """
        self._read_all_raw()
        for i in range(NUM_POTS):
            self._r0p2[i] = self._r0p1[i] = self._phase0[i]
            self._r1p2[i] = self._r1p1[i] = self._phase1[i]
            self._used0[i] = self._phase0[i]
            self._used1[i] = self._phase1[i]
            ang = self._compute_angle(self._phase0[i], self._phase1[i])
            if ang is None:
                ang = self.values[i] * 360.0
            self.values[i] = ang / 360.0
            self._anchor[i] = ang
            self._stale[i] = False
            self._delta[i] = 0.0
        self._has_delta = False

    def selftest(self, sweeps=24, stress=40, tol=6.0,
                 budget_ms=SELFTEST_BUDGET_MS, progress=None):
        """Diagnose the pot path on-device and return a report dict.

        `progress(msg)` is called at every phase boundary. This blocks for
        hundreds of ms (seconds if the mux settle / SPI clock were tuned up), so
        a caller that reports to a human should pass one.

        Leave the panel untouched: every comparison is against a reference
        capture, so a hand on a knob looks like a fault. Runs, in order:

          1. values[] vs the raws it came from   (software layer)
          2. `sweeps` untouched sweeps, classified (counter layer)
          3. deliberate +1 offset and a parked-15 sweep (what a slip LOOKS like
             on this board - the positive control)
          4. `stress` sweeps' worth of raw counter traffic, then a re-read
             (is the counter line happy under load?)

        A clean board gives {"clean": sweeps, "prev": 0, "next": 0, ...} with an
        empty mismatched_values, while the positive controls still report
        `prev`/`next` - that is the test proving itself.
        """
        def say(msg):
            if progress is not None:
                progress(msg)
            # Feed the OS a tick. A pot scan is thousands of time.sleep_us()
            # calls, and on this port those BUSY-WAIT (mphalport.c: the loop only
            # services pending Python events, it never yields), so a long run of
            # them starves every other FreeRTOS task - including whatever drains
            # the CDC. That is why progress output can arrive late or truncated.
            time.sleep_ms(1)

        out = {}
        out["scan"] = (self._spi_baud, self._mux_settle_us, self._verify,
                       self._verify_tol)

        # Refuse on a bad configuration WITHOUT touching the hardware. The
        # calibration below costs real time, so it must not run first: at a 1s
        # settle one sweep is 16s and the "measurement" itself would take 34s.
        model_sweep_us = self.sweep_us()
        out["modelled_us"] = model_sweep_us
        if self._mux_settle_us > SETTLE_SANE_US:
            out["error"] = (
                "mux settle is %d us, above the %d us sanity limit: a sweep is"
                " 16 addresses so that is %.0f ms per scan, which cannot keep up"
                " with the scan period either. Set it back with"
                " rt.set_pot_settle(100) (or fix mux_settle_us in"
                " daughterboard.json)." % (self._mux_settle_us, SETTLE_SANE_US,
                                           model_sweep_us / 1000.0))
            return out
        if model_sweep_us * SELFTEST_MIN_SWEEPS > int(budget_ms * 8 // 10) * 1000:
            out["error"] = (
                "even the modelled sweep cost (%.1f ms) blows the %d ms budget"
                " over %d sweeps, so there is nothing to measure. Check"
                " rt.pot_timing()." % (model_sweep_us / 1000.0, int(budget_ms),
                                       SELFTEST_MIN_SWEEPS))
            return out

        # Fit the requested work into the budget BEFORE doing any of it, and
        # MEASURE rather than model: if a sleep costs far more than its
        # argument (or the board is loaded), a modelled budget never engages and
        # the test runs unbounded. Costs ~5ms.
        t0 = time.ticks_us()
        self._capture()
        measured_sweep = time.ticks_diff(time.ticks_us(), t0)
        t0 = time.ticks_us()
        self._reset_counter()
        for _ in range(NUM_POTS):
            self._pulse_counter()
        measured_stress = time.ticks_diff(time.ticks_us(), t0)
        out["measured_us"] = measured_sweep
        per_sweep_us = measured_sweep if measured_sweep > 0 else self.sweep_us()
        per_stress_us = (measured_stress if measured_stress > 0
                         else 17 * (self._mux_settle_us + 10))
        # Fit to 80% of the budget: sweep_us() models a raw sweep and does not
        # include the verification re-read that scan() also performs, so it
        # reads ~15% low (measured against a sleep/bit-time model of the whole
        # run).
        room = int(budget_ms * 8 // 10) * 1000 - 8 * per_sweep_us
        want_sweeps = int(sweeps)
        want_stress = int(stress)
        run_sweeps = min(want_sweeps, max(0, room // per_sweep_us))
        room -= run_sweeps * per_sweep_us
        run_stress = min(want_stress, max(0, room // per_stress_us))
        out["budget_ms"] = int(budget_ms)
        out["scaled"] = (run_sweeps, want_sweeps, run_stress, want_stress)
        out["sweep_us"] = per_sweep_us
        say("measured %d us per sweep (model says %d us)"
            % (measured_sweep, out["modelled_us"]))
        if run_sweeps < SELFTEST_MIN_SWEEPS:
            out["error"] = (
                "one sweep MEASURED %d us against a %d us model, so the time is"
                " going somewhere the model does not cover - not the settle or"
                " the baud (they are already %d us / %d Hz). Run rt.pot_bench():"
                " it times each primitive separately and will name which one"
                " (a sleep, the ADC read, or the counter pulse). If those are"
                " also huge, the UI poll is sharing this task - pause it with"
                " rt._STOP_POLL = True first."
                % (per_sweep_us, self.sweep_us(), self._mux_settle_us,
                   self._spi_baud))
            return out

        say("checking values[] against the raws it came from")
        # Inspect the LIVE state first: a scan recomputes values[] from the
        # raws, which would erase exactly the divergence we are looking for.
        out["mismatched_values"] = self._consistency()
        out["pots"] = self.debug()
        self.scan()

        say("taking 5 reference sweeps (they must agree with each other)")
        ref, agree, nref = self._consensus_capture()
        out["reference_agreement"] = (agree, nref - 1)
        out["reference"] = [None if a is None else round(a, 1) for a in ref]
        out["aliases"] = self._aliases(ref, tol)
        # Must be taken IMMEDIATELY after a reset sweep: that one leaves the
        # counter parked at 15, so sweeping without a reset reads address-1 for
        # every address. Taken later it would start at 0 by accident (a +1
        # capture ends wrapped) and look falsely clean.
        out["ctrl_parked15"] = self._classify(ref, self._capture(reset=False),
                                              tol)

        say("census: %d untouched sweeps, %d ms each measured" % (
            run_sweeps, per_sweep_us // 1000))
        clean = 0
        classes = {}
        examples = []
        # A pot whose pair is rejected in EVERY capture is a hardware fault, and
        # it must not be allowed to make every sweep look dirty - that is how a
        # permanently-bad pot turned "0/24 clean" into a false slip verdict.
        dead = [i + 1 for i in range(NUM_POTS) if ref[i] is None]
        usable = NUM_POTS - len(dead)
        out["unreadable_pots"] = dead
        for _ in range(run_sweeps):
            got = self._capture()
            c = self._classify(ref, got, tol)
            if c["same"] >= usable and c["prev"] == 0 and c["next"] == 0:
                clean += 1
            else:
                key = "%d/%d/%d" % (c["prev"], c["next"], c["other"])
                classes[key] = classes.get(key, 0) + 1
                if len(examples) < 3:
                    c["pots"] = [None if a is None else round(a, 1)
                                 for a in got]
                    examples.append(c)
        out["sweeps"] = run_sweeps
        out["clean"] = clean

        say("step probe: does one pulse move one address?")
        out["steps"] = self.step_probe()
        out["classes"] = classes       # "prev/next/other" -> how many sweeps
        out["examples"] = examples

        say("positive controls: +1 offset and a parked counter")
        # Positive control: a deliberate whole-sweep +1 offset, the controlled
        # version of a counter that took an extra edge.
        out["ctrl_plus1"] = self._classify(ref, self._capture(extra=1), tol)

        say("stress: %d rounds of reset+16 pulses" % run_stress)
        for _ in range(run_stress):
            self._reset_counter()
            for _ in range(NUM_POTS):
                self._pulse_counter()
        out["stress"] = run_stress
        out["stress_after"] = self._classify(ref, self._capture(), tol)

        out["retries"] = self._scan_retries
        out["fallbacks"] = self._verify_fallbacks
        out["pair_errors"] = [self._pair_err[i] for i in range(NUM_POTS)]
        say("restoring the filter state")
        self._reseed()
        return out

    def settle_delta(self, pot):
        """(d0, d1) = |real - dummy| of the last conversion of each wiper."""
        if self._c_bg and self._c_tulip is not None:
            info = self._c_tulip.cynthia_pots_pot_info(pot)
            return (info[4], info[5])
        return (self._sd0[pot], self._sd1[pot])

    def set_mux_settle(self, us):
        """Settle time after a mux address change, live (diagnostic)."""
        us = int(us)
        if us < 0:
            us = 0
        self._mux_settle_us = us
        self._push_c_config()
        return us
    def mux_settle(self):
        return self._mux_settle_us

    def set_single_pot(self, pot):
        """Poll only `pot` (0-based), or None to scan every address.

        In single-pot mode the mux only ever seeks that pot's two addresses, so
        a probe on its channel sees a stable selection instead of a 50Hz sweep.
        """
        if pot is None:
            self._single_pot = None
        else:
            pot = int(pot)
            if pot < 0 or pot >= NUM_POTS:
                pot = 0
            self._single_pot = pot
        self._push_c_config()
        return self._single_pot
    def single_pot(self):
        return self._single_pot

    def set_scan_period(self, ms):
        """Scan every `ms` milliseconds, or None to stop scanning entirely.

        Stopping leaves the mux counter where it is, so a scope/meter can look
        at a settled channel instead of one that switches every few ms.
        """
        if ms is None:
            if self._scan_period_ms is not None:
                self._scan_saved_ms = self._scan_period_ms
            self._scan_period_ms = None
        else:
            ms = int(ms)
            if ms < 1:
                ms = 1
            self._scan_period_ms = ms
            self._scan_saved_ms = ms
            self._auto_pace = False
        self._push_c_config()
        return self._scan_period_ms
    def scan_period(self):
        """Configured period, or None when stopped (see set_scan_period)."""
        return self._scan_period_ms

    def effective_period_ms(self):
        """The period poll() actually uses right now (auto-pacing applied)."""
        if self._c_bg and self._c_tulip is not None:
            st = self._c_tulip.cynthia_pots_stats()
            if st[6]:
                return None
            return max(1, int((st[1] + 500) // 1000))
        period = self._scan_period_ms
        if period is None or not self._auto_pace:
            return period
        period = int(self._sweep_ms * AUTO_PACE_FACTOR)
        if period < MIN_SCAN_PERIOD_MS:
            period = MIN_SCAN_PERIOD_MS
        elif period > MAX_SCAN_PERIOD_MS:
            period = MAX_SCAN_PERIOD_MS
        return period

    def sweep_mode(self):
        """'c-bg', 'c', 'python' or None (stopped) - which bus path is in use."""
        if self._scan_period_ms is None:
            return None
        if self._c_bg:
            return "c-bg"
        return "c" if self._c_sweep is not None else "python"

    def reset_travel(self):
        """Zero the travel/emitted/resync counters (see travel_report).

        Clear, turn the knob one way for a known amount, report: that is the only
        way to compare a slow turn against a fast one, because the counters
        otherwise accumulate across both.
        """
        if self._c_bg and self._c_tulip is not None:
            self._c_tulip.cynthia_pots_reset_travel()
        for i in range(NUM_POTS):
            self._travel_deg[i] = 0.0
            self._emit_deg[i] = 0.0
            self._resyncs[i] = 0

    def travel_report(self, min_deg=20.0):
        """Per-pot 'knob travel vs emitted movement' lines.

        Conservation check: emitted should track travel 1:1. A ratio well under
        100% means movement was dropped, and the resync count says whether a
        thrown-away sample is where it went.

        `travel` is the NET angle change (summed with sign, so symmetric noise
        cancels) - summing |d| counted every noise excursion as travel and made a
        slow turn look like it lost half its movement.
        """
        out = []
        if self._c_bg and self._c_tulip is not None:
            for i in range(NUM_POTS):
                info = self._c_tulip.cynthia_pots_pot_info(i)
                t = info[10]
                if (t if t >= 0.0 else -t) < min_deg:
                    continue
                e = info[11]
                resyncs = info[9]
                out.append("P%02d travel %+.0f deg, emitted %.0f (%.0f%%), resyncs %d"
                           % (i + 1, t, e,
                              100.0 * e / (t if t > 0.0 else -t) if t else 0.0,
                              resyncs))
            return out
        for i in range(NUM_POTS):
            t = self._travel_deg[i]
            if (t if t >= 0.0 else -t) < min_deg:
                continue
            e = self._emit_deg[i]
            out.append("P%02d travel %+.0f deg, emitted %.0f (%.0f%%), resyncs %d"
                       % (i + 1, t, e, 100.0 * e / (t if t > 0.0 else -t) if t else 0.0,
                          self._resyncs[i]))
        return out

    def hot_pots(self):
        """Pot indices currently being polled at the fast cadence."""
        if self._c_bg:
            return []
        now = time.ticks_ms()
        out = []
        for i in range(NUM_POTS):
            if self._hot_until[i] and _ticks_diff(self._hot_until[i], now) > 0:
                out.append(i)
        return out

    def sweep_ms(self):
        """Measured cost of the last scan, ms. Auto-pacing is 2x this."""
        if self._c_bg and self._c_tulip is not None:
            return self._c_tulip.cynthia_pots_stats()[0] / 1000.0
        return self._sweep_ms

    def sweep_breakdown(self):
        """(raw bus, per-pot maths, LED write) ms for the last scan."""
        if self._c_bg and self._c_tulip is not None:
            return (self._c_tulip.cynthia_pots_stats()[0] / 1000.0, 0.0, self._leds_ms)
        return (self._raw_ms, self._update_ms, self._leds_ms)

    def auto_pace(self, on=None):
        """Read or set whether the scan period follows the measured sweep."""
        if on is not None:
            self._auto_pace = bool(on)
        return self._auto_pace

    def scan_enabled(self):
        return self._scan_period_ms is not None

    def scan_once(self):
        """Force one scan regardless of the pacing/stop state."""
        if self._c_bg and self._c_tulip is not None:
            self._c_tulip.cynthia_pots_poll(self._c_angles, self._c_deltas)
            for i in range(NUM_POTS):
                self.values[i] = self._c_angles[i]
            return self.values
        self.scan()
        return self.values

    def debug(self):
        """Per-pot (index, raw0, raw1, used0, used1, angle_deg, pair_err)."""
        out = []
        if self._c_bg and self._c_tulip is not None:
            for i in range(NUM_POTS):
                info = self._c_tulip.cynthia_pots_pot_info(i)
                out.append((i, info[0], info[1], info[2], info[3],
                            round(info[6], 1), info[8]))
            return out
        for i in range(NUM_POTS):
            out.append((i, self._phase0[i], self._phase1[i],
                        self._used0[i], self._used1[i],
                        round(self.values[i] * 360.0, 1), self._pair_err[i]))
        return out

    def pair_errors(self, pot):
        """Pairs rejected for `pot`."""
        if self._c_bg and self._c_tulip is not None:
            return self._c_tulip.cynthia_pots_pot_info(pot)[8]
        return self._pair_err[pot]
    def timing(self):
        """(spi_baudrate, mux_settle_us) currently in use."""
        return (self._spi_baud, self._mux_settle_us)

    def set_reverse_parity(self, parity):
        """Which index parity has its rotation negated: None, 0 (P1, P3, ..) or
        1 (P2, P4, ..). The back-of-panel pots run the other way for the same
        physical turn, and which set those are is a property of the panel, not
        of the driver - so it must be switchable without a rebuild, and it must
        be able to say "the even ones", not just on/off.
        """
        if parity in (None, "off", "none"):
            self._reverse_parity = None
        elif parity in (0, 1):
            self._reverse_parity = int(parity)
        else:
            self._reverse_parity = 1 if parity in (True, "odd") else 0
        return self._reverse_parity

    def reverse_parity(self):
        """None, 0 (even index negated) or 1 (odd index negated)."""
        return self._reverse_parity

    def set_deadzone_raw(self, counts):
        """Distance from a wiper's end of travel below which that wiper is
        unusable (see DEADZONE_RAW). Raise it if a wiper that is compressed near
        its end still spoils its partner's sample."""
        counts = int(counts)
        if counts < 0:
            counts = 0
        elif counts > 400:
            counts = 400
        global DEADZONE_RAW
        DEADZONE_RAW = counts
        return DEADZONE_RAW

    def set_delta_deadband(self, deg):
        """Change the rotation hysteresis at runtime (diagnostic aid)."""
        self._deadband = float(deg)
        self._push_c_config()
        return self._deadband

    def delta_deadband(self):
        return self._deadband

    def set_deadband_moving(self, deg):
        """Change the while-turning hysteresis at runtime (diagnostic aid).

        This is the bar that sets how closely the parameter follows the hand;
        the still bar only guards against noise. 1-2 deg is the useful range.
        """
        self._deadband_moving = float(deg)
        self._push_c_config()
        return self._deadband_moving

    def deadband_moving(self):
        return self._deadband_moving

    def glitch_count(self):
        """Samples rejected as impossible movement (see GLITCH_DEG)."""
        if self._c_bg and self._c_tulip is not None:
            return self._c_tulip.cynthia_pots_stats()[3]
        return self._glitches
    def knob_deltas(self):
        """Rotation since the last call: [(pot_index, turns)]. Deltas are
        consumed. Returns () (no allocation) when nothing turned."""
        if not self._has_delta:
            return ()
        out = []
        for i in range(NUM_POTS):
            d = self._delta[i]
            if d:
                out.append((i, d))
                self._delta[i] = 0.0
        self._has_delta = False
        return out

    # --- NeoPixels (§10.2) ---

    def _anim_fill(self, upto, n):
        """Light LEDs 0..upto (brighter towards the tip), dark beyond.

        Writes the WHOLE strip so nothing from the previous frame - or from the
        runtime's parameter levels - can survive behind the animation.
        """
        span = upto + 1.0
        for k in range(n):
            if k <= upto:
                self._leds[k] = self._anim_col(0.35 + 0.65 * ((k + 1.0) / span))
            else:
                self._leds[k] = self._anim_col(0.0)

    def _anim_col(self, level):
        """LED value for a 0..1 brightness, in this strip's channel order."""
        if level < 0.0:
            level = 0.0
        elif level > 1.0:
            level = 1.0
        w = int(self._led_max * level * 255.0 + 0.5)
        return (0, 0, 0, w) if self._led_bpp >= 4 else (w, w, w)

    def _boot_tick(self, now):
        """Advance the boot LED sweep by one step. Never blocks.

        This used to run inside start() as a loop and cost ~450ms of boot time.
        As a state machine driven from poll() it costs ~30us per step (one
        strip write) and plays while everything else is still coming up.

        Phases: 1 = light one LED at a time, 2 = hold, 3 = sweep out, 0 = done.
        """
        ph = self._anim_phase
        if ph == 0 or _ticks_diff(self._anim_next, now) > 0:
            return
        n = len(self._leds)
        i = self._anim_i
        if ph == 1:
            if i < n:
                # FILL, not a dot: every LED up to i is lit, each one brighter
                # than the last, and everything past i is written DARK. Writing
                # the whole strip each step is what keeps the patch's parameter
                # levels out of the background - a partial write left the
                # untouched LEDs showing whatever they held before.
                self._anim_fill(i, n)
                self._leds.write()
                self._anim_i = i + 1
                self._anim_next = now + 18
            else:
                self._anim_phase = 2
                self._anim_next = now + BOOT_HOLD_MS
            return
        if ph == 2:
            # Filled: HOLD at full until the boot is far enough along for the
            # parameters to take the strip over. No sweep-out - the line stays
            # lit, then hands over.
            if _ticks_diff(self._anim_next, now) > 0:
                return
            self._anim_phase = 0
            # Forget what the strip was told: the first real update must rewrite
            # every LED instead of assuming the animation left it dark.
            for k in range(NUM_POTS):
                self._led_byte[k] = None
            return
        self._anim_phase = 0

    def flash_led_limit(self, pot, high=True, ms=220):
        """Glow pot `pot`'s LED red (high=True, >100%) or blue (high=False, <0%)."""
        if 0 <= pot < NUM_POTS:
            self._led_limit_until[pot] = time.ticks_add(time.ticks_ms(), int(ms))
            self._led_limit_dir[pot] = 1 if high else -1
            if self._led_mode != "manual":
                self._update_leds()

    def _update_leds(self):
        """Drive the strip from the pushed levels. Only rewrite on change."""
        if not self._leds:
            return
        if self._anim_phase:
            return      # the boot sweep owns the strip until it finishes
        now = time.ticks_ms()
        changed = False
        max_l = self._led_max
        ov = self._led_overlay
        for i in range(len(self._leds)):
            # Sequencer / mode color overlay takes precedence over parameter white.
            if ov is not None and i < len(ov):
                oc = ov[i]
                if oc is not None:
                    r = int(oc[0] * max_l + 0.5)
                    g = int(oc[1] * max_l + 0.5)
                    b = int(oc[2] * max_l + 0.5)
                    if r > 255:
                        r = 255
                    if g > 255:
                        g = 255
                    if b > 255:
                        b = 255
                    key = 0x1000000 | (r << 16) | (g << 8) | b
                    if i < NUM_POTS and self._led_byte[i] == key:
                        continue
                    rgb = (r, g, b, 0) if self._led_bpp >= 4 else (r, g, b)
                    self._leds[i] = rgb
                    if i < NUM_POTS:
                        self._led_byte[i] = key
                    changed = True
                    continue
            # End-stop feedback: red when pushed past 100%, blue when pushed below 0%.
            lim_until = self._led_limit_until[i] if i < NUM_POTS else 0
            if lim_until and _ticks_diff(lim_until, now) > 0:
                c = int(max_l * 255.0 + 0.5)
                if c < 16:
                    c = 16
                is_high = self._led_limit_dir[i] >= 0
                key = (-1 - c) if is_high else (-1000 - c)
                if i < NUM_POTS and self._led_byte[i] == key:
                    continue
                if is_high:
                    rgb = (c, 0, 0, 0) if self._led_bpp >= 4 else (c, 0, 0)
                else:
                    rgb = (0, 0, c, 0) if self._led_bpp >= 4 else (0, 0, c)
                self._leds[i] = rgb
                if i < NUM_POTS:
                    self._led_byte[i] = key
                changed = True
                continue
            if lim_until:
                self._led_limit_until[i] = 0
                self._led_limit_dir[i] = 0
            v = self._led_level[i] if i < NUM_POTS else 0.0
            level = v * max_l
            if level < 0.0:
                level = 0.0
            elif level > 1.0:
                level = 1.0
            w = int(level * 255.0 + 0.5)
            if i < NUM_POTS and self._led_byte[i] == w:
                continue                      # same brightness: nothing to send
            if self._led_mode == "hue":
                rgb = _hue_to_rgb(v * 0.66)
            elif self._led_bpp >= 4:
                # RGBW part: white on the W die only - a true white, and one
                # die of current instead of three.
                rgb = (0, 0, 0, w)
            else:
                rgb = (w, w, w)
            self._leds[i] = rgb
            if i < NUM_POTS:
                self._led_shown[i] = v
                self._led_byte[i] = w
            changed = True
        if changed:
            self._leds.write()

    def set_led_overlay(self, colors, flush=True):
        """Overlay per-LED (r, g, b) tuples (0..255, scaled by led_max) or None.

        Pass `None` to clear the overlay completely and return to parameter white.
        Individual entries may also be `None` so only specific LEDs (e.g. a
        running sequencer playhead) override the underlying pot white levels.
        Pass `flush=False` when calling `set_led_levels()` right after so both
        updates coalesce into a single NeoPixel RMT write.
        """
        self._led_overlay = colors
        if flush and self._led_mode != "manual":
            self._update_leds()

    def set_led_levels(self, levels):
        """Set the 0..1 level each LED shows, indexed by pot.

        `levels` is the parameter positions (what the knob is driving), NOT the
        knobs' physical angles. Copied into a preallocated list, so this is
        allocation-free and cheap enough to call every poll.
        """
        n = len(levels) if len(levels) < NUM_POTS else NUM_POTS
        for i in range(n):
            v = levels[i]
            if v < 0.0:
                v = 0.0
            elif v > 1.0:
                v = 1.0
            self._led_level[i] = v
        if self._led_mode != "manual":
            self._update_leds()

    def led_levels(self):
        return self._led_level

    def led_residual(self, i):
        """Rotation sitting inside the deadband for pot `i`, in turns (0..1)."""
        if self._c_bg:
            r = self._c_resids[i]
            rev = self._reverse_parity
            if rev is not None and (i & 1) == rev:
                r = -r
            return r
        return self._resid[i]

    def set_led_max(self, v):
        """Brightness ceiling for the strip, 0..1 (see LED_WHITE_MAX)."""
        v = float(v)
        if v < 0.0:
            v = 0.0
        elif v > 1.0:
            v = 1.0
        self._led_max = v
        # force a rewrite: the byte gate would otherwise swallow the change
        for i in range(NUM_POTS):
            self._led_shown[i] = None
            self._led_byte[i] = None
        if self._led_mode != "manual":
            self._update_leds()
        return self._led_max

    def led_max(self):
        return self._led_max

    def set_led_mode(self, mode):
        """'white' (default: level -> brightness), 'hue' (position colour) or
        'manual' (explicit set_leds)."""
        self._led_mode = mode
        if mode != "manual" and self._leds:
            for i in range(NUM_POTS):
                self._led_shown[i] = None      # force a full rewrite
            self._update_leds()

    def set_leds(self, colors):
        """Explicit per-LED (r, g, b); switches to manual mode."""
        if not self._leds:
            print("cynthia: no LED strip (leds.enabled false? creation failed?)")
            return
        self._led_mode = "manual"
        for i, c in enumerate(colors):
            if i >= len(self._leds):
                break
            self._leds[i] = c
        self._leds.write()


def _hue_to_rgb(h):
    """h in 0..1 -> (r, g, b) 0..255, full saturation, constant brightness."""
    i = int(h * 6.0)
    f = h * 6.0 - i
    q = int(255 * (1.0 - f))
    t = int(255 * f)
    i = i % 6
    if i == 0:
        return (255, t, 0)
    if i == 1:
        return (q, 255, 0)
    if i == 2:
        return (0, 255, t)
    if i == 3:
        return (0, q, 255)
    if i == 4:
        return (t, 0, 255)
    return (255, 0, q)