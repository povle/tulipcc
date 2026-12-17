#include "cynthia_usb_stream.h"
#include "amy.h"
#include <stdatomic.h>
#include <string.h>

_Static_assert(AMY_NCHANS == 2 && AMY_SAMPLE_RATE == USB_MIX_RATE && AMY_BLOCK_SIZE == 256,
    "USB format and buffering must match the DAC");

// Single producer and consumer. Monotonic unsigned frame indices wrap naturally;
// the producer always writes one aligned 256-frame block, never waits for USB.
enum { CAPACITY = 2048, MASK = CAPACITY - 1, PRE_ROLL = 3 * AMY_BLOCK_SIZE };
static int16_t samples[CAPACITY][2];
static _Atomic unsigned head, tail, active;
static unsigned phase, fill_sum, window;
static int correction;
static bool primed;

// Called instead of amy_fill_buffer only from the ESP I2S backend. The returned
// pointer is still the DAC's; copy before AMY reuses its double buffer.
int16_t *cynthia_usb_mix(void) {
    int16_t *block = amy_fill_buffer();
    if (atomic_load_explicit(&active, memory_order_relaxed)) {
        unsigned w = atomic_load_explicit(&head, memory_order_relaxed);
        unsigned r = atomic_load_explicit(&tail, memory_order_acquire);
        if (w - r <= CAPACITY - AMY_BLOCK_SIZE) {
            memcpy(samples[w & MASK], block, AMY_BLOCK_SIZE * sizeof(samples[0]));
            atomic_store_explicit(&head, w + AMY_BLOCK_SIZE, memory_order_release);
        }
    }
    return block;
}

void cynthia_usb_stop(void) {
    atomic_store(&active, 0);
    primed = false;
    phase = fill_sum = window = 0;
    correction = 0;
}

unsigned cynthia_usb_packet(int16_t *stereo) {
    if (!atomic_load_explicit(&active, memory_order_relaxed)) {
        atomic_store(&tail, atomic_load(&head));
        atomic_store(&active, 1);
    }
    unsigned r = atomic_load_explicit(&tail, memory_order_relaxed);
    unsigned available = atomic_load_explicit(&head, memory_order_acquire) - r;
    // I2S DMA completion and 256-frame render blocks don't line up. Never
    // chase the instantaneous fill: bursts of 45-frame packets disturb the
    // host's asynchronous clock estimate. Average across many DMA cycles,
    // then steer by at most one frame per 20 ms (about 1134 ppm).
    if (available >= PRE_ROLL) primed = true;
    if (primed) {
        fill_sum += available;
        if (++window == 100) {
            unsigned mean = fill_sum / window;
            correction = mean > 704 ? 1 : mean < 576 ? -1 : 0;
            fill_sum = window = 0;
        }
    }
    phase += 2 + correction;
    unsigned frames = 44;
    if (phase >= 20) {
        phase -= 20;
        frames++;
    }
    if (!primed || available < frames) {
        primed = false;
        memset(stereo, 0, frames * sizeof(samples[0]));
    } else {
        unsigned offset = r & MASK;
        unsigned first = CAPACITY - offset;
        if (first > frames) first = frames;
        memcpy(stereo, samples[offset], first * sizeof(samples[0]));
        if (first < frames) memcpy(stereo + 2 * first, samples, (frames - first) * sizeof(samples[0]));
        atomic_store_explicit(&tail, r + frames, memory_order_release);
    }
    return frames;
}
