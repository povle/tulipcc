// Host integration test. Link with cynthia_loop.c and AMY's ctest sources.
#include "amy.h"
#include "../cynthia_loop.h"
#include <assert.h>

void delay_ms(uint32_t ms) { (void)ms; }

static void tick(uint16_t bus, SAMPLE *buf, uint16_t len) {
    (void)buf;
    (void)len;
    if (!bus) cynthia_loop_tick();
}

static int render(int blocks) {
    int peak = 0;
    while (blocks--) {
        output_sample_type *out = amy_simple_fill_buffer();
        for (int i = 0; i < AMY_BLOCK_SIZE * AMY_NCHANS; i++) {
            int v = abs(out[i]);
            if (v > peak) peak = v;
        }
    }
    return peak;
}

static cynthia_loop_status_t status(void) {
    cynthia_loop_status_t s;
    cynthia_loop_status(&s);
    return s;
}

static void control(const char *action, int track, int value) {
    assert(cynthia_loop_control(action, track, value));
}

static void patch(int p) {
    amy_event e = amy_default_event();
    e.synth = 1;
    e.patch_number = p;
    e.num_voices = 8;
    amy_add_event(&e);
    render(8);
}

int main(void) {
    amy_config_t config = amy_default_config();
    config.features.default_synths = config.features.startup_bleep = 0;
    config.amy_external_bus_postprocess_hook = tick;
    amy_start(config);
    render(4);
    assert(!cynthia_loop_control("arm", 0, 0));
    patch(0);
    control("bars", 0, 1);
    control("arm", 0, 0);
    render(24);
    assert(!status().playing && status().armed == 0);
    cynthia_loop_key(60, 100);
    cynthia_loop_key(64, 90);
    assert(render(30) == 0); // no playback doubling the monitored keyboard
    cynthia_loop_key(60, 0);
    cynthia_loop_key(64, 0);
    assert(!cynthia_loop_control("bars", 0, 2));
    assert(render(315) == 0 && status().recording);
    render(1);
    assert(status().armed == -1 && status().counts[0] == 2);
    assert(render(20) > 10);
    // Repurpose the live synth. The two notes must still use the Juno voice.
    patch(128);
    assert(instrument_get_oscs_per_voice(20) == 6);
    assert(instrument_get_oscs_per_voice(1) == 8);
    for (int i = 1; i < 4; i++) {
        control("arm", i, 0);
        cynthia_loop_key(60, 100);
        render(10);
        cynthia_loop_key(60, 0);
        render(336);
        assert(status().armed == -1 && status().counts[i] == 1);
        assert(instrument_get_oscs_per_voice(20 + i) == 8);
    }
    for (int i = 0; i < 4; i++) control("mute", i, 1);
    render(500);
    assert(render(400) < 10);
    for (int i = 0; i < 4; i++) {
        control("mute", i, 0);
        assert(render(360) > 10);
        control("mute", i, 1);
        render(500);
    }
    control("arm", 1, 0);
    cynthia_loop_key(66, 100);
    render(20);
    control("bpm", 1, 240);
    render(164);
    assert(!status().recording && status().counts[1] == 2);
    control("undo", 1, 0);
    assert(status().counts[1] == 1 && !cynthia_loop_control("undo", 1, 0));
    control("level", 1, 30);
    assert(fabsf(instrument_get_level(21) - 0.3f) < 0.001f);
    control("stop", 1, 0);
    assert(!status().playing && status().position == 0);
    control("transpose", 1, -12);
    control("play", 1, 0);
    render(200);
    for (int i = 0; i < 4; i++) {
        control("clear", i, 0);
        assert(!instrument_number_exists(20 + i, NULL));
    }
    assert(!status().playing && instrument_number_exists(1, NULL));
    control("bars", 0, 4);
    control("arm", 0, 0);
    control("finish", 0, 0);
    assert(!instrument_number_exists(20, NULL));
    control("arm", 0, 0);
    for (int i = 0; i < LOOP_NOTES + 1; i++) {
        cynthia_loop_key(50, 100);
        render(2);
        cynthia_loop_key(50, 0);
    }
    control("finish", 0, 0);
    assert(status().counts[0] == LOOP_NOTES && !cynthia_loop_control("arm", 0, 0));
    control("clear", 0, 0);
    puts("PASS: four AMY tracks, patch isolation, looping, overdub, tempo, mixer, undo, capacity, teardown");
    return 0;
}
