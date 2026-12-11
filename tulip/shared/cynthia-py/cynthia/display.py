
# cynthia/display.py
# SH1106 128x64 OLED driver for the CYNTHIA mainboard.
# The display sits on I2C bus 0 (same bus as ADS1115), address 0x3C.
# Uses MicroPython framebuf in MONO_VLSB format (same as SSD1306/SH1106).
#
# The original Arduino firmware uses U8G2_SH1106_128X64_NONAME_F_HW_I2C
# with rotation U8G2_R2 (180°). We replicate that here.

import time
import framebuf
from machine import I2C, Pin
from . import pins, i18n

import tulip

# U8G2 Font Constants
FONT_5X7 = 0            # u8g2_font_5x7_tr (status bar, headers, labels)
FONT_4X6 = 1            # u8g2_font_4x6_tr (micro labels, slider annotations)
FONT_7X13 = 2           # u8g2_font_7x13_tr (sampler / status values)
FONT_TENFATGUYS = 3     # u8g2_font_tenfatguys_tf (patch names, bold titles)
FONT_TENTHINNERGUYS = 4 # u8g2_font_tenthinnerguys_tf (instrument grid menu labels)
FONT_RESOLEDBOLD = 5    # u8g2_font_resoledbold_tr (synth name in status bar header)
FONT_SPLEEN12X24 = 6    # u8g2_font_spleen12x24_mu (large readout numbers)
# Bold face WITH Cyrillic, used only when text is non-ASCII: the faces above are
# ASCII-only (spleen/ten*guys/resoled have no Cyrillic build upstream). Kept as a
# fallback rather than a replacement so the original look is preserved for
# English and for all instrument/patch content.
FONT_6X13B = 7           # u8g2_font_6x13B_t_cyrillic (Cyrillic fallback)
# SH1106 I2C address (0x3C or 0x3D)
SH1106_ADDR = 0x3C

# Display dimensions
WIDTH = 128
HEIGHT = 64

# SH1106 has a 132-wide internal RAM; the visible 128 columns start at offset 2
_COL_OFFSET = 2

# I2C command/data prefixes
_CMD = 0x00
_DATA = 0x40


class SH1106:
    """SH1106 128x64 OLED display driver with framebuf backing."""

    def __init__(self, i2c=None, addr=SH1106_ADDR, rotate=0):
        """Initialize the SH1106 display.

        Args:
            i2c: machine.I2C instance (created if None)
            addr: I2C address (default 0x3C)
            rotate: rotation (0 or 2 for 180°). Default 0: on the actual
            CYNTHIA panel the rotate=2 command pair renders upside down
            (U8G2's SH1106 driver inverts the remap/COM-scan convention
            relative to the SSD1306, so our pairs land flipped).
        """
        self.addr = addr
        self.rotate = rotate
        self.width = WIDTH
        self.height = HEIGHT

        if i2c is None:
            i2c = I2C(0, scl=Pin(pins.I2C_SCL), sda=Pin(pins.I2C_SDA), freq=400000)
        self.i2c = i2c
        # NOTE: no 0x20/0x21/0x22 memory-addressing commands here. Those are
        # SSD1306 commands; the SH1106 has no addressing mode at all - it takes
        # a page (0xB0|page) and a column, and its column pointer wraps within
        # the row instead of advancing to the next page. Sending them put the
        # panel in an undefined state, and a single 1024-byte write then filled
        # page 0 eight times over, which is what garbled the screen.
        # Shadow of what the panel is actually showing, so show() can skip pages
        # that did not change. None until the first frame.
        self._shadow = None
        # Flush accounting, so a profiler can say whether the dirty-page test is
        # doing anything and what the I2C flush really costs.
        self.pages_total = 0
        self.show_calls = 0
        self.show_us_total = 0

        # Framebuffer: MONO_VLSB is the native SH1106 format
        self.buffer = bytearray(WIDTH * HEIGHT // 8)
        self.fb = framebuf.FrameBuffer(self.buffer, WIDTH, HEIGHT, framebuf.MONO_VLSB)

        self._init_display()

    def _write_cmd(self, *cmds):
        """Write one or more command bytes."""
        for cmd in cmds:
            self.i2c.writeto(self.addr, bytes([_CMD, cmd]))

    def _init_display(self):
        """Send the SH1106 initialization sequence."""
        self._write_cmd(0xAE)  # Display off
        self._write_cmd(0xD5, 0xF0)  # Clock divide (matches Arduino: sendF("ca", 0xD5, 0xF0))
        self._write_cmd(0xA8, 0x3F)  # Multiplex ratio (64-1)
        self._write_cmd(0xD3, 0x00)  # Display offset
        self._write_cmd(0x40)  # Start line 0
        self._write_cmd(0xAD, 0x8B)  # SH1106 DC-DC pump control (on)
        # (No "memory addressing mode" command: that is SSD1306. The SH1106 has
        # none, and sending it leaves the panel in an undefined state.)
        if self.rotate == 2:
            self._write_cmd(0xA1)  # Segment remap (for 180° rotation)
            self._write_cmd(0xC8)  # COM scan direction (for 180° rotation)
        else:
            self._write_cmd(0xA0)  # Segment normal
            self._write_cmd(0xC0)  # COM scan normal
        self._write_cmd(0xDA, 0x12)  # COM pins
        self._write_cmd(0x81, 0x80)  # Contrast
        self._write_cmd(0xD9, 0xF1)  # Pre-charge
        self._write_cmd(0xDB, 0x40)  # VCOMH
        self._write_cmd(0xA4)  # Entire display ON (resume from RAM)
        self._write_cmd(0xA6)  # Normal display (not inverted)
        self._write_cmd(0xAF)  # Display on

    def show(self, force=False):
        """Push the framebuffer to the display, page by page.

        A full 128x64 frame is 1024 bytes, ~23ms of I2C wire time at 400kHz -
        that alone caps the screen near 40fps however fast the UI is. Almost
        every frame differs in only a few pages (a knob value, one slider), so
        this keeps a shadow copy of what the panel is showing and sends only the
        pages that changed.

        Pages go out one at a time, each preceded by its own 0xB0|page. That is
        not an oversight: the SH1106 has no horizontal addressing mode, so a
        single 1024-byte stream cannot cross pages - it wraps within the row and
        overwrites page 0 (which is exactly how an earlier "one transaction for
        the whole frame" attempt garbled the screen).

        force=True repaints everything (after anything that could have left the
        panel's RAM out of step, e.g. a reset).
        """
        t0 = time.ticks_us()
        buf = self.buffer
        # Fast non-blocking Core-0 path: stage the 1024-byte framebuffer (~15 us
        # on Core 1) and let the Core-0 task diff dirty pages and push them over
        # I2C without stalling MicroPython, pot updates, or filter sweeps.
        if hasattr(tulip, "cynthia_display_flush") and hasattr(self.i2c, "_port"):
            try:
                tulip.cynthia_display_flush(self.i2c._port, self.addr, buf, bool(force))
                self.show_calls += 1
                self.show_us_total += time.ticks_diff(time.ticks_us(), t0)
                return
            except OSError:
                return
        sh = self._shadow
        if force or sh is None:
            pages = range(8)                     # first frame: send everything
        else:
            pages = [p for p in range(8)
                     if buf[p * WIDTH:(p + 1) * WIDTH] != sh[p * WIDTH:(p + 1) * WIDTH]]
            if not pages:
                self.show_calls += 1
                self.show_us_total += time.ticks_diff(time.ticks_us(), t0)
                return
        # Always page by page: the SH1106 has no horizontal addressing mode, so
        # one 1024-byte stream cannot cross pages (it wraps inside the row and
        # overwrites page 0). The dirty-page test above is where the win is - a
        # knob turn touches one or two pages - and the extra command
        # transactions cost nothing measurable next to 128 bytes of data.
        try:
            for page in pages:
                self._write_cmd(
                    0xB0 | page,  # Set page address
                    0x00 | (_COL_OFFSET & 0x0F),  # Lower column address
                    0x10 | ((_COL_OFFSET >> 4) & 0x0F),  # Upper column address
                )
                o = page * WIDTH
                try:
                    self.i2c.writevto(self.addr, (b'\x40', memoryview(buf)[o:o + WIDTH]))
                except (AttributeError, TypeError):
                    self.i2c.writeto(self.addr, bytes([_DATA]) + buf[o:o + WIDTH])
        except OSError:
            # Transient I2C bus hiccup (e.g. contention with ADS1115 on I2C1):
            # leave _shadow stale so the next paint retries cleanly instead of
            # aborting the UI poll.
            return
        self.pages_total += len(pages)
        self.show_calls += 1
        self.show_us_total += time.ticks_diff(time.ticks_us(), t0)
        if sh is None:
            self._shadow = bytearray(buf)
        else:
            for page in pages:
                o = page * WIDTH
                sh[o:o + WIDTH] = buf[o:o + WIDTH]
    # --- framebuf passthrough methods ---

    def fill(self, col):
        self.fb.fill(col)

    def pixel(self, x, y, col=None):
        if col is None:
            return self.fb.pixel(x, y)
        self.fb.pixel(x, y, col)

    def hline(self, x, y, w, col):
        self.fb.hline(x, y, w, col)

    def vline(self, x, y, h, col):
        self.fb.vline(x, y, h, col)

    def line(self, x1, y1, x2, y2, col):
        self.fb.line(x1, y1, x2, y2, col)

    def rect(self, x, y, w, h, col):
        self.fb.rect(x, y, w, h, col)

    def fill_rect(self, x, y, w, h, col):
        self.fb.fill_rect(x, y, w, h, col)

    def text(self, string, x, y, col=1):
        self.fb.text(string, x, y, col)

    def scroll(self, dx, dy):
        self.fb.scroll(dx, dy)

    def clear(self):
        """Clear the display and push to hardware."""
        self.fill(0)
        self.show()

    # --- U8G2 Font Rendering ---

    def draw_str(self, font_idx, x, y, string, col=1):
        """Draw string with U8G2 font at baseline (x, y)."""
        if hasattr(tulip, "cynthia_draw_str"):
            return tulip.cynthia_draw_str(self.buffer, font_idx, x, y, str(string), col)
        self.text(str(string), x, max(0, y - 7), col)
        return len(str(string)) * 8

    def str_width(self, font_idx, string):
        """Return advance width in pixels for string using U8G2 font."""
        if hasattr(tulip, "cynthia_str_width"):
            return tulip.cynthia_str_width(font_idx, str(string))
        return len(str(string)) * 8

    def draw_header(self, octave=0, battery_v=None, inst_name="CYNTHIA",
                     joystick_xy=None):
        """Draw standard Cynthia status bar header:
        OCT:%+d on left, inst_name centered in resoledbold_tr, joystick pos or battery on right,
        divider line at y=10.
        If joystick_xy is given, display "J: X.XX Y.XX" instead of battery.
        """
        # Left: Octave. "+0" is noise; plain "0" at centre, signed otherwise.
        oct_str = "OCT:%+d" % octave if octave else "OCT:0"
        self.draw_str(FONT_5X7, 2, 7, oct_str, 1)

        # Center: Instrument Name. resoledbold_tr is ASCII-only (its glyph table
        # cannot be swapped for a Cyrillic one - no such face exists upstream),
        # so a Cyrillic name would render as nothing at all. Fall back to the
        # bold Cyrillic face for any non-ASCII text instead of showing a blank.
        name_str = str(inst_name)
        # The name shares the band with the octave (x=2..~42) and the battery
        # (x=100..126); fitting it to 124px let a long name run straight through
        # both. Budget the middle 54px and ellipsise instead.
        NAME_W = 54
        if i18n.is_cyrillic(name_str):
            name_str = self.fit_text(FONT_6X13B, name_str, NAME_W)
            name_font = FONT_6X13B
        else:
            name_str = self.fit_text(FONT_RESOLEDBOLD, name_str, NAME_W)
            name_font = FONT_RESOLEDBOLD
        text_w = self.str_width(name_font, name_str)
        start_x = max(0, (WIDTH - text_w) // 2)
        self.draw_str(name_font, start_x, 7, name_str, 1)

        # Right: joystick position (temp) or battery
        if joystick_xy is not None:
            jx, jy = joystick_xy
            joy_str = "J:%.2f" % (jy)
            # Show Y prominently, X as smaller
            self.draw_str(FONT_5X7, 100, 7, joy_str, 1)
        else:
            if battery_v is None:
                if hasattr(tulip, "cynthia_battery_voltage"):
                    battery_v = tulip.cynthia_battery_voltage()
                else:
                    battery_v = 4.12
            batt_str = "%.2fV" % battery_v
            self.draw_str(FONT_5X7, 100, 7, batt_str, 1)

        # Horizontal divider line at y=10
        self.hline(0, 10, WIDTH, 1)

    def draw_app_bar(self, label, selected=False):
        """Full-width Settings bar under the instrument grid.

        Settings is a peer of the instruments, so it has to LOOK selectable: a
        bordered box spanning the panel, using the same face as the instrument
        cells, inverted when the cursor is on it.
        """
        y = 53
        h = 11
        if selected:
            self.fill_rect(0, y, WIDTH, h, 1)
            col = 0
        else:
            self.rect(0, y, WIDTH, h, 1)
            col = 1
        font = self._grid_font(label, WIDTH - 6)
        txt = self.fit_text(font, label, WIDTH - 6)
        w = self.str_width(font, txt)
        # Measured glyph extents: tenthinnerguys spans baseline-9..baseline-1,
        # 4x6 spans baseline-5..baseline-1. Baseline y+h-1 therefore puts the
        # tenthinnerguys label at 54..62 inside an 11px band bordered at 53 and
        # 63 — one clear pixel above and below.
        self.draw_str(font, max(0, (WIDTH - w) // 2), y + h - 1, txt, col)

    def fit_text(self, font, text, max_w, ellipsis="~"):
        """Trim `text` to fit `max_w` px, marking the cut with one character.

        A single '~' rather than '..': the grid font (tenthinnerguys) is wide
        enough that two extra glyphs cost ~12px, which is a whole character out
        of the ~6 that fit a 42px cell. One marker buys back a letter and reads
        the same to a user ("a name was shortened").
        """
        if not text:
            return ""
        if self.str_width(font, text) <= max_w:
            return text
        lo = 0
        for n in range(len(text) - 1, 0, -1):
            if self.str_width(font, text[:n] + ellipsis) <= max_w:
                lo = n
                break
        return (text[:lo] + ellipsis) if lo else ""

    def _grid_font(self, text, max_w):
        """Largest font that can render `text` within `max_w`.

        FONT_TENTHINNERGUYS is ~10px tall (the original C++ grid face) and is
        the right choice for short names like "juno"/"DX7"; it is wide and has
        no Cyrillic, so fall back to FONT_4X6 (smaller, but fits more and
        carries Cyrillic) when the text is Cyrillic or does not fit.
        """
        if not i18n.is_cyrillic(text) and \
                self.str_width(FONT_TENTHINNERGUYS, text) <= max_w:
            return FONT_TENTHINNERGUYS
        return FONT_4X6

    def draw_instrument_grid(self, instruments, cursor_row=0, cursor_col=0,
                             rows=2, cols=3):
        """Draw the 2x3 app grid (instruments) above the Settings bar.

        Cells are 42x21 from MENU_Y=12, leaving the bottom band (y=55..63) for
        draw_app_bar(). The active cell is drawn inverted.
        """
        cell_w = 42
        cell_h = 20
        menu_y = 12

        for row in range(rows):
            for col in range(cols):
                idx = row * cols + col
                x = col * cell_w
                y = menu_y + row * cell_h
                is_cursor = (row == cursor_row and col == cursor_col)

                name = instruments[idx] if idx < len(instruments) else ""
                if isinstance(name, tuple):
                    label, slug = name
                    # Friendly label when it fits, else the compact slug.
                    font = self._grid_font(label, cell_w - 4)
                    if self.str_width(font, label) <= cell_w - 4:
                        name = label
                    else:
                        font = self._grid_font(slug, cell_w - 4)
                        name = slug
                else:
                    font = self._grid_font(name, cell_w - 4)

                name = self.fit_text(font, name, cell_w - 4)
                text_w = self.str_width(font, name)
                text_x = x + (cell_w - text_w) // 2
                # Baselines chosen from measured glyph extents so each face is
                # centred in a 20px cell: tenthinnerguys occupies
                # baseline-9..baseline-1, 4x6 baseline-5..baseline-1.
                text_y = y + (14 if font == FONT_TENTHINNERGUYS else 12)

                if is_cursor:
                    self.fill_rect(x + 1, y + 1, cell_w - 2, cell_h - 2, 1)
                    self.draw_str(font, text_x, text_y, name, 0)
                else:
                    self.rect(x, y, cell_w, cell_h, 1)
                    self.draw_str(font, text_x, text_y, name, 1)
