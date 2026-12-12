// cynthia_seq.c - Sample-locked 16-step polyphonic sequencer engine on Core 0
//
// Why this lives in C on the AMY audio-block / Core-0 clock instead of inside
// Core 1's Python UI poll:
//   - Turning synth knobs (Juno/DX7/Sampler) runs Python `amy.send()`, OLED
//     draws, and NeoPixel RMT writes on Core 1. Any 15-80 ms Core-1 stall
//     directly stretched or bunched steps when timing lived in Python `_poll`.
//   - Running step advancement inside `cynthia_seq_audio_tick()` (called from
//     `cynthia_bus_postprocess_hook()` once per 256-sample audio block,
//     172.3 Hz / 5.805 ms) locks the sequencer to the exact I2S audio sample
//     clock (`44100 Hz`), completely immune to Core-1 UI, knob sweeps, OLED
//     flushes, LED writes, or flash saves.
//   - Changing BPM or division mid-step rescales the remaining sample phase
//     proportionally, so tempo sweeps feel butter-smooth with zero glitches.

#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <math.h>

#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "amy.h"
extern void midi_local(uint8_t *bytes, uint16_t len);
#endif

#define CSEQ_MAX_STEPS 16
#define CSEQ_MAX_POLY  6
#define CSEQ_SR        44100.0
#define CSEQ_BLOCK     256

typedef struct {
    uint8_t count;
    uint8_t notes[CSEQ_MAX_POLY];
} cseq_step_t;

static cseq_step_t s_steps[CSEQ_MAX_STEPS];
static uint8_t s_length = CSEQ_MAX_STEPS;
static uint16_t s_bpm = 120;
static float s_spq = 4.0f;       // steps per quarter note (4=1/16, 2=1/8, 3=1/8T, 1=1/4)
static uint8_t s_gate_pct = 75;
static uint8_t s_velocity = 100;
static uint8_t s_channel = 0;

static volatile bool s_playing = false;
static volatile int8_t s_play_step = -1;
static volatile uint32_t s_step_gen = 0;  // incremented on every step advance

// Phase accumulators in audio samples (exact double precision -> zero drift).
static double s_period_samp = 5512.5;   // 120 BPM 1/16 at 44100 Hz = 5512.5 samples
static double s_step_phase = 0.0;       // samples elapsed in current step
static double s_gate_samp = 0.0;        // sample offset for gate-off (0 = off/done)

// Currently sounding notes owned by the sequencer (for clean release).
static uint8_t s_snd_count = 0;
static uint8_t s_snd_ch[CSEQ_MAX_POLY];
static uint8_t s_snd_note[CSEQ_MAX_POLY];

#ifdef ESP_PLATFORM
static portMUX_TYPE s_seq_mux = portMUX_INITIALIZER_UNLOCKED;
#define SEQ_LOCK()   taskENTER_CRITICAL(&s_seq_mux)
#define SEQ_UNLOCK() taskEXIT_CRITICAL(&s_seq_mux)
#else
#define SEQ_LOCK()   do {} while (0)
#define SEQ_UNLOCK() do {} while (0)
static void (*s_host_midi_cb)(const uint8_t *msg, uint8_t len) = NULL;
void cynthia_seq_set_host_midi_cb(void (*cb)(const uint8_t *, uint8_t)) {
    s_host_midi_cb = cb;
}
#endif

static inline void seq_emit_midi(uint8_t b0, uint8_t b1, uint8_t b2) {
    uint8_t msg[3] = { b0, b1, b2 };
#ifdef ESP_PLATFORM
    midi_local(msg, 3);
#else
    if (s_host_midi_cb) s_host_midi_cb(msg, 3);
#endif
}

static inline double calc_period_samp(uint16_t bpm, float spq) {
    if (bpm < 30) bpm = 30;
    if (spq < 0.5f) spq = 0.5f;
    double p = (60.0 * CSEQ_SR) / ((double)bpm * (double)spq);
    if (p < 882.0) p = 882.0; // >= 20 ms safety floor
    return p;
}

static void emit_note_batch(const uint8_t *chs, const uint8_t *notes, uint8_t count,
                            uint8_t status_hi, uint8_t vel) {
    for (uint8_t i = 0; i < count; i++) {
        seq_emit_midi((uint8_t)(status_hi | (chs[i] & 0x0F)),
                      (uint8_t)(notes[i] & 0x7F), vel);
    }
}

void cynthia_seq_set_step(int idx, const uint8_t *notes, int count) {
    if (idx < 0 || idx >= CSEQ_MAX_STEPS) return;
    if (count < 0) count = 0;
    if (count > CSEQ_MAX_POLY) count = CSEQ_MAX_POLY;
    SEQ_LOCK();
    s_steps[idx].count = (uint8_t)count;
    for (int i = 0; i < count; i++) {
        s_steps[idx].notes[i] = notes[i] & 0x7F;
    }
    SEQ_UNLOCK();
}

void cynthia_seq_clear_all(void) {
    SEQ_LOCK();
    memset(s_steps, 0, sizeof(s_steps));
    SEQ_UNLOCK();
}

void cynthia_seq_set_params(int bpm, int length, float spq, int gate_pct, int velocity, int channel) {
    if (bpm < 40) bpm = 40;
    if (bpm > 240) bpm = 240;
    if (length < 1) length = 1;
    if (length > CSEQ_MAX_STEPS) length = CSEQ_MAX_STEPS;
    if (spq < 0.5f) spq = 0.5f;
    if (gate_pct < 15) gate_pct = 15;
    if (gate_pct > 95) gate_pct = 95;
    if (velocity < 1) velocity = 1;
    if (velocity > 127) velocity = 127;
    if (channel < 0) channel = 0;
    if (channel > 15) channel = 15;

    SEQ_LOCK();
    double old_p = s_period_samp;
    double new_p = calc_period_samp((uint16_t)bpm, spq);
    s_bpm = (uint16_t)bpm;
    s_length = (uint8_t)length;
    s_spq = spq;
    s_gate_pct = (uint8_t)gate_pct;
    s_velocity = (uint8_t)velocity;
    s_channel = (uint8_t)channel;
    if (s_playing && old_p > 0.0 && new_p != old_p) {
        // Proportionally preserve fractional position within the current step
        // so live BPM / division tweaks never stretch, skip, or lose tempo.
        double frac = s_step_phase / old_p;
        if (frac < 0.0) frac = 0.0;
        if (frac > 1.0) frac = 1.0;
        s_step_phase = frac * new_p;
    }
    s_period_samp = new_p;
    if (s_playing && s_gate_samp > 0.0) {
        double g = (new_p * (double)s_gate_pct) / 100.0;
        if (g < 662.0) g = 662.0; // >= 15 ms
        s_gate_samp = g;
    }
    if (s_play_step >= (int8_t)s_length) {
        s_play_step = 0;
    }
    SEQ_UNLOCK();
}

void cynthia_seq_start(void) {
    uint8_t off_ch[CSEQ_MAX_POLY], off_n[CSEQ_MAX_POLY], off_cnt = 0;
    uint8_t on_ch[CSEQ_MAX_POLY], on_n[CSEQ_MAX_POLY], on_cnt = 0;
    uint8_t vel = 100;

    SEQ_LOCK();
    off_cnt = s_snd_count;
    for (uint8_t i = 0; i < off_cnt; i++) {
        off_ch[i] = s_snd_ch[i];
        off_n[i] = s_snd_note[i];
    }
    s_snd_count = 0;

    s_period_samp = calc_period_samp(s_bpm, s_spq);
    s_step_phase = 0.0;
    s_play_step = 0;
    s_step_gen++;
    s_playing = true;

    cseq_step_t *st = &s_steps[0];
    on_cnt = st->count;
    vel = s_velocity;
    for (uint8_t i = 0; i < on_cnt; i++) {
        on_ch[i] = s_channel;
        on_n[i] = st->notes[i];
        s_snd_ch[i] = s_channel;
        s_snd_note[i] = st->notes[i];
    }
    s_snd_count = on_cnt;
    if (on_cnt > 0) {
        double g = (s_period_samp * (double)s_gate_pct) / 100.0;
        if (g < 662.0) g = 662.0;
        s_gate_samp = g;
    } else {
        s_gate_samp = 0.0;
    }
    SEQ_UNLOCK();

    // Emit MIDI outside critical section (midi_local takes its own mutex).
    if (off_cnt) emit_note_batch(off_ch, off_n, off_cnt, 0x80, 0);
    if (on_cnt)  emit_note_batch(on_ch, on_n, on_cnt, 0x90, vel);
}

void cynthia_seq_stop(void) {
    uint8_t off_ch[CSEQ_MAX_POLY], off_n[CSEQ_MAX_POLY], off_cnt = 0;

    SEQ_LOCK();
    s_playing = false;
    s_play_step = -1;
    s_gate_samp = 0.0;
    off_cnt = s_snd_count;
    for (uint8_t i = 0; i < off_cnt; i++) {
        off_ch[i] = s_snd_ch[i];
        off_n[i] = s_snd_note[i];
    }
    s_snd_count = 0;
    SEQ_UNLOCK();

    if (off_cnt) emit_note_batch(off_ch, off_n, off_cnt, 0x80, 0);
}

void cynthia_seq_status(bool *playing, int8_t *play_step, uint32_t *gen) {
    SEQ_LOCK();
    if (playing) *playing = s_playing;
    if (play_step) *play_step = s_play_step;
    if (gen) *gen = s_step_gen;
    SEQ_UNLOCK();
}

// Called once per 256-sample AMY audio block (172.3 Hz, exact I2S sample clock).
// Zero heap allocation, zero blocking on Core 1, rock-steady tempo even while
// sweeping knobs, redrawing OLED, or saving settings.
void cynthia_seq_audio_tick(void) {
    if (!s_playing) return;

    uint8_t off_ch[CSEQ_MAX_POLY], off_n[CSEQ_MAX_POLY], off_cnt = 0;
    uint8_t on_ch[CSEQ_MAX_POLY], on_n[CSEQ_MAX_POLY], on_cnt = 0;
    uint8_t vel = 100;

    SEQ_LOCK();
    if (!s_playing) {
        SEQ_UNLOCK();
        return;
    }
    s_step_phase += (double)CSEQ_BLOCK;

    // 1. Gate-off check (if before next step boundary)
    if (s_snd_count > 0 && s_gate_samp > 0.0 && s_step_phase >= s_gate_samp
            && s_step_phase < s_period_samp) {
        off_cnt = s_snd_count;
        for (uint8_t i = 0; i < off_cnt; i++) {
            off_ch[i] = s_snd_ch[i];
            off_n[i] = s_snd_note[i];
        }
        s_snd_count = 0;
        s_gate_samp = 0.0;
    }

    // 2. Step advance check (exact sample phase carry-over -> 0.00% tempo drift)
    if (s_step_phase >= s_period_samp) {
        s_step_phase -= s_period_samp;
        if (s_step_phase >= s_period_samp) {
            s_step_phase = fmod(s_step_phase, s_period_samp);
        }
        // Release any still-sounding notes from previous step
        if (s_snd_count > 0) {
            off_cnt = s_snd_count;
            for (uint8_t i = 0; i < off_cnt; i++) {
                off_ch[i] = s_snd_ch[i];
                off_n[i] = s_snd_note[i];
            }
            s_snd_count = 0;
        }
        int8_t nxt = (int8_t)((s_play_step + 1) % (int8_t)s_length);
        s_play_step = nxt;
        s_step_gen++;

        cseq_step_t *st = &s_steps[nxt];
        on_cnt = st->count;
        vel = s_velocity;
        for (uint8_t i = 0; i < on_cnt; i++) {
            on_ch[i] = s_channel;
            on_n[i] = st->notes[i];
            s_snd_ch[i] = s_channel;
            s_snd_note[i] = st->notes[i];
        }
        s_snd_count = on_cnt;
        if (on_cnt > 0) {
            double g = (s_period_samp * (double)s_gate_pct) / 100.0;
            if (g < 662.0) g = 662.0;
            s_gate_samp = g;
        } else {
            s_gate_samp = 0.0;
        }
    }
    SEQ_UNLOCK();

    if (off_cnt) emit_note_batch(off_ch, off_n, off_cnt, 0x80, 0);
    if (on_cnt)  emit_note_batch(on_ch, on_n, on_cnt, 0x90, vel);
}
