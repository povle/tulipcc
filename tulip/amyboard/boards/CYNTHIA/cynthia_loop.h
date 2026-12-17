#pragma once

#include <stdbool.h>
#include <stdint.h>

#define LOOP_TRACKS 4
#define LOOP_NOTES 192

typedef struct {
    uint32_t position, length; // shared audio blocks at normal speed
    uint8_t speed;
    int8_t armed;
    bool playing, recording;
    uint8_t muted, counts[LOOP_TRACKS];
} cynthia_loop_status_t;

// Physical key scanner and AMY bus-0 render callback, respectively.
void cynthia_loop_key(uint8_t note, uint8_t velocity);
bool cynthia_loop_punch_out(void);
void cynthia_loop_tick(void);
bool cynthia_loop_bus_audible(uint16_t bus);

// VM only. Track indices are zero-based.
uint16_t cynthia_loop_free_preset(void);
bool cynthia_loop_control(const char *action, int track, int value);
void cynthia_loop_status(cynthia_loop_status_t *out);
