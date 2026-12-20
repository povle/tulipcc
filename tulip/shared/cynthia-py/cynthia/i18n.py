# cynthia/i18n.py
# UI string table for CYNTHIA's on-screen interface.
#
# Only *chrome* is translated: headers, menu titles, buttons, settings labels
# and the knob parameter names. Instrument names (from meta.json) and patch
# names (user-typed) are NEVER translated — they are content, and a Russian
# user who names a patch "Bass" should still see "Bass".
#
# Cyrillic rendering: the U8G2 fonts shipped in cynthia_fonts.h are ASCII-only
# (_tr = "transparent, restricted"), so a Cyrillic string would draw as two
# garbage glyphs per character. cynthia_fonts_cyr.h supplies the same faces
# with Cyrillic coverage; cynthia_ui_draw_str decodes UTF-8 and picks the
# Cyrillic variant when a non-ASCII codepoint appears.
#
# Keep every Russian string SHORT: the OLED is 128px wide and the widest font
# used for labels (FONT_5X7) fits ~21 characters. Where a literal translation
# would overflow, the table carries the abbreviation a Russian speaker would
# actually expect on a synth display.

import json

SETTINGS_PATH = "/user/settings.json"

# Available locales. The first entry is the fallback.
LOCALES = ("en", "ru")
DEFAULT_LOCALE = "en"

# English is the key language: every string used by the UI must appear here so
# a missing translation is a visible fallback (the English text) rather than a
# KeyError or an empty label.
_EN = {
    "local_control": "Local Control",
    "knob_cc": "Knob CC 16-31",
    "quick": "MENU",
    "open_hint": "Click stick for menu",
    "save_hint": "Click:Confirm  Prev:Cancel",
    "seq_keys": "Play keys to add",
    "loop_resume": "Click:REC Next:Play  Prev:Back",
    "tools": ("Steps", "Looper", "Sounds", "Patches", "Edit", "Save", "Knobs", "Settings"),
    "quick_hint": "K1:Move  Click:Open  Prev:Back",
    "quick_start": "Click:Open Next:Play Prev:Back",
    "quick_stop": "Click:Open Next:Stop Prev:Back",
    "page_hint": "K16:Move  Next:Page  Prev:Back",
    "edit_hint": "L/R:Edit  K16:Move  Prev:Back",
    "patch_hint": "Oct:Page  Next:Bank  Prev:Back",
    "no_patches": "No saved patches",
    "map_hint": "K1:Knob  K2:Assign  Prev:Done",
    "browser_hint": "K1:Move  Click:Load  Prev:Back",
    "clear_steps": "Clear all steps?",
    "clear_track": "Clear track %d?",
    "confirm_clear": "Click:Clear   Prev:Cancel",
    "seq_start": "Click:Play",
    "seq_stop": "Click:Stop",
    "seq_edit": "Oct:Adjust  Prev:Back",
    "sm_record": "Hold NEXT to record",
    "sm_release": "Release, then play the keys",
    "sm_trim": "Trim",
    "sm_loop": "Loop",
    "sm_length": "Max record",
    "sm_root": "Root",
    "sm_no_mic": "No microphone",
    "sm_init": "Mic init failed",
    "sm_short": "Too short",
    "load_failed": "Load failed",
    # --- header / status ---
    "oct": "OCT",                    # OCT:+1
    # --- instrument grid ---
    "instruments": "INSTRUMENTS",
    "instruments_menu": "CYNTHIA instruments:",
    "settings": "SETTINGS",
    "empty": "Empty",
    # --- save-patch menu ---
    "save_patch": "SAVE PATCH",
    "save": "Save",
    "cancel": "Cancel",
    "patch_name": "Name",
    # --- patch list ---
    "user": "User",
    "default": "Factory",
    # --- knob parameter names (§standard pot mapping) ---
    "custom1": "Custom 1", "custom2": "Custom 2",
    "custom3": "Custom 3", "custom4": "Custom 4",
    "rate": "Rate",
    "depth": "Depth",
    "target": "Target",
    "cutoff": "Cutoff",
    "resonance": "Resonance",
    "attack": "Attack",
    "decay": "Decay",
    "sustain": "Sustain",
    "release": "Release",
    "delay": "Delay",
    "delay_t": "Delay T",
    "glide": "Glide",
    # --- settings menu ---
    "settings_title": "SETTINGS",
    "language": "Language",
    "midi_channel": "MIDI Ch",
    "velocity": "Velocity",
    "octave": "Octave",
    "ble_midi": "BLE MIDI",
    "ble_name": "BLE Name",
    "ble_on": "On",
    "ble_off": "Off",
    "back": "Back",
    "apply_reboot": "Reboot to apply",
    "ble_status": "BLE Status",
    "connected": "Connected",
    "advertising": "Ready",
    "ble_error": "Error",
    # --- misc / diagnostics ---
    "loading": "Loading",
    "ready": "ready",
    "none": "---",
    "no_instrument": "No instrument",
    "calibrate": "CALIBRATE",
    "oct_limit": "OCT LIMIT",
    "saved": "SAVED",
    "ble_connected": "BLE connected",
    "low_battery": "LOW BAT",
    "pots": "Pots",
    "pot_debug": "Pot Scope",
    "menu_style": "Menu View",
    "instrument_settings": "INSTRUMENT",
    "knob_map": "Knob Map",
    "patch": "Patch",
    "cannot_save": "Cannot save",
    "view_grid": "Grid",
    "view_list": "List",
    "move_to_capture": "turn knob",
    "cal_hold_still": "Keep stick still",
    "cal_start_hint": "Starting...",
    "cal_sweep": "Move stick full range",
    "cal_test": "Test - move stick",
    "cal_failed": "No stick data",
    "cal_retry": "Try again",
    "cal_save_failed": "Save failed",
    "cancel_prompt": "cancel",
    "loading_prompt": "Loading",
    "sequencer": "SEQUENCER",
    "seq_rest": "rest",
    "seq_clear_hint": "NEXT:clr",
    "seq_cleared": "CLEARED",
    "looper": "MIDI LOOPER",
    "loop_stop": "STOP",
    "loop_play": "PLAY",
    "loop_arm": "ARM",
    "loop_rec": "REC",
    "loop_hint": "Click:REC  K7:Patch  Prev:Back",
    "loop_play_hint": "Click:REC  Next:Stop  K7:Patch",
    "loop_dub": "Click:Dub  L/R:Mute  Prev:Back",
    "loop_wait": "Play a key / click to cancel",
    "loop_take": "Click or Next: close loop",
    "loop_layer": "Click or Next: end take",
    "loop_limit": "Full! Click to finish",
    "loop_full": "Track full",
    "loop_no_sound": "No synth available",
    "loop_speed": "K5 Speed",
    "loop_shift": "K6 Transpose",
    "loop_patch": "K7 Patch",
    "loop_mix": "Level",
    "loop_undo": "Take undone",
    "loop_no_undo": "Nothing to undo",
}

_RU = {
    "local_control": "Локал. игра",
    "knob_cc": "Ручки CC 16-31",
    "quick": "МЕНЮ",
    "open_hint": "Нажмите стик для входа в меню",
    "save_hint": "Клик:Записать  Наз:Отмена",
    "seq_keys": "Играйте ноты",
    "loop_resume": "Клик:ЗАП  Дал:Пуск  Наз:Выход",
    "tools": ("Шаги", "Лупер", "Звуки", "Патчи", "Правка", "Сохранить", "Ручки", "Настройки"),
    "quick_hint": "К1:Выбор Клик:Вход Наз:Выход",
    "quick_start": "Клик:Вход Дал:Пуск Наз:Выход",
    "quick_stop": "Клик:Вход Дал:Стоп Наз:Выход",
    "page_hint": "К16:Выбор Дал:Лист Наз:Выход",
    "edit_hint": "Л/П:Знач. К16:Выбор Наз:Выход",
    "patch_hint": "Окт:Лист  Дал:Банк  Наз:Выход",
    "no_patches": "Нет сохранённых патчей",
    "map_hint": "К1:Ручка К2:Параметр Наз:Готово",
    "browser_hint": "К1:Выбор Клик:Загруз. Наз:Выход",
    "clear_steps": "Стереть все шаги?",
    "clear_track": "Стереть трек %d?",
    "confirm_clear": "Клик:Стереть   Наз:Отмена",
    "seq_start": "Клик:Пуск",
    "seq_stop": "Клик:Стоп",
    "seq_edit": "Окт:Изменить  Наз:Выход",
    "sm_record": "Держите ДАЛ для записи",
    "sm_release": "Отпустите и играйте на клавишах",
    "sm_trim": "Обрезка",
    "sm_loop": "Цикл",
    "sm_length": "Время записи",
    "sm_root": "Осн. нота",
    "sm_no_mic": "Нет микрофона",
    "sm_init": "Ошибка микрофона",
    "sm_short": "Слишком коротко",
    "load_failed": "Ошибка загрузки",
    # --- header / status ---
    "oct": "ОКТ",
    # --- instrument grid ---
    "instruments": "ИНСТРУМЕНТЫ",
    "instruments_menu": "CYNTHIA — инструменты:",
    "settings": "НАСТРОЙКИ",
    "empty": "Пусто",
    # --- save-patch menu ---
    "save_patch": "СОХРАНИТЬ ПАТЧ",
    "save": "Сохр.",
    "cancel": "Отмена",
    "patch_name": "Имя",
    # --- patch list ---
    "user": "Свои",
    "default": "Завод",
    # --- knob parameter names ---
    "custom1": "Парам. 1", "custom2": "Парам. 2",
    "custom3": "Парам. 3", "custom4": "Парам. 4",
    "rate": "Скорость",
    "depth": "Глубина",
    "target": "Цель",
    "cutoff": "Срез",
    "resonance": "Резонанс",
    "attack": "Атака",
    "decay": "Спад",
    "sustain": "Сустейн",
    "release": "Релиз",
    "delay": "Дилей",
    "delay_t": "Время дил.",
    "glide": "Глайд",
    # --- settings menu ---
    "settings_title": "НАСТРОЙКИ",
    "language": "Язык",
    "midi_channel": "MIDI кан.",
    "velocity": "Сила нот",
    "octave": "Октава",
    "ble_midi": "BLE MIDI",
    "ble_name": "Имя BLE",
    "ble_on": "Вкл",
    "ble_off": "Выкл",
    "back": "Назад",
    "apply_reboot": "Нужен рестарт",
    "ble_status": "Статус BLE",
    "connected": "Подкл.",
    "advertising": "Ждёт",
    "ble_error": "Ошибка",
    # --- misc / diagnostics ---
    "loading": "Загрузка",
    "ready": "готов",
    "none": "---",
    "no_instrument": "Нет инструмента",
    "calibrate": "КАЛИБРОВКА",
    "oct_limit": "ПРЕДЕЛ ОКТАВЫ",
    "saved": "СОХРАНЕНО",
    "ble_connected": "BLE подключён",
    "low_battery": "РАЗРЯЖЕНО",
    "pots": "Ручки",
    "pot_debug": "Тест ручек",
    "menu_style": "Меню",
    "instrument_settings": "ИНСТРУМЕНТ",
    "knob_map": "Назн. ручек",
    "patch": "Патч",
    "cannot_save": "Не сохранить",
    "view_grid": "Сетка",
    "view_list": "Список",
    "move_to_capture": "поверните",
    "cal_hold_still": "Не трогайте стик",
    "cal_start_hint": "Запуск...",
    "cal_sweep": "Крутите стик по кругу",
    "cal_test": "Проверка стика",
    "cal_failed": "Нет сигнала",
    "cal_retry": "Повторите",
    "cal_save_failed": "Ошибка записи",
    "cancel_prompt": "отмена",
    "loading_prompt": "Загрузка",
    "sequencer": "СЕКВЕНСОР",
    "seq_rest": "пауза",
    "seq_clear_hint": "ДАЛ:очист",
    "seq_cleared": "ОЧИЩЕНО",
    "looper": "MIDI ЛУПЕР",
    "loop_stop": "СТОП",
    "loop_play": "ИГРА",
    "loop_arm": "ЖДУ",
    "loop_rec": "ЗАП",
    "loop_hint": "Клик:ЗАП  К7:Тембр  Наз:Выход",
    "loop_play_hint": "Клик:ЗАП  Дал:Стоп  К7:Тембр",
    "loop_dub": "Клик:Дубль Л/П:Звук Наз:Выход",
    "loop_wait": "Сыграйте / клик для отмены",
    "loop_take": "Клик или Дал: замкнуть цикл",
    "loop_layer": "Клик или Дал: конец дубля",
    "loop_limit": "Заполнен! Клик: конец",
    "loop_full": "Трек заполнен",
    "loop_no_sound": "Нет синтезатора",
    "loop_speed": "К5 Скорость",
    "loop_shift": "К6 Транспозиция",
    "loop_patch": "К7 Тембр",
    "loop_mix": "Уровень",
    "loop_undo": "Дубль отменён",
    "loop_no_undo": "Нет дубля для отмены",
}

_TABLES = {"en": _EN, "ru": _RU}

_locale = DEFAULT_LOCALE


def _load_locale():
    """Read the persisted locale from settings.json (best effort)."""
    global _locale
    try:
        with open(SETTINGS_PATH) as f:
            loc = json.load(f).get("locale")
    except (OSError, ValueError):
        return
    if loc in LOCALES:
        _locale = loc


def locale(code=None):
    """Get or set the active locale. Setting persists it to settings.json.

    Returns the active code. An unknown code is ignored (stays as-is) rather
    than raising: this runs from the settings menu, where a bad value should
    never take the UI down.
    """
    global _locale
    if code is not None:
        if code not in LOCALES:
            return _locale
        if code != _locale:
            _locale = code
            _persist(code)
    return _locale


def _persist(code):
    """Write just the locale field, preserving everything else in settings.json."""
    data = {}
    try:
        with open(SETTINGS_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        pass
    data["locale"] = code
    try:
        with open(SETTINGS_PATH, "w") as f:
            json.dump(data, f)
    except OSError:
        pass


def t(key):
    """Translate `key` into the active locale.

    Falls back to English, then to the key itself, so a typo shows up on screen
    as the offending key rather than as nothing at all.
    """
    table = _TABLES.get(_locale)
    if table is not None and key in table:
        return table[key]
    if key in _EN:
        return _EN[key]
    return key


def is_cyrillic(text):
    """True if `text` contains a non-ASCII character (i.e. needs a Cyrillic font)."""
    for ch in text:
        if ord(ch) > 127:
            return True
    return False


# Load the persisted choice at import time: the boot path builds the UI
# immediately, so the locale must already be correct when t() is first called.
_load_locale()
