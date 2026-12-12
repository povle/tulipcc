// cynthia_pots.c - Core-0 background scanner and dual-wiper angle tracker for
// the CYNTHIA spark-pots board (16 endless Alps RDC803101A pots, MCP3002 x2
// behind a 74HC393 counter).
//
// WHY THIS LIVES IN C ON CORE 0
// -----------------------------
// Previously, pot scanning ran inside the MicroPython TulipSequence callback
// on Core 1, sharing a single thread with the OLED I2C flush (~15-23 ms) and
// Python VM (~17 us/op). Even after moving the SPI sweep to C, Python still
// gated pot updates on Core 1's 10-35 ms jittery UI tick, so fast knob turns
// moved 50-100+ deg between samples, tripped rate/reversal guards, dropped
// movement on resyncs, and felt non-linear across speeds.
//
// Here a dedicated FreeRTOS task on Core 0 (priority ESP_TASK_PRIO_MIN + 1,
// far below AMY audio render at MAX - 1) continuously sweeps all 16 pots at
// ~200-250 Hz (~2.5 ms sweep + 2 ms yield), runs smooth dual-wiper angle
// reconstruction + circular median-of-3 + exact-conservation delta
// accumulation in C, and hands Python pre-accumulated turns in ~25 us with
// zero allocation.
//
// DUAL-WIPER GEOMETRY (Alps RDC803101A)
// -------------------------------------
// Measured across all mid-track pots on the CYNTHIA panel:
//   mean |raw0 - raw1| = 548.2 counts -> electrical span = 336.0 deg
//   (RMS wiper agreement 0.66 deg at 336 deg vs 2.29 deg at 340 deg).
//
// Each wiper is linear for ~336 deg and OPEN-CIRCUIT across its ~24 deg
// deadzone. An open wiper does NOT reliably hit 0 or 1023 — on this board it
// floats mid-range (e.g. raw0=109..326 while raw1=512..521 on P06/P09).
// Because the two wipers are 180 deg apart, whenever wiper A is in its
// deadzone, wiper B is dead-center on its own track (raw in [475..548],
// widened with margin to [400..623]). Therefore:
//   1. When both wipers are away from rails and agree within 12 deg, blend
//      them with smooth distance weights that taper to 0 at the rail deadzone
//      (100 counts) and at the partner's center zone (400..623) — C^0
//      continuous with zero step at handoff, so NO resync is ever needed.
//   2. When they disagree, continuity against the last filtered angle resolves
//      a single-wiper spike or floating deadzone immediately; on cold start,
//      a wiper in [400..623] uniquely proves its partner is in deadzone.
//   3. Filtering is a circular median-of-3 in ANGLE space (not raw counts),
//      so crossing 359->0 never wraps the median to ~180 deg.
//   4. Deltas are exact-conserving: anchor only moves to the filtered angle
//      when |angle - anchor| >= deadband, and signed d is added to delta_deg.

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_attr.h"
#include "esp_err.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "driver/gpio.h"
#include "driver/spi_master.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_task.h"
#include "amy.h"
extern uint16_t *voice_to_base_osc;
#endif

#define POTS_NUM 16
#define POTS_NUM_ADDRS 16

// Measured on the CYNTHIA panel: mean |raw0 - raw1| = 548.2 -> 335.9 deg.
#define POTS_SPAN_DEG 336.0f
// Outer ~33 deg of each wiper's track has weight 0 (eliminates rail compression).
#define POTS_RAIL_MIN 100
// Partner deadzone sits at raw 475..548 (~156..180 deg); +-75 counts (~25 deg)
// margin gives [400..623].
#define POTS_CENTER_LO 400
#define POTS_CENTER_HI 623
#define POTS_AGREE_DEG 12.0f

#define POTS_STILL_DB_DEFAULT 4.5f
#define POTS_MOVE_DB_DEFAULT 0.9f
#define POTS_REVERSE_DB_MULT 2.5f
#define POTS_EMA_ALPHA_STILL 0.18f
#define POTS_EMA_ALPHA_MOVE 0.45f
#define POTS_WAKE_STREAK 3
#define POTS_IDLE_MS 220
#define POTS_GLITCH_FLOOR_DEG 45.0f
#define POTS_GLITCH_DPS 6000.0f
#define POTS_GLITCH_RESYNC_STREAK 3

#define POTS_SHIFT_BAD_PAIRS 3
#define POTS_SCAN_RETRIES 2
#define POTS_BG_DELAY_MS 2

#define MCP_CMD_CH0 0x68
#define MCP_CMD_CH1 0x78

#ifdef ESP_PLATFORM
// Fixed by the panel's wiring: counter address -> sensor number (1-based).
// Kept in step with MUX0_MAP/MUX1_MAP in spark_pots_new.py.
static const uint8_t mux0_map[POTS_NUM_ADDRS] = {
    8, 7, 6, 5, 4, 3, 2, 1, 16, 15, 14, 13, 12, 11, 10, 9
};
static const uint8_t mux1_map[POTS_NUM_ADDRS] = {
    1, 2, 3, 4, 5, 6, 7, 8, 16, 15, 14, 13, 12, 11, 10, 9
};
// Inverse maps: sensor index (0..15) -> counter address (0..15) for each mux.
static const uint8_t sensor_addr0[POTS_NUM] = {
    7, 6, 5, 4, 3, 2, 1, 0, 15, 14, 13, 12, 11, 10, 9, 8
};
static const uint8_t sensor_addr1[POTS_NUM] = {
    0, 1, 2, 3, 4, 5, 6, 7, 15, 14, 13, 12, 11, 10, 9, 8
};
#endif

typedef struct {
    uint16_t raw0;
    uint16_t raw1;
    uint16_t used0;
    uint16_t used1;
    int16_t  sd0;
    int16_t  sd1;
    float    hist[3];
    uint8_t  hist_len;
    uint8_t  hist_idx;
    bool     has_angle;
    float    angle;          // filtered angle in [0, 360)
    float    anchor;         // last emitted angle in [0, 360)
    float    resid_deg;      // sub-deadband rotation (angle - anchor)
    float    delta_deg;      // accumulated emitted degrees waiting for Python
    float    travel_deg;     // signed net angle change since reset_travel
    float    emit_deg;       // abs emitted degrees since reset_travel
    uint32_t pair_err;
    uint32_t resyncs;
    uint32_t last_emit_ms;
    bool     moving;
    int8_t   last_dir;       // +1/-1 direction of last emitted delta
    uint8_t  wake_streak;    // consecutive sweeps past still deadband before waking
    uint8_t  glitch_streak;
} pot_state_t;
typedef struct {
    pot_state_t pots[POTS_NUM];
    float    deadband_still;
    float    deadband_move;
    int      adc_settle_us;
    int      mux_settle_us;
    int      single_pot;     // -1 = all 16, 0..15 = solo pot
    bool     paused;
    uint32_t sweep_us;
    uint32_t period_us;
    uint32_t sweep_count;
    uint32_t glitches;
    uint32_t retries;
} pots_tracker_t;

static pots_tracker_t s_tr;
static bool s_tr_inited = false;

// ---------------------------------------------------------------------------
// Direct C smooth parameter bindings (Core-0 pot scan -> 172 Hz audio-block
// smoother -> AMY synth voices, bypassing Core-1 MicroPython latency & jitter).
//
// Python configures a binding for a physical pot when an instrument/patch
// loads or when the knob map changes. Core 0's 200+ Hz pot task feeds every
// sub-degree delta straight into the binding's target, and the audio-block
// hook (called every 5.8 ms at 44.1 kHz / 256 samples) exponentially smooths
// current -> target and writes AMY's synth[osc] coefficients directly.
//
// Python still receives the same accumulated deltas via cynthia_pots_poll() so
// the UI, LEDs, end-stop glow, and patch state stay 100% in sync; it simply
// skips the redundant slow wire-string amy.send() for bound pots.
// ---------------------------------------------------------------------------
typedef enum {
    POT_BIND_NONE = 0,
    POT_BIND_JUNO_VCF_FREQ = 1, // filter_logfreq_coefs[0] = logfreq_of_freq(13 * 2^(0.0938*127*v + 0.75*kbd))
    POT_BIND_JUNO_VCF_RES  = 2, // resonance = 0.7 * 2^(4 * v)
    POT_BIND_JUNO_VCF_LFO  = 3, // filter_logfreq_coefs[5] = 1.25 * v
} pot_bind_kind_t;

typedef struct {
    uint8_t kind;        // pot_bind_kind_t
    uint8_t synth;       // AMY synth index (e.g. 1 for Juno)
    uint8_t osc_offset;  // voice-relative osc (e.g. 0 for Juno ctl_osc)
    int8_t  sign;        // +1 or -1 (matches spark_pots_new reverse_parity)
    float   target;      // clamped 0..1 target updated by Core-0 pot scanner
    float   current;     // smoothed 0..1 value written to AMY each audio block
    float   aux;         // extra constant (e.g. 0.75 * vcf_kbd for Juno VCF)
    float   alpha;       // per-block EMA factor in (0, 1]; 0.35 => tau ~ 13 ms
    bool    dirty;       // true while current != target
} pot_bind_t;

static pot_bind_t s_binds[POTS_NUM];
static volatile uint32_t s_bind_mask = 0;
// Bits set here temporarily suppress direct C audio-block writes for those pots
// (used when a menu screen claims specific knobs so turning them doesn't also
// move a C-bound synth parameter like Juno VCF).
static volatile uint32_t s_bind_suppress_mask = 0;

static inline void pots_apply_bind_delta_locked(int idx, float delta_deg) {
    if (!(s_bind_mask & (1U << idx))) return;
    if (s_bind_suppress_mask & (1U << idx)) return;
    pot_bind_t *b = &s_binds[idx];
    if (b->kind == POT_BIND_NONE) return;
    float v = b->target + ((float)b->sign) * (delta_deg / 360.0f);
    if (v < 0.0f) v = 0.0f;
    else if (v > 1.0f) v = 1.0f;
    if (v != b->target) {
        b->target = v;
        b->dirty = true;
    }
}

// Pure math helper for host tests and ESP32-S3 audio-block smoothing.
// Advances `cur` toward `tgt` by `alpha` (snapping when within 1e-4) and
// computes the Juno parameter value.
float cynthia_pots_smooth_step(float cur, float tgt, float alpha, bool *done) {
    float diff = tgt - cur;
    if (fabsf(diff) <= 1e-4f || alpha >= 1.0f) {
        if (done) *done = true;
        return tgt;
    }
    if (done) *done = false;
    return cur + alpha * diff;
}

// --- Pure math (compiled identically on ESP32-S3 and host tests) ---

static inline float pots_wrap360(float a) {
    while (a >= 360.0f) a -= 360.0f;
    while (a < 0.0f) a += 360.0f;
    return a;
}

static inline float pots_ang_diff(float a, float b) {
    float d = a - b;
    while (d > 180.0f) d -= 360.0f;
    while (d < -180.0f) d += 360.0f;
    return d;
}

static inline int pots_wiper_dist(uint16_t raw) {
    int other = 1023 - (int)raw;
    return ((int)raw < other) ? (int)raw : other;
}

// Smooth, deadzone-immune angle reconstruction from a dual-wiper pair.
// Returns true and writes *out_ang in [0, 360), or false on true mispair.
bool cynthia_pots_compute_angle(uint16_t raw0, uint16_t raw1,
                                bool has_prev, float prev_ang,
                                float *out_ang) {
    float ang0 = ((float)raw0 / 1023.0f) * POTS_SPAN_DEG;
    float ang1 = ((float)raw1 / 1023.0f) * POTS_SPAN_DEG + 180.0f;
    if (ang1 >= 360.0f) ang1 -= 360.0f;

    int d0 = pots_wiper_dist(raw0);
    int d1 = pots_wiper_dist(raw1);
    bool in_c0 = (raw0 >= POTS_CENTER_LO && raw0 <= POTS_CENTER_HI);
    bool in_c1 = (raw1 >= POTS_CENTER_LO && raw1 <= POTS_CENTER_HI);
    float diff = pots_ang_diff(ang1, ang0);

    // 1. Both wipers clearly on-track and agree: smooth distance-weighted blend.
    //    Weights taper smoothly to 0 at RAIL_MIN and at the partner's center
    //    zone, eliminating any step discontinuity at single-wiper handoffs.
    if (d0 > POTS_RAIL_MIN && d1 > POTS_RAIL_MIN && fabsf(diff) <= POTS_AGREE_DEG) {
        float span = (float)(POTS_CENTER_LO - POTS_RAIL_MIN);
        float w0 = in_c1 ? 0.0f : (float)(d0 - POTS_RAIL_MIN) / span;
        float w1 = in_c0 ? 0.0f : (float)(d1 - POTS_RAIL_MIN) / span;
        if (w0 > 1.0f) w0 = 1.0f;
        if (w1 > 1.0f) w1 = 1.0f;
        float wsum = w0 + w1;
        if (wsum > 0.0f) {
            *out_ang = pots_wrap360(ang0 + diff * (w1 / wsum));
            return true;
        }
    }

    // 2. Disagreement (> 12 deg) or rail: if both are away from rails and we
    //    have a trusted previous angle, continuity separates a single-wiper
    //    SPI spike or floating deadzone immediately.
    bool alive0 = (d0 > POTS_RAIL_MIN);
    bool alive1 = (d1 > POTS_RAIL_MIN);
    if (has_prev && alive0 && alive1) {
        float e0 = fabsf(pots_ang_diff(ang0, prev_ang));
        float e1 = fabsf(pots_ang_diff(ang1, prev_ang));
        if (e0 < 25.0f && e1 > 35.0f) {
            *out_ang = ang0;
            return true;
        }
        if (e1 < 25.0f && e0 > 35.0f) {
            *out_ang = ang1;
            return true;
        }
    }

    // 3. Geometric deadzone resolution (handles open-circuit floating wipers
    //    such as P06/P09 where one wiper sits near mid-scale ~512..521 and
    //    the partner floats in 100..350).
    if (in_c1 && !in_c0) {
        *out_ang = ang1;
        return true;
    }
    if (in_c0 && !in_c1) {
        *out_ang = ang0;
        return true;
    }
    if (in_c0 && in_c1) {
        if (has_prev) {
            float e0 = fabsf(pots_ang_diff(ang0, prev_ang));
            float e1 = fabsf(pots_ang_diff(ang1, prev_ang));
            *out_ang = (e0 <= e1) ? ang0 : ang1;
        } else {
            *out_ang = (d0 >= d1) ? ang0 : ang1;
        }
        return true;
    }

    // 4. One railed, one alive.
    if (alive0 && !alive1) {
        *out_ang = ang0;
        return true;
    }
    if (alive1 && !alive0) {
        *out_ang = ang1;
        return true;
    }
    if (alive0 && alive1 && fabsf(diff) <= 45.0f) {
        *out_ang = (d0 >= d1) ? ang0 : ang1;
        return true;
    }
    return false;
}

// Circular median of 3 angles in [0, 360), using `b` as the unwrap reference.
static float pots_median3_angle(float a, float b, float c) {
    float da = pots_ang_diff(a, b);
    float dc = pots_ang_diff(c, b);
    float dm;
    if ((da <= 0.0f && dc >= 0.0f) || (dc <= 0.0f && da >= 0.0f)) {
        dm = 0.0f;
    } else if (fabsf(da) <= fabsf(dc)) {
        dm = da;
    } else {
        dm = dc;
    }
    return pots_wrap360(b + dm);
}

void cynthia_pots_tracker_reset(void) {
    memset(&s_tr, 0, sizeof(s_tr));
    s_tr.deadband_still = POTS_STILL_DB_DEFAULT;
    s_tr.deadband_move = POTS_MOVE_DB_DEFAULT;
    s_tr.adc_settle_us = 5;
    s_tr.mux_settle_us = 25;
    s_tr.single_pot = -1;
    s_tr.paused = false;
    s_tr_inited = true;
}

static void pots_update_one_locked(int i, uint16_t raw0, uint16_t raw1,
                                   int16_t sd0, int16_t sd1,
                                   uint32_t now_ms, float dt_ms) {
    pot_state_t *p = &s_tr.pots[i];
    p->raw0 = raw0;
    p->raw1 = raw1;
    p->sd0 = sd0;
    p->sd1 = sd1;

    float raw_ang = 0.0f;
    if (!cynthia_pots_compute_angle(raw0, raw1, p->has_angle, p->angle, &raw_ang)) {
        p->pair_err++;
        return;
    }

    // Circular median-of-3 in angle space (wrap-safe, discards single spikes).
    p->hist[p->hist_idx] = raw_ang;
    p->hist_idx = (uint8_t)((p->hist_idx + 1) % 3);
    if (p->hist_len < 3) {
        p->hist_len++;
    }
    float filt = (p->hist_len < 3)
        ? raw_ang
        : pots_median3_angle(p->hist[0], p->hist[1], p->hist[2]);

    if (!p->has_angle) {
        // Wait for the first 3 sweeps so the initial anchor is seeded from the
        // median-of-3 instead of a single noisy cold-start sample (which could
        // sit at an extreme edge of the jitter band and halve the still margin).
        if (p->hist_len < 3) {
            return;
        }
        p->has_angle = true;
        p->angle = filt;
        p->anchor = filt;
        p->used0 = raw0;
        p->used1 = raw1;
        p->resid_deg = 0.0f;
        p->glitch_streak = 0;
        return;
    }

    float step = pots_ang_diff(filt, p->angle);
    float max_step = POTS_GLITCH_DPS * (dt_ms * 0.001f);
    if (max_step < POTS_GLITCH_FLOOR_DEG) {
        max_step = POTS_GLITCH_FLOOR_DEG;
    }
    if (fabsf(step) > max_step) {
        s_tr.glitches++;
        p->glitch_streak++;
        if (p->glitch_streak >= POTS_GLITCH_RESYNC_STREAK) {
            // Sustained new angle (e.g. knob moved while paused): resync cleanly.
            p->angle = filt;
            p->anchor = filt;
            p->used0 = raw0;
            p->used1 = raw1;
            p->resid_deg = 0.0f;
            p->resyncs++;
            p->glitch_streak = 0;
            p->moving = false;
            p->last_dir = 0;
            p->wake_streak = 0;
        }
        return;
    }

    p->glitch_streak = 0;
    // Light circular EMA on top of median-of-3: suppresses ±1-3.5° ADC jitter on
    // resting knobs while keeping moving response snappy (~10ms at 200Hz).
    float alpha = p->moving ? POTS_EMA_ALPHA_MOVE : POTS_EMA_ALPHA_STILL;
    float smooth_step = step * alpha;
    p->angle = pots_wrap360(p->angle + smooth_step);
    p->used0 = raw0;
    p->used1 = raw1;

    float d = pots_ang_diff(p->angle, p->anchor);
    p->travel_deg += smooth_step;

    float db = p->moving ? s_tr.deadband_move : s_tr.deadband_still;
    // Direction-reversal hysteresis while moving: require clearing the full
    // still deadband to reverse so noise can never ping-pong back and forth
    // and keep a resting pot permanently awake!
    bool reversing = (p->moving && p->last_dir != 0 &&
        ((p->last_dir > 0 && d < 0.0f) || (p->last_dir < 0 && d > 0.0f)));
    if (reversing && s_tr.deadband_still > db) {
        db = s_tr.deadband_still;
    }
    if (fabsf(d) >= db) {
        if (!p->moving) {
            // Require POTS_WAKE_STREAK consecutive sweeps (~15ms) past the
            // still deadband before waking: random noise excursions drop back
            // inside, while any real finger turn stays past effortlessly.
            if (++p->wake_streak < POTS_WAKE_STREAK) {
                p->resid_deg = d;
                return;
            }
        }
        p->wake_streak = 0;
        p->delta_deg += d;
        p->emit_deg += fabsf(d);
        p->anchor = p->angle;
        p->resid_deg = 0.0f;
        p->moving = true;
        p->last_dir = (d > 0.0f) ? 1 : -1;
        p->last_emit_ms = now_ms;
        pots_apply_bind_delta_locked(i, d);
    } else {
        p->wake_streak = 0;
        p->resid_deg = d;
        if (p->moving && (uint32_t)(now_ms - p->last_emit_ms) >= POTS_IDLE_MS) {
            p->moving = false;
            p->last_dir = 0;
        }
    }
}

// Host-testable entry point: feed one pot sample directly into the tracker.
void cynthia_pots_feed_sample(int idx, uint16_t raw0, uint16_t raw1,
                              uint32_t now_ms, float dt_ms) {
    if (!s_tr_inited) cynthia_pots_tracker_reset();
    if (idx < 0 || idx >= POTS_NUM) return;
    pots_update_one_locked(idx, raw0, raw1, 0, 0, now_ms, dt_ms);
}

#ifdef ESP_PLATFORM

static portMUX_TYPE s_pots_mux = portMUX_INITIALIZER_UNLOCKED;

static spi_device_handle_t pots_spi = NULL;
static spi_host_device_t pots_host = SPI2_HOST;
static int pots_clk = -1;
static int pots_rst = -1;
static int pots_cs = -1;
static int pots_addr = 0;
static int pots_baud = 1000000;

static TaskHandle_t s_pots_task = NULL;
static volatile bool s_pots_stop_req = false;

static void pots_pin_out(int gpio) {
    gpio_reset_pin(gpio);
    gpio_set_direction(gpio, GPIO_MODE_OUTPUT);
}

// 74HC393 counts on the falling edge of CLK. Keep 10us HIGH / 5us LOW for FFC
// edge integrity (PORT_NOTES: counter has no Schmitt trigger).
static inline void pots_pulse(void) {
    gpio_set_level(pots_clk, 1);
    esp_rom_delay_us(10);
    gpio_set_level(pots_clk, 0);
    esp_rom_delay_us(5);
}

// One MCP3002 conversion (dummy + real). Caller holds spi_device_acquire_bus.
// Uses SPI_TRANS_USE_TXDATA | SPI_TRANS_USE_RXDATA so transfers stay inline in
// the transaction struct with zero buffer descriptor overhead.
static uint16_t pots_convert(int channel, int settle_us, int16_t *out_sd) {
    spi_transaction_t t;
    memset(&t, 0, sizeof(t));
    t.flags = SPI_TRANS_USE_TXDATA | SPI_TRANS_USE_RXDATA;
    t.length = 16;
    t.tx_data[0] = channel ? MCP_CMD_CH1 : MCP_CMD_CH0;
    t.tx_data[1] = 0x00;

    gpio_set_level(pots_cs, 0);
    spi_device_polling_transmit(pots_spi, &t);
    gpio_set_level(pots_cs, 1);
    uint16_t dummy = (uint16_t)(((t.rx_data[0] & 0x03) << 8) | t.rx_data[1]);

    if (settle_us > 0) {
        esp_rom_delay_us(settle_us);
    }

    t.rx_data[0] = 0;
    t.rx_data[1] = 0;
    gpio_set_level(pots_cs, 0);
    spi_device_polling_transmit(pots_spi, &t);
    gpio_set_level(pots_cs, 1);
    uint16_t real = (uint16_t)(((t.rx_data[0] & 0x03) << 8) | t.rx_data[1]);

    if (out_sd) {
        *out_sd = (int16_t)real - (int16_t)dummy;
    }
    return real;
}

static int pots_sweep_hw(const uint8_t *addrs, int n,
                         uint16_t *out0, uint16_t *out1,
                         int16_t *sd0, int16_t *sd1,
                         int settle_us, int mux_settle_us) {
    if (pots_spi == NULL) {
        return -1;
    }
    if (n > POTS_NUM_ADDRS) {
        n = POTS_NUM_ADDRS;
    }
    if (spi_device_acquire_bus(pots_spi, portMAX_DELAY) != ESP_OK) {
        return -2;
    }

    // Re-home the 74HC393 to address 0.
    gpio_set_level(pots_rst, 1);
    esp_rom_delay_us(10);
    gpio_set_level(pots_rst, 0);
    esp_rom_delay_us(mux_settle_us);
    pots_addr = 0;

    for (int k = 0; k < n; k++) {
        uint8_t addr = addrs[k];
        if (pots_addr < (int)addr) {
            while (pots_addr < (int)addr) {
                pots_pulse();
                pots_addr++;
            }
            esp_rom_delay_us(mux_settle_us);
        }
        int16_t d1 = 0, d0 = 0;
        uint16_t r1 = pots_convert(1, settle_us, &d1);
        uint16_t r0 = pots_convert(0, settle_us, &d0);
        int s0 = mux0_map[addr] - 1;
        int s1 = mux1_map[addr] - 1;
        out0[s0] = r0;
        out1[s1] = r1;
        if (sd0) sd0[s0] = d0;
        if (sd1) sd1[s1] = d1;
    }

    spi_device_release_bus(pots_spi);
    return 0;
}

// Background Core-0 scanner task.
static void cynthia_pots_task_fn(void *arg) {
    (void)arg;
    static const uint8_t all_addrs[POTS_NUM_ADDRS] = {
        0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15
    };
    uint16_t r0[POTS_NUM];
    uint16_t r1[POTS_NUM];
    int16_t  d0[POTS_NUM];
    int16_t  d1[POTS_NUM];
    int64_t  last_us = esp_timer_get_time();

    while (!s_pots_stop_req) {
        taskENTER_CRITICAL(&s_pots_mux);
        bool paused = s_tr.paused;
        int single = s_tr.single_pot;
        int adc_us = s_tr.adc_settle_us;
        int mux_us = s_tr.mux_settle_us;
        taskEXIT_CRITICAL(&s_pots_mux);

        if (paused || pots_spi == NULL) {
            vTaskDelay(pdMS_TO_TICKS(10));
            last_us = esp_timer_get_time();
            continue;
        }

        int64_t t0 = esp_timer_get_time();
        float dt_ms = (float)(t0 - last_us) * 0.001f;
        if (dt_ms <= 0.1f || dt_ms > 500.0f) {
            dt_ms = 5.0f;
        }
        uint32_t now_ms = (uint32_t)(t0 / 1000ULL);

        if (single >= 0 && single < POTS_NUM) {
            uint8_t a0 = sensor_addr0[single];
            uint8_t a1 = sensor_addr1[single];
            uint8_t addrs[2];
            int na;
            if (a0 == a1) {
                addrs[0] = a0;
                na = 1;
            } else if (a0 < a1) {
                addrs[0] = a0;
                addrs[1] = a1;
                na = 2;
            } else {
                addrs[0] = a1;
                addrs[1] = a0;
                na = 2;
            }
            if (pots_sweep_hw(addrs, na, r0, r1, d0, d1, adc_us, mux_us) == 0) {
                int64_t t1 = esp_timer_get_time();
                taskENTER_CRITICAL(&s_pots_mux);
                pots_update_one_locked(single, r0[single], r1[single],
                                       d0[single], d1[single], now_ms, dt_ms);
                s_tr.sweep_us = (uint32_t)(t1 - t0);
                s_tr.period_us = (uint32_t)(t0 - last_us);
                s_tr.sweep_count++;
                taskEXIT_CRITICAL(&s_pots_mux);
                last_us = t0;
            }
        } else {
            bool good = false;
            for (int attempt = 0; attempt < POTS_SCAN_RETRIES; attempt++) {
                if (pots_sweep_hw(all_addrs, POTS_NUM_ADDRS, r0, r1, d0, d1,
                                  adc_us, mux_us) != 0) {
                    break;
                }
                // Slip gate: count sensors whose two wipers cannot be reconciled
                // even by the geometric deadzone rule. A 1-step counter slip in
                // addresses 0..7 mispairs several sensors at once.
                int bad = 0;
                float dummy_ang;
                for (int i = 0; i < POTS_NUM; i++) {
                    if (!cynthia_pots_compute_angle(r0[i], r1[i], false, 0.0f, &dummy_ang)) {
                        bad++;
                    }
                }
                if (bad <= POTS_SHIFT_BAD_PAIRS) {
                    good = true;
                    break;
                }
                taskENTER_CRITICAL(&s_pots_mux);
                s_tr.retries++;
                taskEXIT_CRITICAL(&s_pots_mux);
            }
            int64_t t1 = esp_timer_get_time();
            // Even if every retry saw bad pairs, commit the last sweep so we
            // never freeze all 16 pots (median-of-3 absorbs transient slips).
            (void)good;
            taskENTER_CRITICAL(&s_pots_mux);
            for (int i = 0; i < POTS_NUM; i++) {
                pots_update_one_locked(i, r0[i], r1[i], d0[i], d1[i], now_ms, dt_ms);
            }
            s_tr.sweep_us = (uint32_t)(t1 - t0);
            s_tr.period_us = (uint32_t)(t0 - last_us);
            s_tr.sweep_count++;
            taskEXIT_CRITICAL(&s_pots_mux);
            last_us = t0;
        }

        // Yield 2 ms so Core 0 IDLE0 (TWDT) and cynthia_input_task run freely.
        vTaskDelay(pdMS_TO_TICKS(POTS_BG_DELAY_MS));
    }

    s_pots_task = NULL;
    vTaskDelete(NULL);
}

// --- Public C API (called from modtulip.c) ---

int cynthia_pots_init(int host, int clk, int rst, int cs, int sck, int mosi, int miso) {
    spi_bus_config_t bus;
    spi_device_interface_config_t dev;

    if (!s_tr_inited) {
        cynthia_pots_tracker_reset();
    }
    if (pots_spi != NULL) {
        return 0;
    }
    if (host != 2 && host != 3) {
        return -1;
    }
    pots_host = (host == 3) ? SPI3_HOST : SPI2_HOST;
    pots_clk = clk;
    pots_rst = rst;
    pots_cs = cs;
    pots_pin_out(clk);
    pots_pin_out(rst);
    pots_pin_out(cs);
    gpio_set_level(pots_clk, 0);
    gpio_set_level(pots_rst, 0);
    gpio_set_level(pots_cs, 1);

    memset(&bus, 0, sizeof(bus));
    bus.mosi_io_num = mosi;
    bus.miso_io_num = miso;
    bus.sclk_io_num = sck;
    bus.quadwp_io_num = -1;
    bus.quadhd_io_num = -1;
    bus.max_transfer_sz = 8;
    if (spi_bus_initialize(pots_host, &bus, SPI_DMA_DISABLED) != ESP_OK) {
        return -2;
    }
    memset(&dev, 0, sizeof(dev));
    dev.clock_speed_hz = pots_baud;
    dev.mode = 0;
    dev.spics_io_num = -1;
    dev.queue_size = 1;
    if (spi_bus_add_device(pots_host, &dev, &pots_spi) != ESP_OK) {
        spi_bus_free(pots_host);
        pots_spi = NULL;
        return -3;
    }
    pots_addr = 0;
    return 0;
}

void cynthia_pots_stop(void) {
    if (s_pots_task != NULL) {
        s_pots_stop_req = true;
        for (int w = 0; w < 50 && s_pots_task != NULL; w++) {
            vTaskDelay(pdMS_TO_TICKS(5));
        }
    }
    s_pots_stop_req = false;
}

bool cynthia_pots_start(void) {
    if (pots_spi == NULL) {
        return false;
    }
    if (s_pots_task != NULL) {
        return true;
    }
    cynthia_pots_tracker_reset();
    s_pots_stop_req = false;
    // Pin to Core 0 at low priority (ESP_TASK_PRIO_MIN + 1): never preempts
    // AMY audio render (MAX - 1) and stays completely independent of Core 1
    // MicroPython / OLED I2C flushes.
    BaseType_t ok = xTaskCreatePinnedToCore(
        cynthia_pots_task_fn,
        "cynthia_pots",
        3072,
        NULL,
        ESP_TASK_PRIO_MIN + 1,
        &s_pots_task,
        0
    );
    if (ok != pdPASS) {
        s_pots_task = NULL;
        return false;
    }
    // Let the first 3 sweeps land so median-of-3 and anchors are seeded cleanly.
    vTaskDelay(pdMS_TO_TICKS(20));
    return true;
}

void cynthia_pots_deinit(void) {
    cynthia_pots_stop();
    if (pots_spi != NULL) {
        spi_bus_remove_device(pots_spi);
        pots_spi = NULL;
    }
    if (pots_clk >= 0) {
        spi_bus_free(pots_host);
    }
    pots_clk = pots_rst = pots_cs = -1;
}

bool cynthia_pots_ready(void) {
    return pots_spi != NULL;
}

bool cynthia_pots_running(void) {
    return s_pots_task != NULL;
}

int cynthia_pots_sweep(const uint8_t *addrs, int n, uint16_t *out0, uint16_t *out1,
                       int settle_us, int mux_settle_us) {
    if (pots_spi == NULL) {
        return -1;
    }
    // If the background task is running, refuse raw bus access unless paused.
    if (s_pots_task != NULL && !s_tr.paused) {
        return -2;
    }
    return pots_sweep_hw(addrs, n, out0, out1, NULL, NULL, settle_us, mux_settle_us);
}

// Atomically read all 16 angles (0..1), drain accumulated turns, and (optionally)
// copy sub-deadband residuals (in turns) for LED feedback.
// Returns bitmask of pots with non-zero delta.
uint32_t cynthia_pots_poll(float *angles_01, float *deltas_turns, float *resids_turns) {
    uint32_t mask = 0;
    taskENTER_CRITICAL(&s_pots_mux);
    for (int i = 0; i < POTS_NUM; i++) {
        pot_state_t *p = &s_tr.pots[i];
        angles_01[i] = p->angle / 360.0f;
        float d = p->delta_deg;
        if (d != 0.0f) {
            deltas_turns[i] = d / 360.0f;
            p->delta_deg = 0.0f;
            mask |= (1U << i);
        } else {
            deltas_turns[i] = 0.0f;
        }
        if (resids_turns) {
            resids_turns[i] = p->resid_deg / 360.0f;
        }
    }
    taskEXIT_CRITICAL(&s_pots_mux);
    return mask;
}

void cynthia_pots_get_pot(int idx, uint16_t *raw0, uint16_t *raw1,
                          uint16_t *used0, uint16_t *used1,
                          int16_t *sd0, int16_t *sd1,
                          float *angle_deg, float *resid_deg,
                          uint32_t *pair_err, uint32_t *resyncs,
                          float *travel_deg, float *emit_deg) {
    if (idx < 0 || idx >= POTS_NUM) return;
    taskENTER_CRITICAL(&s_pots_mux);
    pot_state_t *p = &s_tr.pots[idx];
    *raw0 = p->raw0;
    *raw1 = p->raw1;
    *used0 = p->used0;
    *used1 = p->used1;
    *sd0 = p->sd0;
    *sd1 = p->sd1;
    *angle_deg = p->angle;
    *resid_deg = p->resid_deg;
    *pair_err = p->pair_err;
    *resyncs = p->resyncs;
    *travel_deg = p->travel_deg;
    *emit_deg = p->emit_deg;
    taskEXIT_CRITICAL(&s_pots_mux);
}

void cynthia_pots_get_stats(uint32_t *sweep_us, uint32_t *period_us,
                            uint32_t *sweep_count, uint32_t *glitches,
                            uint32_t *retries, bool *running, bool *paused) {
    taskENTER_CRITICAL(&s_pots_mux);
    *sweep_us = s_tr.sweep_us;
    *period_us = s_tr.period_us;
    *sweep_count = s_tr.sweep_count;
    *glitches = s_tr.glitches;
    *retries = s_tr.retries;
    *running = (s_pots_task != NULL);
    *paused = s_tr.paused;
    taskEXIT_CRITICAL(&s_pots_mux);
}

void cynthia_pots_set_config(float deadband_still, float deadband_move,
                             int mux_settle_us, int adc_settle_us,
                             int single_pot, int paused) {
    taskENTER_CRITICAL(&s_pots_mux);
    if (deadband_still >= 0.0f) s_tr.deadband_still = deadband_still;
    if (deadband_move >= 0.0f) s_tr.deadband_move = deadband_move;
    if (mux_settle_us >= 0) s_tr.mux_settle_us = mux_settle_us;
    if (adc_settle_us >= 0) s_tr.adc_settle_us = adc_settle_us;
    if (single_pot >= -1 && single_pot < POTS_NUM) s_tr.single_pot = single_pot;
    if (paused >= 0) s_tr.paused = (paused != 0);
    taskEXIT_CRITICAL(&s_pots_mux);
}

void cynthia_pots_reset_travel(void) {
    taskENTER_CRITICAL(&s_pots_mux);
    for (int i = 0; i < POTS_NUM; i++) {
        s_tr.pots[i].travel_deg = 0.0f;
        s_tr.pots[i].emit_deg = 0.0f;
        s_tr.pots[i].resyncs = 0;
    }
    s_tr.glitches = 0;
    taskEXIT_CRITICAL(&s_pots_mux);
}

// Configure or clear a direct C audio-block binding for physical pot `pot_idx`.
// kind=0 clears the binding.
void cynthia_pots_bind_param(int pot_idx, int kind, int synth_id, int osc_off,
                             int sign, float init_val, float aux, float alpha) {
    if (pot_idx < 0 || pot_idx >= POTS_NUM) return;
    if (init_val < 0.0f) init_val = 0.0f;
    else if (init_val > 1.0f) init_val = 1.0f;
    if (alpha <= 0.0f) alpha = 0.35f;
    else if (alpha > 1.0f) alpha = 1.0f;
    taskENTER_CRITICAL(&s_pots_mux);
    pot_bind_t *b = &s_binds[pot_idx];
    if (kind <= 0) {
        b->kind = POT_BIND_NONE;
        b->dirty = false;
        s_bind_mask &= ~(1U << pot_idx);
    } else {
        b->kind = (uint8_t)kind;
        b->synth = (uint8_t)synth_id;
        b->osc_offset = (uint8_t)osc_off;
        b->sign = (sign < 0) ? -1 : 1;
        b->target = init_val;
        b->current = init_val;
        b->aux = aux;
        b->alpha = alpha;
        b->dirty = false;
        s_bind_mask |= (1U << pot_idx);
    }
    taskEXIT_CRITICAL(&s_pots_mux);
}

void cynthia_pots_clear_binds(void) {
    taskENTER_CRITICAL(&s_pots_mux);
    memset(s_binds, 0, sizeof(s_binds));
    s_bind_mask = 0;
    taskEXIT_CRITICAL(&s_pots_mux);
}

void cynthia_pots_set_bind_suppress(uint32_t mask) {
    taskENTER_CRITICAL(&s_pots_mux);
    s_bind_suppress_mask = mask;
    taskEXIT_CRITICAL(&s_pots_mux);
}

// Audio-block smoother (called once per 256-sample block, 172.3 Hz at 44.1 kHz,
// from AMY's bus 0 postprocess hook on the render thread — zero locks with AMY
// render since we ARE on the audio render thread right before the next block's
// hold_and_modify()).
void cynthia_pots_audio_tick(void) {
    uint32_t mask = s_bind_mask;
    if (!mask || voice_to_base_osc == NULL) return;

    for (int i = 0; i < POTS_NUM; i++) {
        if (!(mask & (1U << i))) continue;

        uint8_t kind, synth_id, osc_off;
        float val, aux;
        taskENTER_CRITICAL(&s_pots_mux);
        pot_bind_t *b = &s_binds[i];
        if (!b->dirty || b->kind == POT_BIND_NONE) {
            taskEXIT_CRITICAL(&s_pots_mux);
            continue;
        }
        bool done = false;
        b->current = cynthia_pots_smooth_step(b->current, b->target, b->alpha, &done);
        if (done) b->dirty = false;
        kind = b->kind;
        synth_id = b->synth;
        osc_off = b->osc_offset;
        val = b->current;
        aux = b->aux;
        taskEXIT_CRITICAL(&s_pots_mux);

        uint16_t voices[MAX_VOICES_PER_INSTRUMENT];
        int nv = instrument_get_num_voices(synth_id, voices);
        if (nv <= 0) continue;

        // Compute the mapped AMY value once, then apply to every voice's osc.
        float mapped = 0.0f;
        if (kind == POT_BIND_JUNO_VCF_FREQ) {
            // Matches amy/juno.py update_vcf():
            // hz = 13.0 * 2^(0.0938 * 127 * val + aux), where aux = 0.75 * vcf_kbd
            // Cap at 19800 Hz (biquad ceiling f=0.45*44100 = 19845 Hz): higher
            // logfreq values add with EG0/kbd > 10.0 and wrap AMY's s8.23
            // exp2_lut() negative, slamming the filter between 4.4 Hz and 19.8 kHz
            // with full-scale 32767 digital distortion.
            float hz = 13.0f * exp2f(11.9126f * val + aux);
            if (hz > 19800.0f) hz = 19800.0f;
            mapped = logfreq_of_freq(hz);
        } else if (kind == POT_BIND_JUNO_VCF_RES) {
            // Matches amy/juno.py to_resonance(): 0.7 * 2^(4.0 * val)
            mapped = 0.7f * exp2f(4.0f * val);
        } else if (kind == POT_BIND_JUNO_VCF_LFO) {
            // Matches amy/juno.py update_vcf(): 1.25 * val
            mapped = 1.25f * val;
        } else {
            continue;
        }

        for (int v = 0; v < nv; v++) {
            uint16_t base = voice_to_base_osc[voices[v]];
            if (AMY_IS_UNSET(base)) continue;
            uint16_t osc = (uint16_t)(base + osc_off);
            if (osc >= AMY_OSCS || synth[osc] == NULL) continue;
            if (kind == POT_BIND_JUNO_VCF_FREQ) {
                synth[osc]->filter_logfreq_coefs[COEF_CONST] = mapped;
            } else if (kind == POT_BIND_JUNO_VCF_RES) {
                synth[osc]->resonance = mapped;
            } else if (kind == POT_BIND_JUNO_VCF_LFO) {
                synth[osc]->filter_logfreq_coefs[COEF_MOD0] = mapped;
            }
        }
    }
}

// Clamp filter_logfreq_coefs on active synths before AMY's exp2_lut wrap (>=10.0)
// is unnecessary if AMY itself clamps MAX_FILTER_LOGFREQ; see amy/src/amy.c.

#else // Host unit test accessors (non-ESP_PLATFORM)

float cynthia_pots_host_drain_deg(int idx) {
    if (idx < 0 || idx >= POTS_NUM) return 0.0f;
    float d = s_tr.pots[idx].delta_deg;
    s_tr.pots[idx].delta_deg = 0.0f;
    return d;
}

void cynthia_pots_host_get_info(int idx, float *angle, uint32_t *pair_err,
                                uint32_t *resyncs, uint32_t *glitches,
                                float *travel, float *emit) {
    if (idx < 0 || idx >= POTS_NUM) return;
    if (angle) *angle = s_tr.pots[idx].angle;
    if (pair_err) *pair_err = s_tr.pots[idx].pair_err;
    if (resyncs) *resyncs = s_tr.pots[idx].resyncs;
    if (glitches) *glitches = s_tr.glitches;
    if (travel) *travel = s_tr.pots[idx].travel_deg;
    if (emit) *emit = s_tr.pots[idx].emit_deg;
}

void cynthia_pots_host_set_deadband(float still_deg, float move_deg) {
    if (!s_tr_inited) cynthia_pots_tracker_reset();
    s_tr.deadband_still = still_deg;
    s_tr.deadband_move = move_deg;
}

#endif // ESP_PLATFORM
