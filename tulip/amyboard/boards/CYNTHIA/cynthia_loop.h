#pragma once

#include <stdbool.h>
#include <stdint.h>

#define LOOP_TRACKS 4
#define LOOP_NOTES 96
#define LOOP_PPQ 96

typedef struct {
    uint16_t position, length, bpm;
    int8_t armed;
    bool playing, recording;
    uint8_t muted, counts[LOOP_TRACKS];
} cynthia_loop_status_t;

// Physical key scanner and AMY bus-0 render callback, respectively.
void cynthia_loop_key(uint8_t note, uint8_t velocity);
void cynthia_loop_tick(void);

// VM only. Track indices are zero-based.
bool cynthia_loop_control(const char *action, int track, int value);
void cynthia_loop_status(cynthia_loop_status_t *out);
