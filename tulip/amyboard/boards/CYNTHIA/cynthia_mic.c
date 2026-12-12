// cynthia_mic.c
// Async + sync I2S capture from the ICS-43434 microphone, live waveform peak
// extractor, and direct zero-copy PCM loading into AMY's memory-PCM pool.
//
// This exists because AMY's built-in audio-input path cannot drive this board's
// mic: AMY's config carries ONE set of I2S pins (i2s_bclk/i2s_lrc/i2s_din) and
// wires the receiver onto the same peripheral as the DAC, whereas CYNTHIA's mic
// is on its own bus (WS 41 / SCK 42 / SD 44, from pins.h) with the DAC at
// 38/40/39.
//
// Recording runs in a dedicated Core-0 FreeRTOS task so Core 1 (MicroPython UI,
// OLED flush, knobs, buttons) NEVER freezes while recording. Live waveform
// peaks are computed directly from the PSRAM capture buffer in C (~50 us), and
// loading a trimmed region into AMY uses pcm_load() + memcpy (~1 ms instead of
// ~800 ms of Python base64 wire chunks).

#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"
#include "esp_task.h"
#include "driver/i2s_std.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "pins.h"
#include "amy.h"
#endif

#define MIC_RATE 44100                 // matches AMY_SAMPLE_RATE
#define MIC_MAX_SECONDS 5
#define MIC_MAX_SAMPLES (MIC_RATE * MIC_MAX_SECONDS)

// Pure-C waveform peak helper (host-testable + used on ESP32-S3).
// Computes `cols` unsigned peak values in 0..255 for samples[start..end),
// normalized either to full int16 scale or to the buffer peak (if auto_norm).
uint32_t cynthia_mic_peaks_from_buf(const int16_t *samples, uint32_t total_len,
                                    uint32_t start, uint32_t end,
                                    uint8_t *out, uint32_t cols,
                                    bool auto_norm) {
    if (!out || cols == 0) return 0;
    memset(out, 0, cols);
    if (!samples || total_len == 0) return 0;
    if (start >= total_len) return 0;
    if (end == 0 || end > total_len) end = total_len;
    if (end <= start) return 0;

    uint32_t span = end - start;
    uint32_t step = span / cols;
    if (step == 0) step = 1;
    uint32_t sub = step / 16;
    if (sub == 0) sub = 1;

    uint32_t raw_pk[128];
    uint32_t n_cols = (cols > 128) ? 128 : cols;
    uint32_t max_pk = 1;

    for (uint32_t c = 0; c < n_cols; c++) {
        uint32_t s0 = start + (uint32_t)(((uint64_t)c * span) / n_cols);
        uint32_t s1 = start + (uint32_t)(((uint64_t)(c + 1) * span) / n_cols);
        if (s1 > end) s1 = end;
        if (s1 <= s0) s1 = s0 + 1;
        if (s0 >= end) break;
        uint32_t pk = 0;
        for (uint32_t idx = s0; idx < s1; idx += sub) {
            int32_t v = samples[idx];
            if (v < 0) v = -v;
            if ((uint32_t)v > pk) pk = (uint32_t)v;
        }
        raw_pk[c] = pk;
        if (pk > max_pk) max_pk = pk;
    }

    // Noise-floor ceiling so quiet room noise doesn't blow up to full-height
    uint32_t denom = auto_norm ? ((max_pk < 1024) ? 1024 : max_pk) : 32768;
    for (uint32_t c = 0; c < n_cols; c++) {
        uint32_t v = (raw_pk[c] * 255U) / denom;
        if (v > 255U) v = 255U;
        out[c] = (uint8_t)v;
    }
    return n_cols;
}

#ifdef ESP_PLATFORM

static i2s_chan_handle_t s_rx = NULL;
static int16_t *s_buf = NULL;              // PSRAM capture buffer
static uint32_t s_cap_samples = 0;         // allocated capacity in samples
static volatile uint32_t s_len = 0;        // samples captured so far
static volatile uint32_t s_target = 0;     // max samples for current capture
static volatile bool s_recording = false;
static volatile bool s_stop_req = false;
static TaskHandle_t s_rec_task = NULL;

bool cynthia_mic_init(void) {
    if (s_rx != NULL) return true;
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
    esp_err_t err = i2s_new_channel(&chan_cfg, NULL, &s_rx);   // RX only
    if (err != ESP_OK) {
        fprintf(stderr, "cynthia_mic: i2s_new_channel failed (%d)\n", err);
        s_rx = NULL;
        return false;
    }
    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(MIC_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT,
                                                       I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = (gpio_num_t)CONFIG_MIC_SCK,
            .ws = (gpio_num_t)CONFIG_MIC_WS,
            .dout = I2S_GPIO_UNUSED,
            .din = (gpio_num_t)CONFIG_MIC_SD,
            .invert_flags = { false, false, false },
        },
    };
    std_cfg.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;   // ICS-43434 drives the left slot
    err = i2s_channel_init_std_mode(s_rx, &std_cfg);
    if (err != ESP_OK) {
        fprintf(stderr, "cynthia_mic: init_std_mode failed (%d)\n", err);
        i2s_del_channel(s_rx);
        s_rx = NULL;
        return false;
    }
    err = i2s_channel_enable(s_rx);
    if (err != ESP_OK) {
        fprintf(stderr, "cynthia_mic: enable failed (%d)\n", err);
        i2s_del_channel(s_rx);
        s_rx = NULL;
        return false;
    }
    fprintf(stderr, "cynthia_mic: I2S RX %d Hz, WS=%d SCK=%d SD=%d\n",
            MIC_RATE, CONFIG_MIC_WS, CONFIG_MIC_SCK, CONFIG_MIC_SD);
    return true;
}

static bool mic_ensure_buf(void) {
    if (s_buf != NULL) return true;
    s_buf = (int16_t *)heap_caps_malloc(MIC_MAX_SAMPLES * sizeof(int16_t),
                                        MALLOC_CAP_SPIRAM);
    if (s_buf != NULL) {
        s_cap_samples = MIC_MAX_SAMPLES;
        return true;
    }
    s_buf = (int16_t *)heap_caps_malloc(MIC_RATE * sizeof(int16_t),
                                        MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    if (s_buf != NULL) {
        s_cap_samples = MIC_RATE;
        return true;
    }
    fprintf(stderr, "cynthia_mic: no buffer\n");
    return false;
}

static void mic_rec_task_fn(void *arg) {
    (void)arg;
    static int32_t block[256];
    size_t got = 0;
    uint32_t want = s_target;

    // Discard one short DMA block (~5.8ms) to flush stale I2S FIFO samples
    (void)i2s_channel_read(s_rx, block, sizeof(block), &got, pdMS_TO_TICKS(50));

    while (!s_stop_req && s_len < want) {
        if (i2s_channel_read(s_rx, block, sizeof(block), &got,
                             pdMS_TO_TICKS(100)) != ESP_OK || got == 0) {
            continue;
        }
        int n = (int)(got / sizeof(int32_t));
        uint32_t cur = s_len;
        uint32_t room = (want > cur) ? (want - cur) : 0;
        if ((uint32_t)n > room) n = (int)room;
        for (int i = 0; i < n; i++) {
            s_buf[cur + (uint32_t)i] = (int16_t)(block[i] >> 16);
        }
        __sync_synchronize();
        s_len = cur + (uint32_t)n;
    }
    s_recording = false;
    s_rec_task = NULL;
    vTaskDelete(NULL);
}

// Non-blocking start: launches a Core-0 capture task up to `max_seconds`.
// Returns true if recording started.
bool cynthia_mic_start(uint32_t max_seconds) {
    if (s_recording || s_rec_task != NULL) return true;
    if (max_seconds == 0) max_seconds = MIC_MAX_SECONDS;
    if (max_seconds > MIC_MAX_SECONDS) max_seconds = MIC_MAX_SECONDS;
    if (!cynthia_mic_init()) return false;
    if (!mic_ensure_buf()) return false;

    uint32_t want = max_seconds * MIC_RATE;
    if (want > s_cap_samples) want = s_cap_samples;
    s_len = 0;
    s_target = want;
    s_stop_req = false;
    s_recording = true;
    __sync_synchronize();

    // Core 0 at low priority (ESP_TASK_PRIO_MIN + 2): below AMY audio render,
    // completely off Core 1 so MicroPython UI/knobs/OLED stay smooth.
    BaseType_t ok = xTaskCreatePinnedToCore(
        mic_rec_task_fn, "cynthia_mic", 4096, NULL,
        ESP_TASK_PRIO_MIN + 2, &s_rec_task, 0);
    if (ok != pdPASS) {
        s_recording = false;
        s_rec_task = NULL;
        return false;
    }
    return true;
}

// Signal async capture task to stop and wait briefly for it to settle.
uint32_t cynthia_mic_stop(void) {
    s_stop_req = true;
    for (int w = 0; w < 60 && s_rec_task != NULL; w++) {
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    s_recording = false;
    return s_len;
}

bool cynthia_mic_is_recording(void) {
    return s_recording || (s_rec_task != NULL);
}

// Legacy synchronous helper (kept for REPL compatibility).
uint32_t cynthia_mic_record(uint32_t seconds) {
    if (!cynthia_mic_start(seconds)) return 0;
    while (cynthia_mic_is_recording()) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    return s_len;
}

// Compute `cols` live waveform peaks (0..255) into `out` for samples[start..end).
// While recording, `end == 0` uses s_target so the waveform grows left-to-right
// across the full recording bar in real time!
uint32_t cynthia_mic_peaks(uint32_t start, uint32_t end, uint8_t *out, uint32_t cols, bool live_scale) {
    uint32_t cur_len = s_len;
    if (!out || cols == 0) return 0;
    memset(out, 0, cols);
    if (!s_buf || cur_len == 0) return 0;

    if (live_scale) {
        // Growing real-time mode: map [0..s_target) onto [0..cols), fill up to cur_len
        uint32_t total = (s_target > cur_len) ? s_target : cur_len;
        if (total == 0) return 0;
        uint32_t filled_cols = (uint32_t)(((uint64_t)cur_len * cols) / total);
        if (filled_cols == 0 && cur_len > 0) filled_cols = 1;
        if (filled_cols > cols) filled_cols = cols;
        cynthia_mic_peaks_from_buf(s_buf, cur_len, 0, cur_len, out, filled_cols, true);
        return filled_cols;
    }
    return cynthia_mic_peaks_from_buf(s_buf, cur_len, start, end, out, cols, true);
}

// Direct zero-copy load of samples[start..end) into AMY's memory-PCM preset.
// Avoids Python bytes copy + base64 encoding (~1ms vs ~800ms).
// Returns number of frames loaded, or 0 on failure.
uint32_t cynthia_mic_load_amy(uint16_t preset, uint32_t start, uint32_t end,
                              float midinote, bool loop) {
    uint32_t cur_len = s_len;
    if (!s_buf || cur_len == 0) return 0;
    if (start >= cur_len) return 0;
    if (end == 0 || end > cur_len) end = cur_len;
    if (end <= start) return 0;
    uint32_t n = end - start;
    uint32_t loopend = loop ? (n > 1 ? n - 1 : 0) : 0;
    int16_t *dst = pcm_load(preset, n, MIC_RATE, 1, midinote, 0, loopend);
    if (dst == NULL) {
        fprintf(stderr, "cynthia_mic: pcm_load(%u, %lu) failed\n", preset, (unsigned long)n);
        return 0;
    }
    memcpy(dst, s_buf + start, (size_t)n * sizeof(int16_t));
    return n;
}

uint32_t cynthia_mic_len(void) { return s_len; }

const int16_t *cynthia_mic_ptr(void) { return s_buf; }

uint32_t cynthia_mic_max_samples(void) { return s_cap_samples ? s_cap_samples : MIC_MAX_SAMPLES; }

uint32_t cynthia_mic_rate(void) { return MIC_RATE; }

void cynthia_mic_release(void) {
    cynthia_mic_stop();
    if (s_buf != NULL) {
        heap_caps_free(s_buf);
        s_buf = NULL;
    }
    s_cap_samples = 0;
    s_len = 0;
}

#endif // ESP_PLATFORM
