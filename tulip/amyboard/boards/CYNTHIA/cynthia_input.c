#ifdef ESP_PLATFORM
#include "cynthia_input.h"
#include "cynthia_loop.h"
#include "cynthia_wdt.h"
#include "pins.h"

#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_task.h"
#include "driver/gpio.h"
#include "driver/i2c.h"
#include "esp_log.h"
#include "esp_timer.h"

#include "amy.h"
#include "amy_midi.h"

#define TAG "cynthia_input"

#define MCP_ADDR_0 0x20
#define MCP_ADDR_1 0x21
#define ADS_ADDR   0x48

// MCP23017 registers
#define MCP_IODIRA   0x00
#define MCP_IODIRB   0x01
#define MCP_IPOLA    0x02
#define MCP_GPINTENA 0x04
#define MCP_DEFVALA  0x06
#define MCP_INTCONA  0x08
#define MCP_IOCON    0x0A
#define MCP_GPPUA    0x0C
#define MCP_GPPUB    0x0D
#define MCP_INTFA    0x0E
#define MCP_INTCAPA  0x10
#define MCP_GPIOA    0x12
#define MCP_GPIOB    0x13

// ADS1115 registers & masks
#define ADS_REG_CONVERT 0x00
#define ADS_REG_CONFIG  0x01
#define ADS_OS_SINGLE   0x8000
// ADS1115 Single-ended MUX configurations (against GND)
// Hardware.h mapping:
// ADS1115_JOY_Y_CHANNEL   ADC_A_1 = AIN0 -> 0x4000
// ADS1115_MUX_SIG_CHANNEL ADC_A_2 = AIN2 -> 0x6000
// ADS1115_JOY_X_CHANNEL   ADC_B_1 = AIN1 -> 0x5000
#define ADS_MUX_AIN0    0x4000 // Joystick Y (ADC_A_1 / AIN0)
#define ADS_MUX_AIN1    0x5000 // Joystick X (ADC_B_1 / AIN1)
#define ADS_MUX_AIN2    0x6000 // Pot MUX signal (ADC_A_2 / AIN2)
#define ADS_MUX_AIN3    0x7000
#define ADS_PGA_4_096V  0x0200
#define ADS_MODE_SINGLE 0x0100
#define ADS_DR_860SPS   0x00E0
#define ADS_CQUE_NONE   0x0003

// 28 chromatic keys: notes 45..72 (A2..C5)
typedef struct {
    uint8_t mcp;
    uint8_t pin;
} key_pin_t;

static const key_pin_t key_pins[CYNTHIA_NUM_KEYS] = {
    {MCP_ADDR_0, 8},  {MCP_ADDR_0, 9},  {MCP_ADDR_0, 10}, {MCP_ADDR_0, 12}, {MCP_ADDR_0, 11}, // 45..49: A2..C#3
    {MCP_ADDR_0, 14}, {MCP_ADDR_0, 13}, {MCP_ADDR_0, 0},  {MCP_ADDR_0, 2},  {MCP_ADDR_0, 15}, // 50..54: D3..F#3
    {MCP_ADDR_1, 8},  {MCP_ADDR_0, 1},  {MCP_ADDR_1, 10}, {MCP_ADDR_0, 3},  {MCP_ADDR_1, 12}, // 55..59: G3..B3
    {MCP_ADDR_1, 14}, {MCP_ADDR_1, 9},  {MCP_ADDR_1, 0},  {MCP_ADDR_1, 11}, {MCP_ADDR_1, 2},  // 60..64: C4..E4
    {MCP_ADDR_1, 4},  {MCP_ADDR_1, 13}, {MCP_ADDR_1, 6},  {MCP_ADDR_1, 15}, {MCP_ADDR_1, 3},  // 65..69: F4..A4
    {MCP_ADDR_1, 1},  {MCP_ADDR_1, 5},  {MCP_ADDR_1, 7}                                       // 70..72: A#4..C5
};

#define BASE_NOTE 45

// 4 MCP buttons on 0x20 (PA4..PA7)
// 0: Octave Down (PA5), 1: Octave Up (PA4), 2: Patch Prev (PA7), 3: Patch Next (PA6)
static const key_pin_t btn_pins[4] = {
    {MCP_ADDR_0, 5}, // Octave Down (PA5)
    {MCP_ADDR_0, 4}, // Octave Up (PA4)
    {MCP_ADDR_0, 7}, // Patch Prev (PA7, BTN2)
    {MCP_ADDR_0, 6}  // Patch Next (PA6, BTN3)
};

// Per-sample EMA weight. At ~20Hz per pot a 0.3 weight settles in ~3 samples
// (~150ms), which still feels connected; it was tuned against the old ~9Hz
// sweep where the same weight meant ~330ms.
#define POT_EMA_ALPHA 0.35f
// Pots scanned per input-task iteration. One per iteration meant 16 pots x
// (2ms ADS conversion + 5ms loop delay) = a 112ms sweep, i.e. **9Hz per pot** —
// the "knobs are sluggish" complaint. Two per iteration with a 1ms delay gives
// a ~46ms sweep (~21Hz per pot) while still servicing the key scan every ~6ms,
// so button latency does not regress.
#define POTS_PER_ITER 2
#define JOY_EMA_ALPHA 0.8f
#define DEBOUNCE_MS 20
#define LONG_PRESS_MS 800

// volatile: written here (core 0), read by the UI poll (core 1). Aligned
// 32-bit float stores are atomic on ESP32, so no lock is needed — only the
// compiler must not hoist the read.
static volatile float s_knob_values[CYNTHIA_NUM_POTS] = {0.5f};
// Legacy direct-address pot scan (4 GPIOs bit-banging a mux address + ADS1115).
//
// OFF by default, and it must stay off whenever a Python pot driver is loaded.
// On the current pot board those SAME four pins are not address lines at all:
// DB2_A is the 74HC393 counter CLOCK and DB2_B/C/D are the MCP3002's
// MOSI/MISO/SCK. Leaving this running meant two scanners fighting over one
// bus: every address change here is a spurious ADDR_CLK edge (the counter gains
// steps, so pot values slide onto a neighbour), it drives MISO as an output
// mid-transfer, and it costs an ADS conversion + 2ms per pot on I2C.
// `tulip.cynthia_pot_scan(bool)` toggles it at runtime.
static volatile bool s_pot_scan_enabled = false;
static bool s_first_pot_read[CYNTHIA_NUM_POTS] = {false};
static volatile float s_joy_x = 0.5f;   // cross-core (see s_knob_values)
static volatile float s_joy_y = 0.5f;
static bool s_first_joy_x_read = false;
static bool s_first_joy_y_read = false;
static volatile bool s_joy_btn = false;
static bool s_joy_btn_last = false;
static uint32_t s_joy_debounce_time = 0;
static volatile uint8_t s_btn_state = 0; // bitmask; cross-core
static volatile int8_t s_octave_shift = 0;
static volatile uint32_t s_task_loop_count = 0;
static volatile uint32_t s_ads_read_count = 0;

static bool s_key_state[CYNTHIA_NUM_KEYS] = {false};
// Latched MIDI note sent on Note-On for each held key (0xFF = not held).
// Used on Note-Off so octave shifts while a key is held still release the
// exact note that was triggered instead of stranding it.
static uint8_t s_key_active_note[CYNTHIA_NUM_KEYS];
static uint32_t s_key_last_change[CYNTHIA_NUM_KEYS] = {0};
static bool s_mcp_btn_state[4] = {false};
static uint32_t s_mcp_btn_debounce[4] = {0};
static uint32_t s_btn_press_time[5] = {0};
static bool s_btn_long_fired[5] = {false};

// Button event ring buffer
// 32 deep: a burst of presses (or a slow VM poll) must not silently drop
// events, which is indistinguishable from a dead button.
#define BTN_EVT_QUEUE_SIZE 32
typedef struct {
    uint8_t btn;
    uint8_t kind; // 0 = short, 1 = long
} btn_event_t;

static btn_event_t s_evt_queue[BTN_EVT_QUEUE_SIZE];
// volatile: written by this task (core 0), read by MicroPython (core 1).
// Without volatile the compiler may cache them in a register across the
// cross-core access, so a consumer could spin on a stale value.
static volatile uint8_t s_evt_head = 0;
static volatile uint8_t s_evt_tail = 0;

// MIDI tap ring, drained by the Python UI poll and forwarded to BLE-MIDI.
//
// The 28 keys are scanned and injected HERE, in C, so Python's
// cynthia.midi.inject() never sees a note-on: BLE-MIDI transmitted joystick
// and pot traffic but never a single note. This buffer is the bridge. It is a
// ring rather than a callback because the scan runs on the input task (core 0)
// while the consumer is the MicroPython VM (core 1); pushing 3 bytes is safe
// cross-core, calling into Python from here is not.
//
// Depth 64 is well over what a 30Hz consumer needs to absorb a burst of
// chords; if it ever fills, the oldest events are simply dropped (a stuck
// pointer would be far worse).
#define MIDI_TAP_SIZE 64
static uint8_t s_midi_tap[MIDI_TAP_SIZE][3];
static uint8_t s_midi_tap_len[MIDI_TAP_SIZE];
static volatile uint8_t s_midi_tap_head = 0;
static volatile uint8_t s_midi_tap_tail = 0;
static volatile uint32_t s_midi_tap_dropped = 0;

static void midi_tap_push(const uint8_t *msg, uint8_t len) {
    if (len == 0 || len > 3) return;
    // Time-stamp directly against the audio clock, before the lossy UI ring.
    if (len == 3 && (msg[0] == 0x90 || msg[0] == 0x80))
        cynthia_loop_key(msg[1], msg[0] == 0x90 ? msg[2] : 0);
    uint8_t head = s_midi_tap_head;
    uint8_t next = (uint8_t)((head + 1) % MIDI_TAP_SIZE);
    if (next == s_midi_tap_tail) {
        s_midi_tap_dropped++;
        return;
    }
    s_midi_tap[head][0] = msg[0];
    s_midi_tap[head][1] = (len > 1) ? msg[1] : 0;
    s_midi_tap[head][2] = (len > 2) ? msg[2] : 0;
    s_midi_tap_len[head] = len;
    __sync_synchronize();
    s_midi_tap_head = next;
}

// Pop one tap event into `out`; returns its length or 0 when empty.
uint8_t cynthia_midi_tap_pop(uint8_t *out) {
    uint8_t tail = s_midi_tap_tail;
    if (out == 0 || tail == s_midi_tap_head) return 0;
    __sync_synchronize();
    uint8_t len = s_midi_tap_len[tail];
    out[0] = s_midi_tap[tail][0];
    out[1] = s_midi_tap[tail][1];
    out[2] = s_midi_tap[tail][2];
    __sync_synchronize();
    s_midi_tap_tail = (uint8_t)((tail + 1) % MIDI_TAP_SIZE);
    return len;
}

uint32_t cynthia_midi_tap_dropped(void) {
    return s_midi_tap_dropped;
}

static bool s_mcp0_present = false;
static bool s_mcp1_present = false;
static bool s_ads_present = false;
static i2c_port_t s_ads_port = I2C_NUM_1;

static void queue_btn_event(uint8_t btn, uint8_t kind) {
    uint8_t head = s_evt_head;
    uint8_t next = (uint8_t)((head + 1) % BTN_EVT_QUEUE_SIZE);
    if (next != s_evt_tail) {
        s_evt_queue[head].btn = btn;
        s_evt_queue[head].kind = kind;
        __sync_synchronize();
        s_evt_head = next;
    }
}

static esp_err_t i2c_write_reg16(i2c_port_t port, uint8_t addr, uint8_t reg, uint16_t val) {
    uint8_t data[3] = { reg, (uint8_t)(val & 0xFF), (uint8_t)(val >> 8) };
    return i2c_master_write_to_device(port, addr, data, 3, pdMS_TO_TICKS(10));
}

static esp_err_t i2c_read_reg16(i2c_port_t port, uint8_t addr, uint8_t reg, uint16_t *val) {
    uint8_t data[2] = {0, 0};
    esp_err_t ret = i2c_master_write_read_device(port, addr, &reg, 1, data, 2, pdMS_TO_TICKS(10));
    if (ret == ESP_OK) {
        *val = data[0] | ((uint16_t)data[1] << 8);
    }
    return ret;
}

static esp_err_t ads_write_config_port(i2c_port_t port, uint16_t config) {
    uint8_t data[3] = { ADS_REG_CONFIG, (uint8_t)(config >> 8), (uint8_t)(config & 0xFF) };
    return i2c_master_write_to_device(port, ADS_ADDR, data, 3, pdMS_TO_TICKS(25));
}

static esp_err_t ads_read_reg16_be(i2c_port_t port, uint8_t reg, uint16_t *val) {
    uint8_t data[2] = {0, 0};
    esp_err_t ret = i2c_master_write_read_device(port, ADS_ADDR, &reg, 1, data, 2, pdMS_TO_TICKS(25));
    if (ret == ESP_OK) {
        *val = ((uint16_t)data[0] << 8) | data[1];
    }
    return ret;
}

static esp_err_t ads_read_conversion_port(i2c_port_t port, int16_t *val) {
    uint16_t u = 0;
    esp_err_t ret = ads_read_reg16_be(port, ADS_REG_CONVERT, &u);
    if (ret == ESP_OK) {
        *val = (int16_t)u;
    }
    return ret;
}

// Start a single-shot ADS1115 conversion on `mux`, wait for the OS ready bit
// (bit 15 == 1 in config reg) so we NEVER read stale data from the previously
// sampled channel (e.g. X=0.50 leaking into Y when I2C1 is shared with OLED
// or when a 2-tick FreeRTOS delay wakes after 1.01ms < 1.28ms conversion).
static bool ads_read_channel_checked(i2c_port_t port, uint16_t mux, int16_t *out_raw) {
    uint16_t cfg = ADS_OS_SINGLE | mux | ADS_PGA_4_096V | ADS_MODE_SINGLE | ADS_DR_860SPS | ADS_CQUE_NONE;
    if (ads_write_config_port(port, cfg) != ESP_OK) {
        return false;
    }
    vTaskDelay(pdMS_TO_TICKS(3)); // guarantees >= 2.0ms (> 1.3ms max at 860 SPS)
    for (int tries = 0; tries < 5; tries++) {
        uint16_t st = 0;
        if (ads_read_reg16_be(port, ADS_REG_CONFIG, &st) != ESP_OK) {
            return false;
        }
        if (st & ADS_OS_SINGLE) {
            return ads_read_conversion_port(port, out_raw) == ESP_OK;
        }
        vTaskDelay(pdMS_TO_TICKS(1));
    }
    return false;
}

static void mcp_init(i2c_port_t port, uint8_t addr) {
    // All 16 pins inputs (0xFFFF)
    i2c_write_reg16(port, addr, MCP_IODIRA, 0xFFFF);
    // Enable 100k pull-ups on all pins
    i2c_write_reg16(port, addr, MCP_GPPUA, 0xFFFF);
    // Set open-drain mirror interrupt (IOCON)
    uint8_t iocon_data[3] = { MCP_IOCON, 0x40, 0x40 };
    i2c_master_write_to_device(port, addr, iocon_data, 3, pdMS_TO_TICKS(10));
    // Clear initial interrupt
    uint16_t dummy;
    i2c_read_reg16(port, addr, MCP_INTCAPA, &dummy);
}

// Forward declarations for init prescan
static void read_pot_mux(uint8_t pot_idx);
static void read_joystick_axes(void);

void cynthia_input_init(void) {
    memset(s_key_active_note, 0xFF, sizeof(s_key_active_note));
    fprintf(stderr, "cynthia_input_init: configuring I2C buses...\n"); fflush(stderr);

    // 0a. Configure I2C Master on Bus 0 (pins 17 SDA, 16 SCL)
    i2c_config_t i2c0_conf = {
        .mode = I2C_MODE_MASTER,
        .sda_io_num = (gpio_num_t)I2C_MASTER_SDA,
        .sda_pullup_en = GPIO_PULLUP_ENABLE,
        .scl_io_num = (gpio_num_t)I2C_MASTER_SCL,
        .scl_pullup_en = GPIO_PULLUP_ENABLE,
        .master.clk_speed = 400000,
    };
    i2c_param_config(I2C_NUM_0, &i2c0_conf);
    i2c_driver_install(I2C_NUM_0, I2C_MODE_MASTER, 0, 0, 0);

    // 0b. Configure I2C Master on Bus 1 (pins 5 SDA, 4 SCL)
    i2c_config_t i2c1_conf = {
        .mode = I2C_MODE_MASTER,
        .sda_io_num = (gpio_num_t)I2C_DISPLAY_SDA,
        .sda_pullup_en = GPIO_PULLUP_ENABLE,
        .scl_io_num = (gpio_num_t)I2C_DISPLAY_SCL,
        .scl_pullup_en = GPIO_PULLUP_ENABLE,
        .master.clk_speed = 400000,
    };
    i2c_param_config(I2C_NUM_1, &i2c1_conf);
    i2c_driver_install(I2C_NUM_1, I2C_MODE_MASTER, 0, 0, 0);

    // 1. Configure MUX GPIOs - only if the legacy scan is wanted. Configuring
    //    them also sets DB2_B/C/D (the MCP3002's SPI pins) as plain OUTPUTs,
    //    which breaks the Python driver's bus on its own.
    if (s_pot_scan_enabled) {
    gpio_config_t mux_conf = {
        .pin_bit_mask = (1ULL << DB2_A) | (1ULL << DB2_B) | (1ULL << DB2_C) | (1ULL << DB2_D),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&mux_conf);
    }

    // 2. Configure Joystick Button GPIO (IO_G_1 = DB1_G = GPIO 10)
    // C++ Hardware.cpp: pinMode(BTN_JOYSTICK, INPUT_PULLDOWN), HIGH = pressed
    gpio_config_t joy_btn_conf = {
        .pin_bit_mask = (1ULL << DB1_G),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&joy_btn_conf);

    // 3. Probe & initialize MCP23017s on Bus 0 (or Bus 1)
    uint16_t test_val;
    if (i2c_read_reg16(I2C_NUM_0, MCP_ADDR_0, MCP_GPIOA, &test_val) == ESP_OK) {
        mcp_init(I2C_NUM_0, MCP_ADDR_0);
        s_mcp0_present = true;
        fprintf(stderr, "cynthia_input: MCP23017 at 0x20 initialized on I2C0\n"); fflush(stderr);
    } else if (i2c_read_reg16(I2C_NUM_1, MCP_ADDR_0, MCP_GPIOA, &test_val) == ESP_OK) {
        mcp_init(I2C_NUM_1, MCP_ADDR_0);
        s_mcp0_present = true;
        fprintf(stderr, "cynthia_input: MCP23017 at 0x20 initialized on I2C1\n"); fflush(stderr);
    } else {
        fprintf(stderr, "cynthia_input: MCP23017 at 0x20 NOT detected\n"); fflush(stderr);
    }

    if (i2c_read_reg16(I2C_NUM_0, MCP_ADDR_1, MCP_GPIOA, &test_val) == ESP_OK) {
        mcp_init(I2C_NUM_0, MCP_ADDR_1);
        s_mcp1_present = true;
        fprintf(stderr, "cynthia_input: MCP23017 at 0x21 initialized on I2C0\n"); fflush(stderr);
    } else if (i2c_read_reg16(I2C_NUM_1, MCP_ADDR_1, MCP_GPIOA, &test_val) == ESP_OK) {
        mcp_init(I2C_NUM_1, MCP_ADDR_1);
        s_mcp1_present = true;
        fprintf(stderr, "cynthia_input: MCP23017 at 0x21 initialized on I2C1\n"); fflush(stderr);
    } else {
        fprintf(stderr, "cynthia_input: MCP23017 at 0x21 NOT detected\n"); fflush(stderr);
    }

    // 4. Probe ADS1115 on Bus 1 (display bus) then Bus 0
    uint16_t ads_cfg = ADS_OS_SINGLE | ADS_MUX_AIN0 | ADS_PGA_4_096V | ADS_MODE_SINGLE | ADS_DR_860SPS | ADS_CQUE_NONE;
    if (ads_write_config_port(I2C_NUM_1, ads_cfg) == ESP_OK) {
        s_ads_port = I2C_NUM_1;
        s_ads_present = true;
        fprintf(stderr, "cynthia_input: ADS1115 at 0x48 initialized on I2C1 (GPIO 5/4)\n"); fflush(stderr);
    } else if (ads_write_config_port(I2C_NUM_0, ads_cfg) == ESP_OK) {
        s_ads_port = I2C_NUM_0;
        s_ads_present = true;
        fprintf(stderr, "cynthia_input: ADS1115 at 0x48 initialized on I2C0 (GPIO 17/16)\n"); fflush(stderr);
    } else {
        fprintf(stderr, "cynthia_input: ADS1115 at 0x48 NOT detected on either I2C bus\n"); fflush(stderr);
    }

    // 5. Full initial prescan: read all 16 pots + joystick so real values
    //    are available from the first Python poll, eliminating the ramp
    //    from 0.5→real that would override freshly-loaded patch params.
    if (s_pot_scan_enabled) {
        fprintf(stderr, "cynthia_input_init: prescanning pots...\n"); fflush(stderr);
        for (uint8_t i = 0; i < CYNTHIA_NUM_POTS; i++) {
            s_first_pot_read[i] = false;
            read_pot_mux(i);
            if (i % 4 == 0) vTaskDelay(pdMS_TO_TICKS(2));
        }
    } else {
        fprintf(stderr, "cynthia_input_init: legacy pot scan disabled"
                " (the mux pins belong to the slot driver)\n"); fflush(stderr);
    }
    // Joystick is read read_joystick_axes inside the loop.
    s_first_joy_x_read = false;
    s_first_joy_y_read = false;
    read_joystick_axes();
    fprintf(stderr, "cynthia_input_init: prescan done.\n"); fflush(stderr);
}

static inline void set_mux_channel(uint8_t ch) {
    gpio_set_level((gpio_num_t)DB2_A, (ch >> 0) & 1);
    gpio_set_level((gpio_num_t)DB2_B, (ch >> 1) & 1);
    gpio_set_level((gpio_num_t)DB2_C, (ch >> 2) & 1);
    gpio_set_level((gpio_num_t)DB2_D, (ch >> 3) & 1);
}

static void scan_keys_and_buttons(uint32_t now_ms) {
    uint16_t gpio0 = 0xFFFF, gpio1 = 0xFFFF;
    bool mcp0_ok = false, mcp1_ok = false;
    if (s_mcp0_present) {
        mcp0_ok = (i2c_read_reg16(I2C_NUM_0, MCP_ADDR_0, MCP_GPIOA, &gpio0) == ESP_OK);
    }
    if (s_mcp1_present) {
        mcp1_ok = (i2c_read_reg16(I2C_NUM_0, MCP_ADDR_1, MCP_GPIOA, &gpio1) == ESP_OK);
    }

    // 1. Scan 28 chromatic keys (skip any MCP whose I2C read failed so a bus
    //    hiccup never generates phantom Note-On/Off events).
    for (uint8_t i = 0; i < CYNTHIA_NUM_KEYS; i++) {
        if (key_pins[i].mcp == MCP_ADDR_0 && !mcp0_ok) continue;
        if (key_pins[i].mcp == MCP_ADDR_1 && !mcp1_ok) continue;
        uint16_t g = (key_pins[i].mcp == MCP_ADDR_0) ? gpio0 : gpio1;
        bool pressed = ((g & (1 << key_pins[i].pin)) == 0); // Active low

        if (pressed != s_key_state[i]) {
            if (now_ms - s_key_last_change[i] >= DEBOUNCE_MS) {
                s_key_last_change[i] = now_ms;
                s_key_state[i] = pressed;

                uint8_t midi_msg[3];
                if (pressed) {
                    int note = BASE_NOTE + i + (s_octave_shift * 12);
                    if (note < 0) note = 0;
                    if (note > 127) note = 127;
                    s_key_active_note[i] = (uint8_t)note;
                    midi_msg[0] = 0x90; // Note On ch 0
                    midi_msg[1] = (uint8_t)note;
                    midi_msg[2] = 100;  // Fixed velocity
                    midi_local(midi_msg, 3);
                    midi_tap_push(midi_msg, 3);
                } else if (s_key_active_note[i] <= 127) {
                    uint8_t note = s_key_active_note[i];
                    s_key_active_note[i] = 0xFF;
                    // If another physical key is currently holding the exact same
                    // MIDI note (possible after an octave switch), defer Note-Off
                    // until the last key holding that pitch releases.
                    bool still_held = false;
                    for (uint8_t k = 0; k < CYNTHIA_NUM_KEYS; k++) {
                        if (s_key_active_note[k] == note) {
                            still_held = true;
                            break;
                        }
                    }
                    if (!still_held) {
                        midi_msg[0] = 0x80; // Note Off ch 0
                        midi_msg[1] = note;
                        midi_msg[2] = 0;
                        midi_local(midi_msg, 3);
                        midi_tap_push(midi_msg, 3);
                    }
                }
            }
        }
    }

    // 2. Scan 4 MCP Buttons (0x20 PA4..PA7) with debounce (skip if MCP0 read failed)
    uint8_t btn_mask = 0;
    if (mcp0_ok) {
        for (uint8_t b = 0; b < 4; b++) {
            bool pressed = ((gpio0 & (1 << btn_pins[b].pin)) == 0); // Active low
            if (pressed != s_mcp_btn_state[b]) {
                if (now_ms - s_mcp_btn_debounce[b] >= DEBOUNCE_MS) {
                    s_mcp_btn_debounce[b] = now_ms;
                    s_mcp_btn_state[b] = pressed;
                    if (pressed) {
                        s_btn_press_time[b] = now_ms;
                        // End a take on Next down, not on release or a later UI poll.
                        s_btn_long_fired[b] = b == 3 && cynthia_loop_punch_out();
                    } else {
                        if (!s_btn_long_fired[b]) {
                            queue_btn_event(b, 0); // Short press
                        }
                    }
                }
            } else if (pressed && !s_btn_long_fired[b]) {
                if (now_ms - s_btn_press_time[b] >= LONG_PRESS_MS) {
                    s_btn_long_fired[b] = true;
                    queue_btn_event(b, 1); // Long press
                }
            }
            if (s_mcp_btn_state[b]) btn_mask |= (1 << b);
        }
    } else {
        // Preserve previous button mask on I2C read error
        btn_mask |= (s_btn_state & 0x0F);
    }

    // 3. Scan Joystick Button with debounce and long-press detection
    {
        bool joy_pressed = (gpio_get_level((gpio_num_t)DB1_G) == 1); // PULLDOWN: HIGH = pressed
        uint8_t b = 4; // Button index 4 = joystick button
        static uint32_t s_joy_press_time = 0;
        static bool s_joy_long_fired = false;

        if (joy_pressed != s_joy_btn_last) {
            if (now_ms - s_joy_debounce_time >= DEBOUNCE_MS) {
                s_joy_debounce_time = now_ms;
                s_joy_btn_last = joy_pressed;
                if (joy_pressed) {
                    s_joy_press_time = now_ms;
                    s_joy_long_fired = cynthia_loop_punch_out();
                } else {
                    if (!s_joy_long_fired) {
                        queue_btn_event(b, 0); // Short press
                    }
                }
            }
        } else if (joy_pressed && !s_joy_long_fired) {
            if (now_ms - s_joy_press_time >= LONG_PRESS_MS) {
                s_joy_long_fired = true;
                queue_btn_event(b, 1); // Long press
            }
        }

        if (joy_pressed) btn_mask |= (1 << 4);
        s_joy_btn = joy_pressed;
    }

    s_btn_state = btn_mask;
}

static void read_pot_mux(uint8_t pot_idx) {
    if (!s_ads_present) return;

    set_mux_channel(pot_idx);
    esp_rom_delay_us(100); // 100us settle time for MUX

    // AIN2 is MUX signal channel (ADC_A_2)
    uint16_t cfg = ADS_OS_SINGLE | ADS_MUX_AIN2 | ADS_PGA_4_096V | ADS_MODE_SINGLE | ADS_DR_860SPS | ADS_CQUE_NONE;
    ads_write_config_port(s_ads_port, cfg);
    vTaskDelay(pdMS_TO_TICKS(2)); // ~1.2ms conversion time at 860 SPS

    int16_t raw = 0;
    if (ads_read_conversion_port(s_ads_port, &raw) == ESP_OK) {
        s_ads_read_count++;
        if (raw < 0) raw = 0;
        float voltage = (float)raw * 0.125f / 1000.0f;
        float norm = voltage / 3.3f;
        if (norm > 1.0f) norm = 1.0f;
        if (norm < 0.0f) norm = 0.0f;

        // First read: snap directly to the real value (skip EMA ramp).
        if (!s_first_pot_read[pot_idx]) {
            s_knob_values[pot_idx] = norm;
            s_first_pot_read[pot_idx] = true;
        } else {
            s_knob_values[pot_idx] = POT_EMA_ALPHA * norm + (1.0f - POT_EMA_ALPHA) * s_knob_values[pot_idx];
        }
    }
}

static inline float median3f(float a, float b, float c) {
    if (a > b) { float t = a; a = b; b = t; }
    if (b > c) { float t = b; b = c; c = t; }
    if (a > b) { float t = a; a = b; b = t; }
    return b;
}

static float s_joy_y_hist[3] = {0.5f, 0.5f, 0.5f};
static float s_joy_x_hist[3] = {0.5f, 0.5f, 0.5f};
static uint8_t s_joy_y_hi = 0, s_joy_x_hi = 0;

static void read_joystick_axes(void) {
    if (!s_ads_present) return;

    int16_t raw = 0;
    // Joystick Y (AIN0 = ADC_A_1)
    if (ads_read_channel_checked(s_ads_port, ADS_MUX_AIN0, &raw)) {
        if (raw < 0) raw = 0;
        float norm = ((float)raw * 0.125f / 1000.0f) / 4.096f;
        if (norm > 1.0f) norm = 1.0f;
        if (norm < 0.0f) norm = 0.0f;
        if (!s_first_joy_y_read) {
            s_joy_y_hist[0] = s_joy_y_hist[1] = s_joy_y_hist[2] = norm;
            s_joy_y = norm;
            s_first_joy_y_read = true;
        } else {
            s_joy_y_hist[s_joy_y_hi] = norm;
            s_joy_y_hi = (uint8_t)((s_joy_y_hi + 1) % 3);
            float med = median3f(s_joy_y_hist[0], s_joy_y_hist[1], s_joy_y_hist[2]);
            s_joy_y = JOY_EMA_ALPHA * med + (1.0f - JOY_EMA_ALPHA) * s_joy_y;
        }
    }

    // Joystick X (AIN1 = ADC_B_1)
    if (ads_read_channel_checked(s_ads_port, ADS_MUX_AIN1, &raw)) {
        if (raw < 0) raw = 0;
        float norm = ((float)raw * 0.125f / 1000.0f) / 4.096f;
        if (norm > 1.0f) norm = 1.0f;
        if (norm < 0.0f) norm = 0.0f;
        if (!s_first_joy_x_read) {
            s_joy_x_hist[0] = s_joy_x_hist[1] = s_joy_x_hist[2] = norm;
            s_joy_x = norm;
            s_first_joy_x_read = true;
        } else {
            s_joy_x_hist[s_joy_x_hi] = norm;
            s_joy_x_hi = (uint8_t)((s_joy_x_hi + 1) % 3);
            float med = median3f(s_joy_x_hist[0], s_joy_x_hist[1], s_joy_x_hist[2]);
            s_joy_x = JOY_EMA_ALPHA * med + (1.0f - JOY_EMA_ALPHA) * s_joy_x;
        }
    }
}

void cynthia_input_task(void *pvParameters) {
    fprintf(stderr, "cynthia_input_task: starting...\n"); fflush(stderr);
    cynthia_input_init();
    // Take ownership of the software watchdog. Done here (core 0, its own task)
    // because the point is to survive a hung MicroPython VM on core 1.
    cynthia_wdt_init();
    fprintf(stderr, "cynthia_input_task: init complete, entering loop (ads_present=%d, mcp0=%d, mcp1=%d)\n",
            s_ads_present, s_mcp0_present, s_mcp1_present);
    fflush(stderr);

    uint8_t pot_cursor = 0;
    uint32_t last_joy_poll = 0;

    for (;;) {
        uint32_t now_ms = (uint32_t)(esp_timer_get_time() / 1000ULL);
        s_task_loop_count++;

        // 0. Software watchdog: feeds come from the Python UI poll. If those
        //    stop (hung sketch), this reboots the board. Runs first so a long
        //    I2C scan below can't delay the recovery decision.
        cynthia_wdt_check();

        // 1. Fast Key & Button Scan (every iteration, ~6ms)
        scan_keys_and_buttons(now_ms);

        // 2. Interleaved Pot Scan (POTS_PER_ITER channels per iteration).
        //    Skipped entirely when disabled: read_pot_mux() writes the mux
        //    address GPIOs, which on the current board are the counter CLK and
        //    the MCP3002 SPI bus.
        if (s_pot_scan_enabled) {
            for (uint8_t _p = 0; _p < POTS_PER_ITER; _p++) {
                read_pot_mux(pot_cursor);
                pot_cursor = (uint8_t)((pot_cursor + 1) % CYNTHIA_NUM_POTS);
            }
        }

        // 3. Joystick scan at ~40Hz
        if (now_ms - last_joy_poll >= 25) {
            read_joystick_axes();
            last_joy_poll = now_ms;
        }

        vTaskDelay(pdMS_TO_TICKS(1));
    }
}

// Turn the legacy direct-address pot scan on/off (see s_pot_scan_enabled).
// Enabling (re)claims the mux GPIOs as outputs; disabling releases them to
// inputs so whoever owns the slot can configure them. Returns the new state.
bool cynthia_pot_scan_enable(bool on) {
    s_pot_scan_enabled = on;
    gpio_config_t mux_conf = {
        .pin_bit_mask = (1ULL << DB2_A) | (1ULL << DB2_B) | (1ULL << DB2_C) | (1ULL << DB2_D),
        .mode = on ? GPIO_MODE_OUTPUT : GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = on ? GPIO_PULLDOWN_ENABLE : GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&mux_conf);
    if (!on) {
        for (int i = 0; i < CYNTHIA_NUM_POTS; i++) s_first_pot_read[i] = false;
    }
    return s_pot_scan_enabled;
}

bool cynthia_pot_scan_enabled(void) {
    return s_pot_scan_enabled;
}

// Thread-safe cached getters
void cynthia_get_knobs(float *out_knobs, uint8_t count) {
    if (!out_knobs) return;
    uint8_t n = (count < CYNTHIA_NUM_POTS) ? count : CYNTHIA_NUM_POTS;
    for (uint8_t i = 0; i < n; i++) {
        out_knobs[i] = s_knob_values[i];
    }
}

void cynthia_get_joystick(float *out_x, float *out_y, bool *out_btn) {
    if (out_x) *out_x = s_joy_x;
    if (out_y) *out_y = s_joy_y;
    if (out_btn) *out_btn = s_joy_btn;
}

uint8_t cynthia_get_buttons(void) {
    return s_btn_state;
}

bool cynthia_get_button_event(uint8_t *btn_idx, uint8_t *kind) {
    uint8_t tail = s_evt_tail;
    if (s_evt_head == tail) return false;
    __sync_synchronize();
    if (btn_idx) *btn_idx = s_evt_queue[tail].btn;
    if (kind) *kind = s_evt_queue[tail].kind;
    __sync_synchronize();
    s_evt_tail = (uint8_t)((tail + 1) % BTN_EVT_QUEUE_SIZE);
    return true;
}

int8_t cynthia_get_octave_shift(void) {
    return s_octave_shift;
}

void cynthia_set_octave_shift(int8_t shift) {
    if (shift < -4) shift = -4;
    if (shift > 4) shift = 4;
    s_octave_shift = shift;
}

void cynthia_get_debug_status(uint32_t *out_loops, uint32_t *out_ads_reads, uint8_t *out_ads_present, uint8_t *out_ads_port) {
    if (out_loops) *out_loops = s_task_loop_count;
    if (out_ads_reads) *out_ads_reads = s_ads_read_count;
    if (out_ads_present) *out_ads_present = s_ads_present ? 1 : 0;
    if (out_ads_port) *out_ads_port = (uint8_t)s_ads_port;
}

// Direct write onto the C-owned ESP-IDF I2C master driver (port 0 or 1).
// Avoids Python machine.I2C calling i2c_driver_delete()/i2c_driver_install()
// while Core 0 is actively polling MCP23017/ADS1115 on the same buses.
int cynthia_i2c_write(uint8_t port, uint8_t addr, const uint8_t *buf, uint32_t len) {
    if (port > 1 || buf == NULL || len == 0) return -1;
    esp_err_t ret = i2c_master_write_to_device((i2c_port_t)port, addr, buf, len, pdMS_TO_TICKS(50));
    return (ret == ESP_OK) ? 0 : (int)ret;
}

// ---------------------------------------------------------------------------
// Non-blocking Core-0 SH1106 display flush.
//
// Pushing 2-8 pages of a 128x64 SH1106 over 400kHz I2C takes 6-26 ms. Doing
// that synchronously from Core 1's UI poll stalled MicroPython (and every pot
// parameter update, MIDI bend/CC, and LED write) for the entire transfer.
//
// Here Core 1 copies the 1024-byte framebuffer into a staging slot under a
// spinlock (~15 us) and notifies a low-priority Core-0 task. The Core-0 task
// diffs against its shadow copy and sends only dirty pages over ESP-IDF's
// per-port mutex-serialized I2C master driver (which shares I2C1 cleanly with
// cynthia_input_task's ADS1115 reads). Latest-frame-wins: if Python paints
// again while a flush is in flight, the staging slot is overwritten in place
// with zero backlog and zero Core-1 blocking.
// ---------------------------------------------------------------------------
#define DISP_WIDTH 128
#define DISP_PAGES 8
#define DISP_FB_BYTES (DISP_WIDTH * DISP_PAGES)
#define DISP_COL_OFFSET 2

static portMUX_TYPE s_disp_mux = portMUX_INITIALIZER_UNLOCKED;
static TaskHandle_t s_disp_task = NULL;
static uint8_t s_disp_stage[DISP_FB_BYTES];
static uint8_t s_disp_shadow[DISP_FB_BYTES];
static bool s_disp_has_shadow = false;
static bool s_disp_pending = false;
static bool s_disp_force = false;
static uint8_t s_disp_port = 1;
static uint8_t s_disp_addr = 0x3C;

static void cynthia_disp_task(void *arg) {
    (void)arg;
    static uint8_t work[DISP_FB_BYTES];
    static uint8_t page_tx[DISP_WIDTH + 1];
    page_tx[0] = 0x40;

    for (;;) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        for (;;) {
            uint8_t port, addr;
            bool force;
            taskENTER_CRITICAL(&s_disp_mux);
            if (!s_disp_pending) {
                taskEXIT_CRITICAL(&s_disp_mux);
                break;
            }
            memcpy(work, s_disp_stage, DISP_FB_BYTES);
            port = s_disp_port;
            addr = s_disp_addr;
            force = s_disp_force;
            s_disp_pending = false;
            s_disp_force = false;
            taskEXIT_CRITICAL(&s_disp_mux);

            for (uint8_t page = 0; page < DISP_PAGES; page++) {
                uint32_t off = (uint32_t)page * DISP_WIDTH;
                if (!force && s_disp_has_shadow &&
                    memcmp(work + off, s_disp_shadow + off, DISP_WIDTH) == 0) {
                    continue;
                }
                // SH1106 has no horizontal addressing mode; set page + col per page.
                // All 3 commands go in a single 4-byte I2C transaction (control=0x00
                // + 3 command bytes), saving 2 START/STOP cycles per dirty page.
                uint8_t cmd[4] = {
                    0x00,
                    (uint8_t)(0xB0 | page),
                    (uint8_t)(0x00 | (DISP_COL_OFFSET & 0x0F)),
                    (uint8_t)(0x10 | ((DISP_COL_OFFSET >> 4) & 0x0F)),
                };
                if (i2c_master_write_to_device((i2c_port_t)port, addr, cmd, 4, pdMS_TO_TICKS(50)) != ESP_OK) {
                    // Leave shadow untouched for this page so next flush retries it.
                    continue;
                }
                memcpy(page_tx + 1, work + off, DISP_WIDTH);
                if (i2c_master_write_to_device((i2c_port_t)port, addr, page_tx, DISP_WIDTH + 1, pdMS_TO_TICKS(50)) == ESP_OK) {
                    memcpy(s_disp_shadow + off, work + off, DISP_WIDTH);
                }
                // Yield 1ms between dirty pages so cynthia_input_task's ADS1115
                // joystick reads on the shared I2C1 bus never starve during a
                // full-screen list scroll flush.
                vTaskDelay(pdMS_TO_TICKS(1));
            }
            s_disp_has_shadow = true;
        }
    }
}

int cynthia_display_flush(uint8_t port, uint8_t addr, const uint8_t *buf, uint32_t len, bool force) {
    if (port > 1 || buf == NULL || len != DISP_FB_BYTES) return -1;
    if (s_disp_task == NULL) {
        BaseType_t ok = xTaskCreatePinnedToCore(
            cynthia_disp_task, "cynthia_disp", 3072, NULL,
            ESP_TASK_PRIO_MIN + 1, &s_disp_task, 0);
        if (ok != pdPASS) {
            s_disp_task = NULL;
            return -2;
        }
    }
    taskENTER_CRITICAL(&s_disp_mux);
    memcpy(s_disp_stage, buf, DISP_FB_BYTES);
    s_disp_port = port;
    s_disp_addr = addr;
    if (force) s_disp_force = true;
    s_disp_pending = true;
    taskEXIT_CRITICAL(&s_disp_mux);
    xTaskNotifyGive(s_disp_task);
    return 0;
}

#endif // ESP_PLATFORM
