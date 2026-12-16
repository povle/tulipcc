# Four audio-clocked MIDI clips. Only the mixer and display run on the VM.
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
        self.last_poll = None
        self.state = None
        self.load = 0
        self.playing = False

    def refresh(self, now=None):
        if now is not None and self.last_poll is not None and time.ticks_diff(now, self.last_poll) < 50:
            return False
        self.last_poll = now
        old = self.state
        self.state = tulip.cynthia_loop_status()
        (self.playing, self.armed, self.recording, self.position, self.length,
         self.bpm, self.muted, self.counts) = self.state
        for i in range(4):
            if not self.counts[i] and self.armed != i:
                self.names[i] = None
                self.level[i] = 100
                self.shift[i] = 0
        # AMY reports the smoothed fraction of the audio deadline, not system CPU.
        load = min(999, int(tulip.amy_render_load() * 100 + 0.5))
        changed = old != self.state or load != self.load
        self.load = load
        return changed

    def command(self, action, value=0):
        ok = tulip.cynthia_loop_control(action, self.track, value)
        self.refresh()
        return ok

    def record(self, name):
        self.refresh()
        i = self.track
        if self.armed >= 0:
            self.command('finish')
        elif self.counts[i] >= 96:
            return t('loop_full')
        elif not self.command('arm'):
            return t('loop_no_sound')
        elif not self.names[i]:
            self.names[i] = name

    def move(self, dx, dy):
        if dy and self.armed < 0:
            self.track = max(0, min(3, self.track - dy))
        elif dx and self.armed < 0:
            self.command('mute', int(dx < 0))

    def adjust(self, ch, delta):
        i = self.track
        if ch == 0:
            self.command('bpm', max(40, min(240, self.bpm + delta)))
        elif ch == 1:
            bars = self.length // 384
            bars = min(4, bars * 2) if delta > 0 else max(1, bars // 2)
            if not self.command('bars', bars):
                return t('loop_locked')
        elif self.counts[i]:
            if ch == 2:
                level = max(0, min(100, self.level[i] + delta))
                if self.command('level', level):
                    self.level[i] = level
            elif ch == 3:
                shift = max(-12, min(12, self.shift[i] + delta))
                if self.command('transpose', shift):
                    self.shift[i] = shift

    def draw(self, disp):
        font, small = display.FONT_5X7, display.FONT_4X6
        mode = 'loop_rec' if self.recording else 'loop_arm' if self.armed >= 0 else (
            'loop_play' if self.playing else 'loop_stop')
        disp.fill_rect(0, 0, 128, 10, 1)
        disp.draw_str(font, 2, 8, '1:%d 2:%dx4' % (self.bpm, self.length // 384), 0)
        disp.draw_str(font, 64, 8, t(mode), 0)
        load = 'DSP%d%%' % self.load
        disp.draw_str(font, 126 - disp.str_width(font, load), 8, load, 0)
        # Four lanes: arm/mute flag, patch, MIDI note count, level, transpose.
        for i in range(4):
            y = 18 + i * 10
            ink = 0 if self.track == i else 1
            if not ink:
                disp.fill_rect(0, y - 7, 128, 10, 1)
            flag = '*' if self.armed == i else 'M' if self.muted & (1 << i) else ' '
            disp.draw_str(font, 2, y, '%d%s' % (i + 1, flag), ink)
            name = self.names[i] or t('empty')
            disp.draw_str(font, 15, y, disp.fit_text(font, name, 55), ink)
            if self.counts[i]:
                disp.draw_str(font, 72, y, '%2d' % self.counts[i], ink)
                disp.draw_str(font, 89, y, '%3d' % self.level[i], ink)
                disp.draw_str(font, 111, y, '%+3d' % self.shift[i], ink)
        beats = self.length // 96
        for b in range(beats):
            disp.hline(b * 128 // beats, 53, 128 // beats - 1, 1)
            if b % 4 == 0:
                disp.vline(b * 128 // beats, 52, 3, 1)
        disp.fill_rect(self.position * 125 // self.length, 51, 3, 5, 1)
        hint = 'loop_hint'
        if self.armed >= 0:
            hint = 'loop_wait' if not self.recording else 'loop_take'
        if self.counts[self.track] >= 96:
            hint = 'loop_full'
        disp.draw_str(small, 2, 63, t(hint), 1)
