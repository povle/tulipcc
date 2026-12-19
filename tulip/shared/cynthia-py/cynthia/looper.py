# Four audio-clocked MIDI tracks. Only the mixer and display run on the VM.
import time
import tulip
from . import display
from .i18n import t


class Looper:
    def __init__(self):
        self.active = False
        self.track = 0
        self.names = [None] * 4
        self.level = [100] * 4
        self.shift = [0] * 4
        self.live = 'MIDI'
        self.last_poll = None
        self.state = None
        self.load = 0
        self.playing = False
        self.armed = -1
        self.new_track = -1
        self.just_added = -1
        self.hint_until = None

    def refresh(self, now=None):
        if now is not None and self.last_poll is not None and time.ticks_diff(now, self.last_poll) < 50:
            return False
        self.last_poll = now
        old = self.state
        self.state = tulip.cynthia_loop_status()
        (self.playing, self.armed, self.recording, self.position, self.length,
         self.speed, self.muted, self.counts, self.capacity, self.block, self.rate) = self.state
        for i in range(4):
            if not self.counts[i] and self.armed != i:
                self.names[i] = None
                self.level[i] = 100
                self.shift[i] = 0
        # A punch-out can come directly from the switch scanner, between polls.
        if self.armed < 0 and self.new_track >= 0:
            i = self.new_track
            self.new_track = -1
            if self.counts[i]:
                for offset in range(1, 4):
                    dest = (i + offset) % 4
                    if not self.counts[dest]:
                        self.track = dest
                        self.just_added = i
                        break
        # Smoothed fraction of the audio deadline, not system CPU.
        load = min(999, int(tulip.amy_render_load() * 100 + 0.5))
        changed = old != self.state or load != self.load
        self.load = load
        if now is not None and self.hint_until is not None and time.ticks_diff(now, self.hint_until) >= 0:
            self.hint_until = None
            changed = True
        return changed

    def command(self, action, value=0, track=None):
        ok = tulip.cynthia_loop_control(action, self.track if track is None else track, value)
        self.refresh()
        return ok

    def record(self):
        self.refresh()
        i = self.track
        if self.armed >= 0:
            self.command('finish')
        elif self.counts[i] >= self.capacity:
            return t('loop_full')
        elif not self.command('arm'):
            return t('loop_no_sound')
        elif self.names[i] is None:
            self.new_track = i
            self.names[i] = self.live

    def undo(self):
        # Immediately after auto-advance, undo the take, not the blank row.
        if self.just_added >= 0 and not self.counts[self.track] and self.armed < 0:
            self.track = self.just_added
        self.just_added = -1
        return self.command('undo')

    def move(self, dx, dy):
        if self.armed >= 0:
            return
        if dy:
            self.just_added = -1
            self.track = (self.track - dy) % 4
        elif dx and self.counts[self.track]:
            self.command('mute', int(dx < 0))

    def adjust(self, ch, delta):
        if ch < 4:
            value = max(0, min(100, self.level[ch] + delta))
            if self.counts[ch] and self.command('level', value, ch):
                self.level[ch] = value
        elif ch == 4:
            self.command('speed', max(50, min(200, self.speed + delta)))
        elif ch == 5 and self.counts[self.track]:
            i = self.track
            value = max(-12, min(12, self.shift[i] + delta))
            if self.command('transpose', value):
                self.shift[i] = value

    def led(self, i):
        if i == self.armed:
            return (255, 0, 0) if self.recording else (255, 100, 0)
        if self.muted & (1 << i):
            return (48, 12, 0)
        if self.counts[i]:
            return (0, 200, 30) if self.playing else (100, 90, 0)
        return (255, 220, 0) if i == self.track else (20, 15, 0)

    def _time(self, blocks):
        tenths = blocks * self.block * 1000 // (self.rate * self.speed)
        if tenths < 600:
            return '%d.%d' % (tenths // 10, tenths % 10)
        return '%d:%02d' % (tenths // 600, tenths // 10 % 60)

    def _hint(self, knob):
        if self.armed >= 0:
            if self.counts[self.armed] >= self.capacity:
                return t('loop_limit')
            if not self.recording:
                return t('loop_wait')
            return t('loop_layer' if self.length else 'loop_take')
        if knob >= 0:
            if knob < 4:
                return 'K%d %s: %s' % (knob + 1, t('loop_mix'),
                    '%d%%' % self.level[knob] if self.counts[knob] else t('empty'))
            if knob == 4:
                return '%s: %d%%' % (t('loop_speed'), self.speed)
            if knob == 5:
                return '%s: %+d' % (t('loop_shift'), self.shift[self.track])
            return '%s: %s' % (t('loop_patch'), self.live)
        if self.counts[self.track]:
            return t('loop_dub')
        if self.playing:
            return t('loop_play_hint')
        return t('loop_resume' if self.length else 'loop_hint')

    def draw(self, disp, knob=-1):
        font, small = display.FONT_5X7, display.FONT_4X6
        mode = 'loop_rec' if self.recording else 'loop_arm' if self.armed >= 0 else (
            'loop_play' if self.playing else 'loop_stop')
        disp.fill_rect(0, 0, 128, 10, 1)
        disp.draw_str(font, 2, 8, t(mode), 0)
        clock = self._time(self.position) + '/' + (self._time(self.length) if self.length else '--')
        disp.draw_str(font, 28, 8, disp.fit_text(font, clock, 59), 0)
        load = 'DSP%d%%' % self.load
        disp.draw_str(font, 126 - disp.str_width(font, load), 8, load, 0)
        for i in range(4):
            y = 18 + i * 10
            ink = 0 if self.track == i else 1
            if not ink:
                disp.fill_rect(0, y - 7, 128, 10, 1)
            flag = '*' if self.armed == i else 'M' if self.muted & (1 << i) else ' '
            disp.draw_str(font, 2, y, '%d%s' % (i + 1, flag), ink)
            name = self.names[i] or ('>' + self.live if not ink else '-')
            disp.draw_str(font, 14, y, disp.fit_text(font, name, 61), ink)
            if self.counts[i]:
                if self.shift[i]:
                    disp.draw_str(font, 76, y, '%+3d' % self.shift[i], ink)
                disp.hline(93, y - 2, 16, ink)
                disp.fill_rect(93 + self.level[i] * 13 // 100, y - 5, 3, 6, ink)
                disp.draw_str(font, 111, y, '%3d' % self.level[i], ink)
            elif not ink and self.armed < 0:
                disp.draw_str(small, 82, y, 'K7 ' + t('patch'), ink)
        if self.length:
            disp.hline(1, 53, 126, 1)
            for x in (1, 32, 63, 94, 126):
                disp.vline(x, 52, 3, 1)
            disp.fill_rect(self.position * 125 // self.length, 51, 3, 5, 1)
        elif self.recording:
            disp.hline(1, 53, max(1, self.counts[self.track] * 126 // self.capacity), 1)
        if knob >= 0:
            self.hint_until = time.ticks_add(time.ticks_ms(), 500)
        disp.draw_str(small, 2, 63, disp.fit_text(small, self._hint(knob), 124), 1)
