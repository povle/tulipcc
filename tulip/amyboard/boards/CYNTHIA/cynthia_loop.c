// CYNTHIA four-track MIDI looper. The keyboard still monitors through synth 1.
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
#define BAR (4 * LOOP_PPQ)
#define TICK_COST (60 * AMY_SAMPLE_RATE)

typedef struct {
    uint16_t start, duration;  // zero duration = held key in uncommitted take
    uint8_t pitch, velocity;
} note_t;

typedef struct {
    uint16_t remaining;
    uint8_t pitch;
} voice_t;

typedef struct {
    note_t notes[LOOP_NOTES];
    // [0, committed) plays; [committed, count) is the pass in progress.
    uint8_t count, committed, undo;
    int8_t transpose;
    bool muted, flush, allocated, dispatching;
    voice_t voices[VOICES];
} track_t;

static track_t tracks[LOOP_TRACKS];
static uint16_t length = 2 * BAR, position, bpm = 120, left;
static uint32_t fraction;
static int armed = -1;
static bool playing, first_tick, pending_flush;

// Clone the edited voice, not just its ROM patch number. AMY rebases all
// oscillator links. Don't copy global effects, MIDI mappings or held notes.
// This runs on the VM task, never in the render or input callbacks.
static bool copy_sound(int index) {
    int dest = FIRST_SYNTH + index;
    if (!instrument_number_exists(1, NULL) || instrument_number_exists(dest, NULL)) return false;
    amy_event e;
    void *state = yield_synth_events(1, &e, false, NULL);
    if (!state || !e.oscs_per_voice || e.oscs_per_voice > 8) return false;
    // Leave room for eight live DX7 voices on the normal built-in engines.
    // 4 tracks x 3 voices x 8 oscillators + 64 live = 160 of AMY's 250.
    e.synth = dest;
    e.num_voices = VOICES;
    amy_add_event(&e);
    if (instrument_get_num_voices(dest, NULL) != VOICES) return false;
    while (state) {
        state = yield_synth_events(1, &e, false, state);
        e.synth = dest;
        amy_add_event(&e);
    }
    return true;
}

// A clear can race the last batch of note-offs. Only the VM frees synths,
// and only after the audio task has stopped using that track.
static void retire_empty(void) {
    for (int i = 0; i < LOOP_TRACKS; i++) {
        track_t *t = &tracks[i];
        LOCK();
        bool drop = t->allocated && !t->count && armed != i && !t->dispatching;
        if (drop) memset(t, 0, sizeof(*t));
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
    playing = first_tick = true;
}

static void close_note(note_t *n) {
    int elapsed = position - n->start;
    if (elapsed < 0) elapsed += length;
    n->duration = elapsed ? elapsed : 1;
}

static void finish(void) {
    if (armed < 0) return;
    track_t *t = &tracks[armed];
    if (t->count > t->committed) {
        for (int i = t->committed; i < t->count; i++) {
            note_t *n = &t->notes[i];
            if (!n->duration) {
                // A key held for the entire pass ends at its own onset.
                if (!left && position == n->start) n->duration = length;
                else close_note(n);
            }
        }
        t->undo = t->committed;
        t->committed = t->count;
    }
    left = 0;
    armed = -1;
}

void cynthia_loop_key(uint8_t note, uint8_t velocity) {
    LOCK();
    if (armed >= 0) {
        track_t *t = &tracks[armed];
        for (int i = t->count - 1; i >= t->committed; i--) {
            note_t *n = &t->notes[i];
            if (n->pitch == note && !n->duration) {
                close_note(n);
                break;
            }
        }
        if (velocity && t->count < LOOP_NOTES) {
            if (!playing) start();
            // Punch in anywhere. Capture exactly one revolution from the
            // first key, even if the player starts on the last beat.
            if (!left) left = length;
            t->notes[t->count++] = (note_t){ position, 0, note, velocity };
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
    } else if (!strcmp(action, "bpm") && value >= 40 && value <= 240) {
        bpm = value;
    } else if (!strcmp(action, "bars") && !any_notes() && armed < 0 &&
               (value == 1 || value == 2 || value == 4)) {
        length = value * BAR;
    } else if (!strcmp(action, "level") && t->count && value >= 0 && value <= 100) {
        UNLOCK();
        amy_event e = amy_default_event();
        e.synth = FIRST_SYNTH + index;
        e.synth_level = value * 0.01f;
        amy_add_event(&e);
        return true;
    } else if (!strcmp(action, "mute") && t->count) {
        t->muted = value != 0;
        t->flush = t->flush || t->muted;
    } else if (!strcmp(action, "transpose") && value >= -12 && value <= 12 && t->count) {
        t->transpose = value;
        t->flush = true;
    } else if (!strcmp(action, "clear") || (!strcmp(action, "undo") && armed < 0 && t->count > t->undo)) {
        if (armed == index) {
            armed = -1;
            left = 0;
        }
        t->count = t->committed = !strcmp(action, "clear") ? 0 : t->undo;
        t->flush = true;
        pending_flush = true;
        if (!any_notes()) {
            playing = false;
            position = 0;
        }
    } else ok = false;
    UNLOCK();
    if (!arm) retire_empty();
    return ok;
}

void cynthia_loop_status(cynthia_loop_status_t *out) {
    retire_empty();
    LOCK();
    *out = (cynthia_loop_status_t){ .position = position, .length = length, .bpm = bpm,
        .armed = armed, .playing = playing, .recording = left != 0 };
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

// One pass through a track per block. Bound dispatch to three offs + three
// ons even for dense chords. Keep AMY calls outside the cross-core lock.
static void render_track(int index, int advance, bool initial) {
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
    if (playing && !t->muted && t->committed && (advance || initial)) {
        for (int i = 0; i < t->committed && ons < VOICES; i++) {
            const note_t *n = &t->notes[i];
            int age = position - n->start;
            if (age < 0) age += length;
            if (initial ? age != 0 : age >= advance) continue;
            int pitch = n->pitch + t->transpose;
            if (pitch < 0 || pitch > 127) continue;
            int slot = -1;
            for (int j = 0; j < VOICES; j++) {
                voice_t *v = &t->voices[j];
                if (!v->remaining) slot = j;
                else if (v->pitch == pitch) {
                    slot = -1;  // don't double-trigger overlapping overdubs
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
    int advance = 0;
    bool initial = playing && first_tick;
    if (initial) first_tick = false;
    else if (playing) {
        // Accumulate in beat space. No integer samples-per-tick rounding,
        // no phase reset on tempo changes, and no UI clock in the audio path.
        fraction += AMY_BLOCK_SIZE * bpm * LOOP_PPQ;
        while (fraction >= TICK_COST) {
            fraction -= TICK_COST;
            advance++;
            if (++position == length) position = 0;
            if (left && !--left) finish();
        }
    }
    UNLOCK();
    for (int i = 0; i < LOOP_TRACKS; i++) render_track(i, advance, initial);
}
