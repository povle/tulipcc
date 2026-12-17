// CYNTHIA four-track MIDI looper. Synth 1 and bus 0 monitor the keyboard.
// Track synths live above MIDI channels 1..16 so their notes never feed back
// through the keyboard tap, BLE or the step editor.
#include "cynthia_loop.h"
#include "amy.h"
#include <string.h>

#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
static portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
#define LOCK() taskENTER_CRITICAL(&mux)
#define UNLOCK() taskEXIT_CRITICAL(&mux)
#else
#define LOCK() ((void)0)
#define UNLOCK() ((void)0)
#endif

#define FIRST_SYNTH 20
#define VOICES 3
#define FIRST_SAMPLE 1024

// AMY exports these alongside osc_to_voice and config_* but not in amy.h.
extern uint16_t *voice_to_base_osc;
extern void dealloc_echo_delay_lines(uint16_t bus);
extern void dealloc_chorus_delay_lines(uint16_t bus);
extern void dealloc_reverb_delay_lines(uint16_t bus);

typedef struct {
    uint32_t start, duration; // zero duration = held key in uncommitted take
    uint8_t pitch, velocity;
} note_t;

typedef struct {
    uint32_t remaining;
    uint8_t pitch;
} voice_t;

typedef struct {
    // [0, committed) plays; [committed, count) is the take in progress.
    uint8_t count, committed, undo, level;
    uint16_t sample;
    int8_t transpose;
    bool muted, flush, allocated, dispatching;
    voice_t voices[VOICES];
} track_t;

// Snapshot only the controls. Delay lines, filter history and LFOs are private.
typedef struct {
    SAMPLE eq[3];
    float volume, chorus, depth, lfo, echo, delay, max_delay, feedback, filter;
    float reverb, liveness, damping, xover;
    uint16_t chorus_delay;
} mix_t;

static track_t tracks[LOOP_TRACKS];
static note_t notes[LOOP_TRACKS][LOOP_NOTES];
static mix_t mix[LOOP_TRACKS];
static uint8_t pending_mix;
static uint8_t speed = 100, fraction;
static uint32_t position, length; // zero length until the first punch-out
static uint32_t take_clock; // unwrapped, so an overdub can span multiple revolutions
static int armed = -1;
static bool playing, first_tick, pending_flush;

// VM only. Leave recorded sampler slots pinned when trimming or re-recording.
uint16_t cynthia_loop_free_preset(void) {
    uint16_t preset = FIRST_SAMPLE;
    for (int i = 0; i < LOOP_TRACKS; i++) {
        if (tracks[i].sample == preset) {
            preset++;
            i = -1;
        }
    }
    return preset;
}

static mix_t snapshot(uint16_t bus) {
    const bus_state_t *s = amy_global.bus[bus];
    float filter = S2F(s->echo.filter_coef);
    // config_echo compensates the feedback gain for a negative filter pole.
    return (mix_t){
        .eq = {s->eq.eq[0], s->eq.eq[1], s->eq.eq[2]}, .volume = amy_global.volume[bus],
        .chorus = S2F(s->chorus.level), .chorus_delay = s->chorus.max_delay,
        .lfo = s->chorus.lfo_freq, .depth = s->chorus.depth,
        .echo = S2F(s->echo.level), .filter = filter,
        .delay = (s->echo.delay_samples + 0.5f) * 1000.f / AMY_SAMPLE_RATE,
        .max_delay = (s->echo.max_delay_samples + 0.5f) * 1000.f / AMY_SAMPLE_RATE,
        .feedback = S2F(s->echo.feedback) * (filter < 0 ? 1 - filter : 1),
        .reverb = S2F(s->reverb.level), .liveness = s->reverb.liveness,
        .damping = s->reverb.damping, .xover = s->reverb.xover_hz,
    };
}

// Only the render task can retire effect buffers safely. Apply changes after
// processing the bus, before the next block generates its chorus modulation.
bool cynthia_loop_bus_audible(uint16_t bus) {
    int i = bus - 1;
    mix_t m;
    LOCK();
    bool audible = playing && tracks[i].committed && !tracks[i].muted;
    bool update = pending_mix & (1 << i);
    uint8_t level = tracks[i].level;
    float volume = mix[i].volume;
    if (update) {
        pending_mix &= ~(1 << i);
        m = mix[i];
    }
    UNLOCK();
    amy_global.volume[bus] = volume * (level * 0.01f);
    if (!update) return audible;
    bus_state_t *s = amy_global.bus[bus];
    dealloc_echo_delay_lines(bus);
    dealloc_chorus_delay_lines(bus);
    dealloc_reverb_delay_lines(bus);
    s->reverb.rev = NULL;
    reset_parametric(bus);
    memcpy(s->eq.eq, m.eq, sizeof(m.eq));
    if (AMY_HAS_CHORUS) config_chorus(bus, m.chorus, m.chorus_delay, m.lfo, m.depth);
    if (AMY_HAS_ECHO) config_echo(bus, m.echo, m.delay, m.max_delay, m.feedback, m.filter);
    if (AMY_HAS_REVERB) config_reverb(bus, m.reverb, m.liveness, m.damping, m.xover);
    return false;
}

// VM only. Clone the edited voice, not just its ROM patch number. AMY rebases
// oscillator links. Don't copy held notes, MIDI mappings or live pitch bend.
static bool copy_sound(int index) {
    int dest = FIRST_SYNTH + index;
    if (!instrument_number_exists(1, NULL) || instrument_number_exists(dest, NULL)) return false;
    amy_event e;
    void *state = yield_synth_events(1, &e, false, NULL);
    if (!state || !e.oscs_per_voice || e.oscs_per_voice > 8) return false;
    uint16_t voices[MAX_VOICES_PER_INSTRUMENT];
    instrument_get_num_voices(1, voices);
    uint16_t base = voice_to_base_osc[voices[0]];
    // 4 tracks x 3 voices x 8 oscillators + 64 live = 160 of AMY's 250.
    e.synth = dest;
    e.bus = index + 1;
    e.num_voices = VOICES;
    amy_add_event(&e);
    if (instrument_get_num_voices(dest, NULL) != VOICES) return false;
    while (state) {
        state = yield_synth_events(1, &e, false, state);
        e.synth = dest;
        e.bus = index + 1;
        e.freq_coefs[COEF_BEND] = e.filter_freq_coefs[COEF_BEND] = 0;
        e.amp_coefs[COEF_BEND] = e.pan_coefs[COEF_BEND] = e.duty_coefs[COEF_BEND] = 0;
        // yield_synth_events omits wave mode and distortion settings.
        const struct synthinfo *src = synth[base + e.osc];
        if (src) {
            e.mode = src->mode;
            if (AMY_WAVE_IS_PCM(src->wave)) tracks[index].sample = src->preset;
            if (src->dist.type) {
                e.dist_type = src->dist.type;
                e.dist_drive = src->dist.drive;
                e.dist_rate = src->dist.rate;
                e.dist_bits = src->dist.bits;
                e.dist_mix = src->dist.mix;
            }
        }
        amy_add_event(&e);
    }
    mix_t sound = snapshot(instrument_get_bus(1));
    LOCK();
    tracks[index].level = 100;
    mix[index] = sound;
    pending_mix |= 1 << index;
    UNLOCK();
    return true;
}

// A clear can race the last batch of note-offs. Only the VM frees synths,
// and only after the audio task has stopped using that track.
static void retire_empty(void) {
    for (int i = 0; i < LOOP_TRACKS; i++) {
        track_t *t = &tracks[i];
        LOCK();
        bool drop = t->allocated && !t->count && armed != i && !t->dispatching;
        if (drop) {
            *t = (track_t){0};
            mix[i] = (mix_t){ .eq = {F2S(1), F2S(1), F2S(1)} };
            pending_mix |= 1 << i;
        }
        UNLOCK();
        if (drop && instrument_number_exists(FIRST_SYNTH + i, NULL)) {
            amy_event e = amy_default_event();
            e.synth = FIRST_SYNTH + i;
            e.num_voices = 0;
            amy_add_event(&e);
        }
    }
}

static void start(void) {
    fraction = position = 0;
    playing = true;
    first_tick = length != 0;
}

static void close_note(note_t *n) {
    uint32_t elapsed = take_clock - n->start;
    n->duration = elapsed ? elapsed : 1;
}

static void finish(void) {
    if (armed < 0) return;
    track_t *t = &tracks[armed];
    if (t->count > t->committed) {
        if (!length) {
            // Include even a final onset in the same block as the stop press.
            uint32_t last = notes[armed][t->count - 1].start;
            length = take_clock > last ? take_clock : last + 1;
            start();
        }
        for (int i = t->committed; i < t->count; i++) {
            note_t *n = &notes[armed][i];
            if (!n->duration) close_note(n);
            if (n->start >= length) n->start %= length;
            if (n->duration > length) n->duration = length;
        }
        t->undo = t->committed;
        t->committed = t->count;
    }
    armed = -1;
}

bool cynthia_loop_punch_out(void) {
    LOCK();
    bool consumed = armed >= 0;
    finish();
    UNLOCK();
    return consumed;
}

void cynthia_loop_key(uint8_t note, uint8_t velocity) {
    LOCK();
    if (armed >= 0) {
        track_t *t = &tracks[armed];
        for (int i = t->count - 1; i >= t->committed; i--) {
            note_t *n = &notes[armed][i];
            if (n->pitch == note && !n->duration) {
                close_note(n);
                break;
            }
        }
        if (velocity && t->count < LOOP_NOTES) {
            if (!playing) start();
            if (t->count == t->committed) take_clock = position;
            notes[armed][t->count++] = (note_t){ take_clock, 0, note, velocity };
        }
    }
    UNLOCK();
}

static bool any_notes(void) {
    for (int i = 0; i < LOOP_TRACKS; i++) if (tracks[i].count) return true;
    return false;
}

bool cynthia_loop_control(const char *action, int index, int value) {
    if (index < 0 || index >= LOOP_TRACKS) return false;
    track_t *t = &tracks[index];
    bool arm = !strcmp(action, "arm");
    if (arm) {
        retire_empty();
        LOCK();
        bool available = armed < 0 && t->count < LOOP_NOTES;
        bool empty = !t->count;
        UNLOCK();
        if (!available || (empty && !copy_sound(index))) return false;
    }
    bool ok = true;
    LOCK();
    if (arm) {
        t->allocated = true;
        t->muted = false;
        armed = index;
    } else if (!strcmp(action, "finish")) {
        finish();
    } else if (!strcmp(action, "stop")) {
        finish();
        playing = false;
        position = 0;
        for (int i = 0; i < LOOP_TRACKS; i++) tracks[i].flush = true;
        pending_flush = true;
    } else if (!strcmp(action, "play") && !playing && any_notes()) {
        start();
    } else if (!strcmp(action, "speed") && value >= 50 && value <= 200) {
        speed = value;
    } else if (!strcmp(action, "level") && t->count && value >= 0 && value <= 100) {
        t->level = value;
    } else if (!strcmp(action, "mute") && t->count) {
        t->muted = value != 0;
        t->flush = t->flush || t->muted;
    } else if (!strcmp(action, "transpose") && value >= -12 && value <= 12 && t->count) {
        t->transpose = value;
        t->flush = true;
    } else if (!strcmp(action, "clear") || (!strcmp(action, "undo") && armed < 0 && t->count > t->undo)) {
        if (armed == index) armed = -1;
        t->count = t->committed = !strcmp(action, "clear") ? 0 : t->undo;
        t->flush = true;
        pending_flush = true;
        if (!any_notes()) {
            playing = false;
            position = length = 0;
        }
    } else ok = false;
    UNLOCK();
    if (!arm) retire_empty();
    return ok;
}

void cynthia_loop_status(cynthia_loop_status_t *out) {
    retire_empty();
    LOCK();
    *out = (cynthia_loop_status_t){ .position = position, .length = length,
        .speed = speed, .armed = armed, .playing = playing,
        .recording = armed >= 0 && tracks[armed].count > tracks[armed].committed };
    for (int i = 0; i < LOOP_TRACKS; i++) {
        out->counts[i] = tracks[i].count;
        if (tracks[i].muted) out->muted |= 1 << i;
    }
    UNLOCK();
}

static void emit(int index, int pitch, int velocity) {
    amy_event e = amy_default_event();
    e.synth = FIRST_SYNTH + index;
    e.note_source_channel = e.synth;
    e.midi_note = pitch;
    e.velocity = velocity * (1.0f / 127.0f);
    amy_add_event(&e);
}

// At most three offs and three ons per track per block. Keep AMY dispatch
// outside the cross-core lock. All four tracks see the same transport edge.
static void render_track(int index, unsigned advance, bool initial) {
    track_t *t = &tracks[index];
    uint8_t off[VOICES], on[VOICES], vel[VOICES];
    int offs = 0, ons = 0;
    LOCK();
    for (int i = 0; i < VOICES; i++) {
        voice_t *v = &t->voices[i];
        if (!v->remaining) continue;
        if (t->flush || v->remaining <= advance) {
            off[offs++] = v->pitch;
            v->remaining = 0;
        } else v->remaining -= advance;
    }
    t->flush = false;
    if (playing && !first_tick && !t->muted && t->committed && (advance || initial)) {
        for (int i = 0; i < t->committed && ons < VOICES; i++) {
            const note_t *n = &notes[index][i];
            uint32_t age = position - n->start;
            if (position < n->start) age += length;
            if (initial ? age != 0 : age >= advance) continue;
            int pitch = n->pitch + t->transpose;
            if (pitch < 0 || pitch > 127) continue;
            int slot = -1;
            for (int j = 0; j < VOICES; j++) {
                voice_t *v = &t->voices[j];
                if (!v->remaining) slot = j;
                else if (v->pitch == pitch) {
                    slot = -1;
                    break;
                }
            }
            if (slot < 0) continue;
            t->voices[slot] = (voice_t){ n->duration > age ? n->duration - age : 1, pitch };
            on[ons] = pitch;
            vel[ons++] = n->velocity;
        }
    }
    t->dispatching = offs || ons;
    UNLOCK();
    if (!offs && !ons) return;
    for (int i = 0; i < offs; i++) emit(index, off[i], 0);
    for (int i = 0; i < ons; i++) emit(index, on[i], vel[i]);
    LOCK();
    t->dispatching = false;
    UNLOCK();
}

void cynthia_loop_tick(void) {
    LOCK();
    if (!playing && !pending_flush) {
        UNLOCK();
        return;
    }
    pending_flush = false;
    bool initial = playing && first_tick;
    first_tick = false;
    unsigned advance = 0;
    if (playing && !initial) {
        unsigned ticks = fraction + speed;
        fraction = ticks % 100;
        advance = ticks / 100;
        position += advance;
        if (length) while (position >= length) position -= length;
        if (armed >= 0 && tracks[armed].count > tracks[armed].committed) take_clock += advance;
    }
    UNLOCK();
    for (int i = 0; i < LOOP_TRACKS; i++) render_track(i, advance, initial);
}
