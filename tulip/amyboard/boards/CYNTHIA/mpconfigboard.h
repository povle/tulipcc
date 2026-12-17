// CYNTHIA board configuration
// Compact ESP32-S3 music controller with PCM5102A + ADS1115

#include "pins.h"

#define MICROPY_HW_BOARD_NAME "CYNTHIA (AMYboard)"
#define MICROPY_HW_MCU_NAME "ESP32S3"

// TinyUSB CDC for REPL + USB MIDI (required for web UI compatibility)
#define MICROPY_HW_ENABLE_UART_REPL (0)
#define MICROPY_HW_USB_CDC (1)
#define MICROPY_HW_ESP_USB_SERIAL_JTAG (0)
#define MICROPY_HW_ENABLE_USBDEV (1)
#define MICROPY_HW_USB_CDC_1200BPS_TOUCH (1)

// No DAC on Cynthia
#define MICROPY_PY_MACHINE_DAC (0)

// Bluetooth LE (BLE-MIDI peripheral, cynthia/ble_midi.py). The esp32 port
// disables MicroPython's `bluetooth` module for Tulip boards by default; this
// opts CYNTHIA back in. The stack itself is selected by CONFIG_BT_* in
// boards/CYNTHIA/sdkconfig.board (NimBLE, peripheral role).
#define MICROPY_BOARD_WANTS_BLUETOOTH (1)

// TinyUSB buffer sizes
#define CFG_TUD_MIDI_RX_BUFSIZE 512
#define CFG_TUD_MIDI_TX_BUFSIZE 64

// Separate USB identity for the CDC + MIDI + UAC2 configuration (audio bit 4).
#define MICROPY_HW_USB_PID 0x4019
#define MICROPY_HW_USB_PRODUCT_FS_STRING "CYNTHIA (AMYboard)"
#define CFG_TUSB_OS OPT_OS_FREERTOS
#define CFG_TUSB_OS_INC_PATH freertos/
#define CFG_TUD_AUDIO 1
#define CFG_TUD_AUDIO_FUNC_1_DESC_LEN (TUD_AUDIO_MIC_ONE_CH_DESC_LEN - (TUD_AUDIO_DESC_FEATURE_UNIT_ONE_CHANNEL_LEN))
#define CFG_TUD_AUDIO_FUNC_1_N_AS_INT 1
#define CFG_TUD_AUDIO_FUNC_1_CTRL_BUF_SZ 64
#define CFG_TUD_AUDIO_ENABLE_EP_IN 1
// One packet at a time; the master-mix ring handles drift, not TinyUSB's FIFO.
#define CFG_TUD_AUDIO_EP_IN_FLOW_CONTROL 0
#define CFG_TUD_AUDIO_FUNC_1_EP_IN_SZ_MAX 180
#define CFG_TUD_AUDIO_FUNC_1_EP_IN_SW_BUF_SZ 180