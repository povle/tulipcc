// Host integration test. Link with cynthia_loop.c and AMY's ctest sources.
#include "amy.h"
#include "../cynthia_loop.h"
#include <assert.h>
#include <string.h>

void delay_ms(uint32_t ms) { (void)ms; }
static float peak[1 + LOOP_TRACKS];

static void tick(uint16_t bus, SAMPLE *buf, uint16_t len) {
    if (!bus) cynthia_loop_tick();
    else if (!cynthia_loop_bus_audible(bus)) memset(buf, 0, len * AMY_NCHANS * sizeof(*buf));
    for (int i = 0; i < len * AMY_NCHANS; i++) {
        float value = fabsf(S2F(buf[i]));
        if (value > peak[bus]) peak[bus] = value;
    }
}

static int render(int blocks) {
    memset(peak, 0, sizeof(peak));
    int max = 0;
    while (blocks--) {
        output_sample_type *out = amy_simple_fill_buffer();
        for (int i = 0; i < AMY_BLOCK_SIZE * AMY_NCHANS; i++) {
            int v = abs(out[i]);
            if (v > max) max = v;
        }
    }
    return max;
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

static void live_fx(float low, float wet) {
    amy_event e = amy_default_event();
    e.bus = 0;
    e.eq_l = low;
    e.chorus_level = e.echo_level = e.reverb_level = wet;
    amy_add_event(&e);
    render(4);
}

static void check_sampler(void) {
    assert(cynthia_loop_free_preset() == 1024);
    int16_t *data = pcm_load(1024, 256, AMY_SAMPLE_RATE, 1, 60, 0, 255);
    assert(data);
    for (int i = 0; i < 256; i++) data[i] = i < 128 ? -12000 : 12000;
    amy_event e = amy_default_event();
    e.synth = 1;
    e.num_voices = 1;
    e.oscs_per_voice = 1;
    amy_add_event(&e);
    e = amy_default_event();
    e.synth = 1;
    e.osc = 0;
    e.wave = PCM;
    e.mode = PCM_LOOP;
    e.preset = 1024;
    amy_add_event(&e);
    render(8);
    control("arm", 2, 0);
    assert(cynthia_loop_free_preset() == 1025);
    cynthia_loop_key(60, 100);
    render(47);
    assert(cynthia_loop_punch_out() && status().length == 47);
    // Replace the live sample with silence: the recorded, looped one survives.
    data = pcm_load(cynthia_loop_free_preset(), 256, AMY_SAMPLE_RATE, 1, 60, 0, 255);
    assert(data);
    memset(data, 0, 256 * sizeof(*data));
    render(10);
    assert(render(20) > 10 && peak[3] > 0);
    control("clear", 2, 0);
    assert(cynthia_loop_free_preset() == 1024);
}

int main(void) {
    amy_config_t config = amy_default_config();
    config.features.default_synths = config.features.startup_bleep = 0;
    config.max_buses = 1 + LOOP_TRACKS;
    config.amy_external_bus_postprocess_hook = tick;
    amy_start(config);
    render(4);
    assert(!cynthia_loop_control("arm", 0, 0));
    patch(0);
    live_fx(7, 0.25f);
    control("arm", 0, 0);
    render(24);
    assert(!status().playing && status().armed == 0);
    cynthia_loop_key(60, 100);
    cynthia_loop_key(64, 90);
    assert(render(30) == 0);
    cynthia_loop_key(60, 0);
    cynthia_loop_key(64, 0);
    // Longer than the old two bars, including a deliberate trailing rest.
    assert(render(731) == 0 && status().recording && !status().length);
    assert(cynthia_loop_punch_out() && !cynthia_loop_punch_out());
    assert(status().length == 761 && !status().position && status().counts[0] == 2);
    assert(render(20) > 10 && peak[1] > 0 && peak[0] == 0);
    assert(status().position == 19);
    assert(instrument_get_bus(20) == 1);
    const bus_state_t *juno = amy_global.bus[1];
    assert(juno->eq.eq[0] == amy_global.bus[0]->eq.eq[0]);
    assert(juno->chorus.level && juno->echo.level && juno->reverb.level);
    assert(juno->echo.echo_delay_lines[0] != amy_global.bus[0]->echo.echo_delay_lines[0]);
    assert(juno->chorus.chorus_delay_lines[0] != amy_global.bus[0]->chorus.chorus_delay_lines[0]);
    assert(juno->reverb.rev != amy_global.bus[0]->reverb.rev);
    SAMPLE low = juno->eq.eq[0];
    live_fx(-12, 0);
    assert(juno->eq.eq[0] == low && low != amy_global.bus[0]->eq.eq[0]);
    assert(juno->chorus.level && juno->echo.level && juno->reverb.level);
    patch(128);
    assert(instrument_get_oscs_per_voice(20) == 6 && instrument_get_oscs_per_voice(1) == 8);
    SAMPLE eq[4] = {low};
    for (int i = 1; i < 4; i++) {
        live_fx(-3 * i, 0);
        eq[i] = amy_global.bus[0]->eq.eq[0];
        control("arm", i, 0);
        uint32_t pos = status().position;
        cynthia_loop_key(60 + i, 100);
        render(10);
        cynthia_loop_key(60 + i, 0);
        render(761 + 17);
        assert(status().recording && status().armed == i);
        control("finish", i, 0);
        assert(status().position == (pos + 27) % 761 && status().length == 761);
        assert(instrument_get_bus(20 + i) == i + 1);
    }
    live_fx(6, 0.3f);
    render(761);
    for (int i = 0; i < 4; i++) {
        assert(amy_global.bus[i+1]->eq.eq[0] == eq[i]);
        assert(peak[i+1] > 0 && peak[0] == 0);
        control("mute", i, 1);
    }
    assert(render(20) == 0);
    for (int i = 0; i < 4; i++) {
        control("mute", i, 0);
        assert(render(761) > 10 && peak[i+1] > 0);
        control("mute", i, 1);
    }
    control("arm", 1, 0);
    cynthia_loop_key(66, 100);
    uint32_t pos = status().position;
    control("speed", 1, 200);
    render(800);
    assert(status().recording && status().position == (pos + 1600) % 761);
    cynthia_loop_key(66, 0);
    cynthia_loop_key(69, 100);
    assert(cynthia_loop_punch_out() && status().counts[1] == 3);
    control("undo", 1, 0);
    assert(status().counts[1] == 1 && !cynthia_loop_control("undo", 1, 0));
    control("level", 1, 30);
    render(2);
    assert(fabsf(amy_global.volume[2] - 0.3f) < 0.001f && amy_global.volume[1] == 1);
    control("stop", 1, 0);
    assert(!status().playing && status().position == 0 && !render(10));
    control("transpose", 1, -12);
    control("speed", 1, 100);
    control("play", 1, 0);
    render(200);
    control("clear", 0, 0);
    assert(status().position == 199 && status().length == 761);
    assert(render(761) > 10 && status().position == 199);
    assert(!juno->echo.echo_delay_lines[0] && !juno->reverb.rev);
    for (int i = 1; i < 4; i++) {
        control("clear", i, 0);
        assert(!instrument_number_exists(20 + i, NULL));
    }
    assert(!status().playing && !status().length && instrument_number_exists(1, NULL));
    live_fx(0, 0);
    control("arm", 0, 0);
    assert(cynthia_loop_punch_out() && !status().length);
    assert(!instrument_number_exists(20, NULL));
    control("arm", 0, 0);
    cynthia_loop_key(50, 100);
    control("finish", 0, 0);
    assert(status().length == 1);
    control("undo", 0, 0);
    control("arm", 0, 0);
    for (int i = 0; i < LOOP_NOTES + 1; i++) {
        cynthia_loop_key(50, 100);
        render(2);
        cynthia_loop_key(50, 0);
    }
    assert(status().recording && !status().length);
    control("finish", 0, 0);
    assert(status().counts[0] == LOOP_NOTES && !cynthia_loop_control("arm", 0, 0));
    control("clear", 0, 0);
    check_sampler();
    puts("PASS: four live buses, HPF/FX isolation, manual global length, multi-pass overdub, mixer, undo, capacity, sampler");
    return 0;
}
