#pragma once
#include <stdint.h>

#define USB_MIX_RATE 44100
#define USB_MIX_MAX_FRAMES 45

// USB task owns packetization and reset; I2S task owns rendering.
int16_t *cynthia_usb_mix(void);
unsigned cynthia_usb_packet(int16_t *stereo);
void cynthia_usb_stop(void);
