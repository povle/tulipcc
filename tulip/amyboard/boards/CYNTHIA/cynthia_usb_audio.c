#include "py/runtime.h"
#include "py/mphal.h"
#include "cynthia_usb_stream.h"

#ifndef NO_QSTR
#include "shared/tinyusb/mp_usbd.h"
#include "tusb.h"
#include "freertos/queue.h"
#include "cynthia_input.h"

// Never block the key scanner or VM on a stalled or absent USB host.
// Keep room for an entire keybed release during a burst of knob changes.
static QueueHandle_t midi_tx;
void cynthia_usb_midi(uint8_t status, uint8_t data1, uint8_t data2) {
    if (!midi_tx || !tud_ready()) return;
    uint8_t packet[4] = {status >> 4, status, data1, data2};
    if (status >= 0xb0 && uxQueueSpacesAvailable(midi_tx) <= 32) return;
    xQueueSend(midi_tx, packet, 0);
}

_Static_assert(CFG_TUD_AUDIO_FUNC_1_EP_IN_SZ_MAX == USB_MIX_MAX_FRAMES * 4, "stereo PCM packet size");

// Run the TinyUSB event queue independently of Python GC and display work.
// This is the only consumer of the FreeRTOS-backed device event queue.
static void usb_task(void *arg) {
    uint8_t packet[4];
    for (;;) {
        tud_task_ext(1, false);
        while (xQueuePeek(midi_tx, packet, 0)) {
            if (!tud_midi_packet_write(packet)) break;
            xQueueReceive(midi_tx, packet, 0);
        }
    }
}

void cynthia_usb_start(void) {
    static TaskHandle_t task;
    if (!midi_tx) {
        midi_tx = xQueueCreate(128, 4);
        if (!midi_tx) abort();
    }
    if (!task && xTaskCreatePinnedToCore(usb_task, "usb_audio", 4096, NULL,
            configMAX_PRIORITIES - 1, &task, 1) != pdPASS) {
        abort();
    }
}

// The CDC driver calls this on the USB task. Keep stdin and Ctrl-C processing
// on the VM thread, including when mp_usbd_task is polled directly by stdio.
void cynthia_usb_rx_ready(uint8_t itf) {
    mp_usbd_schedule_task();
    mp_hal_wake_main_task();
}

void cynthia_usb_poll_cdc(uint32_t timeout_ms, bool in_isr) {
    extern TaskHandle_t mp_main_task_handle;
    if (xTaskGetCurrentTaskHandle() == mp_main_task_handle && tud_cdc_available()) {
        tud_cdc_rx_cb(0);
    }
}

bool tud_audio_get_req_entity_cb(uint8_t port, const tusb_control_request_t *req) {
    if ((req->wIndex >> 8) != 4 || (req->wValue & 0xff)) return false;
    unsigned control = req->wValue >> 8;
    if (control == AUDIO_CS_CTRL_CLK_VALID && req->bRequest == AUDIO_CS_REQ_CUR) {
        uint8_t valid = 1;
        return tud_audio_buffer_and_schedule_control_xfer(port, req, &valid, sizeof(valid));
    }
    if (control != AUDIO_CS_CTRL_SAM_FREQ) return false;
    if (req->bRequest == AUDIO_CS_REQ_CUR) {
        uint32_t rate = USB_MIX_RATE;
        return tud_audio_buffer_and_schedule_control_xfer(port, req, &rate, sizeof(rate));
    }
    if (req->bRequest == AUDIO_CS_REQ_RANGE) {
        // One discrete rate: MIN = MAX, RES = 0.
        uint8_t range[] = { U16_TO_U8S_LE(1), U32_TO_U8S_LE(USB_MIX_RATE),
                            U32_TO_U8S_LE(USB_MIX_RATE), U32_TO_U8S_LE(0) };
        return tud_audio_buffer_and_schedule_control_xfer(port, req, range, sizeof(range));
    }
    return false;
}

// TinyUSB requests the first packet before the SET_INTERFACE callback fires.
bool tud_audio_tx_done_pre_load_cb(uint8_t port, uint8_t function, uint8_t ep, uint8_t alt) {
    int16_t packet[USB_MIX_MAX_FRAMES * 2];
    unsigned bytes = cynthia_usb_packet(packet) * 4;
    return tud_audio_write(packet, bytes) == bytes;
}

bool tud_audio_set_itf_close_EP_cb(uint8_t port, const tusb_control_request_t *req) {
    cynthia_usb_stop();
    return true;
}

void tud_mount_cb(void) { cynthia_usb_stop(); }
void tud_umount_cb(void) { xQueueReset(midi_tx); cynthia_usb_stop(); }
void tud_suspend_cb(bool remote_wakeup_en) { xQueueReset(midi_tx); cynthia_usb_stop(); }
#endif
