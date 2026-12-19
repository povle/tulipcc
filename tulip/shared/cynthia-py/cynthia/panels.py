# Full-screen menus on the 128x64 OLED. Baselines are shared by both locales.
from .display import FONT_5X7 as FONT, FONT_4X6 as SMALL
from .i18n import t

ROWS = 5


def title(d, name, detail=''):
    d.fill_rect(0, 0, 128, 10, 1)
    w = 0
    if detail:
        w = d.str_width(FONT, detail)
        d.draw_str(FONT, 125 - w, 8, detail, 0)
    d.draw_str(FONT, 3, 8, d.fit_text(FONT, name, 119 - w), 0)


def hint(d, text):
    d.draw_str(SMALL, 2, 63, d.fit_text(SMALL, text, 124), 1)


def page(d, name, top, total):
    count = (total + ROWS - 1) // ROWS
    detail = '%d/%d' % (top // ROWS + 1, count) if count > 1 else ''
    title(d, name, detail)
    hint(d, t('page_hint' if count > 1 else 'edit_hint'))


def scroll(d, top, total):
    if total > ROWS:
        size = max(3, ROWS * 44 // total)
        pos = top * (44 - size) // (total - ROWS)
        d.vline(127, 11, 44, 1)
        d.fill_rect(125, 11 + pos, 3, size, 1)


def row(d, i, selected, label, value='', number=''):
    y = 11 + i * 9
    ink = 0 if selected else 1
    if selected:
        d.fill_rect(0, y, 123, 9, 1)
    x = 2
    if number:
        w = max(9, d.str_width(SMALL, number) + 4)
        d.fill_rect(x, y + 1, w, 7, ink)
        d.draw_str(SMALL, x + 2, y + 7, number, 1 - ink)
        x += w + 3
    end = 121
    if value:
        value = d.fit_text(FONT, value, 78 if number else 60)
        vx = end - d.str_width(FONT, value)
        d.draw_str(FONT, vx, y + 7, value, ink)
        end = vx - 5
    d.draw_str(FONT, x, y + 7, d.fit_text(FONT, label, end - x), ink)


# Seven rows of seven pixels. The transport icons turn into play arrows while
# running; the rest stay in the same place across instruments and languages.
_ICONS = (
    b'\x00\x6c\x6c\x00\x1b\x1b\x00',  # steps
    b'\x1c\x23\x47\x40\x41\x22\x1c',  # loop
    b'\x7f\x55\x55\x55\x41\x49\x7f',  # keyboard
    b'\x7f\x00\x7f\x41\x5d\x41\x7f',  # bank
    b'\x10\x7f\x10\x02\x7f\x02\x00',  # sliders
    b'\x7e\x52\x53\x41\x5d\x55\x7f',  # save
    b'\x1c\x2a\x49\x41\x41\x22\x1c',  # knob
    b'\x08\x36\x22\x49\x22\x36\x08',  # settings
)
_PLAY = b'\x40\x60\x78\x7e\x78\x60\x40'


def launcher(d, instrument, cursor, enabled, steps, loop, has_take):
    title(d, t('quick'), d.fit_text(FONT, instrument, 65))
    for i, icon in enumerate(_ICONS):
        x = (i & 1) * 65
        y = 12 + (i // 2) * 11
        ink = 0 if i == cursor else 1
        if not ink:
            d.fill_rect(x, y, 63, 10, 1)
        if (i == 0 and steps) or (i == 1 and loop):
            icon = _PLAY
        if not enabled & (1 << i):
            d.hline(x + 3, y + 5, 6, ink)
            continue
        for r in range(7):
            bits = icon[r]
            for col in range(7):
                if bits & (64 >> col):
                    d.pixel(x + 2 + col, y + r + 1, ink)
        d.draw_str(FONT, x + 12, y + 8, t('tools')[i], ink)
    if cursor == 0 or (cursor == 1 and has_take):
        running = steps if cursor == 0 else loop
        hint(d, t('quick_stop' if running else 'quick_start'))
    else:
        hint(d, t('quick_hint'))
