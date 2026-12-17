// Host integration: link the AMY renderer, cynthia_loop.c and cynthia_usb_stream.c.
#include "amy.h"
#include "../cynthia_usb_stream.h"
#include "../cynthia_loop.h"
#include <assert.h>
#include <string.h>

void delay_ms(uint32_t ms) { (void)ms; }
static unsigned active_buses;
static void bus_cb(uint16_t bus, SAMPLE *buf, uint16_t len) {
    if (!bus) cynthia_loop_tick();
    else if (!cynthia_loop_bus_audible(bus)) memset(buf, 0, len * 2 * sizeof(*buf));
    for (unsigned i = 0; i < len * 2; i++) {
        if (buf[i]) { active_buses |= 1u << bus; break; }
    }
}

static void key(int note, float velocity) {
    amy_event e = amy_default_event();
    e.synth = 1;
    e.midi_note = note;
    e.velocity = velocity;
    amy_add_event(&e);
}

static int16_t *render(void) {
    amy_execute_deltas();
    amy_render(0, AMY_OSCS, 0);
    return cynthia_usb_mix();
}

// Model a host polling every ms with a slightly faster or slower I2S clock.
// Compare every sample in order, not just output peaks or average throughput.
static void capture(int hz, unsigned buses) {
    int16_t packet[2 * USB_MIX_MAX_FRAMES], expected[2048][2];
    unsigned produced = 0, consumed = 0, clock = 0;
    active_buses = 0;
    cynthia_usb_stop();
    for (int ms = 0; ms < 4000; ms++) {
        unsigned n = cynthia_usb_packet(packet);
        assert(n == 44 || n == 45);
        if (produced < 768) {
            for (unsigned j = 0; j < 2 * n; j++) assert(packet[j] == 0);
        } else {
            assert(consumed + n <= produced);
            for (unsigned j = 0; j < n; j++) {
                assert(!memcmp(packet + j * 2, expected[consumed++ % 2048], 4));
            }
        }
        clock += hz;
        if (clock >= AMY_BLOCK_SIZE * 1000) {
            clock -= AMY_BLOCK_SIZE * 1000;
            assert(produced - consumed <= 2048 - AMY_BLOCK_SIZE);
            memcpy(expected[produced % 2048], render(), AMY_BLOCK_SIZE * 4);
            produced += AMY_BLOCK_SIZE;
        }
    }
    assert((active_buses & buses) == buses);
    assert(produced - consumed < 1024);
}

int main(void) {
    amy_config_t config = amy_default_config();
    config.features.default_synths = config.features.startup_bleep = 0;
    config.max_buses = LOOP_TRACKS + 1;
    config.amy_external_bus_postprocess_hook = bus_cb;
    amy_start(config);
    amy_event e = amy_default_event();
    e.synth = 1;
    e.num_voices = 8;
    e.patch_number = 0;
    amy_add_event(&e);
    render();
    key(60, 0.8f);
    capture(44100, 1); // live keyboard, empty looper
    key(60, 0);
    assert(cynthia_loop_control("arm", 0, 0));
    cynthia_loop_key(48, 110);
    for (int i = 0; i < 50; i++) render(); // no host polling; DAC must keep advancing
    assert(cynthia_loop_punch_out());
    key(67, 1);
    capture(44150, 3); // live + loop
    key(67, 0);
    capture(44050, 2);
    assert(cynthia_loop_control("stop", 0, 0));
    key(64, 1);
    capture(44100, 1); // live keyboard, transport stopped
    puts("PASS: live, live + loop, loop, stopped, stream restart, +/-50 Hz drift, exact stereo DAC samples");
}
