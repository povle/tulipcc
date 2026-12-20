# cynthia/midi.py
# The central MIDI event bus for internal controls (§6).
#
# The keyboard and joystick-in-play-mode are exposed to AMY as MIDI SOURCES:
# their events are translated into raw MIDI bytes and injected via
# tulip.midi_local(), which feeds convert_midi_bytes_to_messages() — the
# exact same parser path as external USB/UART MIDI. Internal and external
# MIDI are indistinguishable downstream, so every amyworld sketch works
# with the keyboard automatically.
#
# Conventions (AMYboard): channel 0 (MIDI ch 1) = main/lead voice,
# channel 9 = drums. Keyboard defaults to channel 0, configurable.
#
# §16: because everything rides this one path, future BLE/USB-controller
# modes can forward internal MIDI out by tapping inject().

import tulip

# Pre-allocated 3-byte buffer: zero allocation in the hot path (§8 T1).
_buf = bytearray(3)
# Last-emitted message tuple, so repeated identical sends (the joystick path
# runs ~96Hz) allocate nothing at all. tulip.midi_local() only accepts bytes
# (upstream API), so we snapshot lazily and cache on change.
_last_msg = None
_last_bytes = None
# Per-controller dedupe for joystick pitch bend and CC1: previously a single
# _last_msg variable was shared between pitch_bend() and cc(1), so alternating
# calls every poll defeated dedupe and sent 192 redundant MIDI messages/sec!
_last_pb = None
_last_cc = {}
# Keyboard defaults (§6)
# Optional taps that observe every message this bus emits (§16). Used by
# ble_midi to mirror internal controls to a host. A list rather than a single
# slot so a future USB-controller mode can listen too.
_forwarders = []

_local = True
knob_cc = False
_knob_values = [-1] * 16


def configure_controller(local, knobs):
    global _local, knob_cc
    _local = bool(local)
    knob_cc = bool(knobs)
    tulip.cynthia_keyboard(_channel, _velocity, _local)
    for i in range(16):
        _knob_values[i] = -1


def knob(index, position):
    value = int(position * 127 + 0.5)
    if _knob_values[index] == value:
        return
    _knob_values[index] = value
    status = 0xb0 | _channel
    tulip.cynthia_usb_midi(status, 16 + index, value)
    if _forwarders:
        _forward((status, 16 + index, value))


def _forward(msg):
    for fn in _forwarders:
        try:
            fn(msg)
        except Exception:
            # An optional radio forwarder must never stop the input poll.
            pass


def _joystick():
    # Only physical controls go to USB. Never retransmit incoming BLE/USB
    # packets, sequencer playback or synth-generated controller messages.
    tulip.cynthia_usb_midi(_buf[0], _buf[1], _buf[2])
    if _local:
        # The lead synth stays on channel 1 regardless of the DAW channel.
        tulip.midi_local(bytes((_buf[0] & 0xf0, _buf[1], _buf[2])))
    if _forwarders:
        _forward(tuple(_buf))


_channel = 0        # MIDI channel index (0 = ch 1)
_velocity = 100     # fixed note-on velocity (no velocity sensing)
_base_note = 48     # C3; 28 keys -> notes 48..75
_octave_shift = 0   # firmware note offset, clamped (-4..+4 octaves)
# Map physical key -> (channel, midi_note) latched at note_on so note_off
# always releases the exact (channel, note) that was started even if
# octave_shift, base_note, or channel changed while the key was held.
_active_notes = {}


def channel(ch=None):
    """Get/set the MIDI channel index (0..15) internal controls send on."""
    global _channel
    if ch is not None:
        _channel = ch & 0x0F
    return _channel


def velocity(v=None):
    global _velocity
    if v is not None:
        _velocity = max(1, min(127, v))
    return _velocity


def base_note(n=None):
    global _base_note
    if n is not None:
        _base_note = max(0, min(127, n))
    return _base_note


def octave_shift(o=None):
    global _octave_shift
    if hasattr(tulip, "cynthia_octave_shift"):
        if o is not None:
            _octave_shift = tulip.cynthia_octave_shift(max(-4, min(4, o)))
        else:
            _octave_shift = tulip.cynthia_octave_shift()
        return _octave_shift
    if o is not None:
        _octave_shift = max(-4, min(4, o))
    return _octave_shift


def add_forwarder(fn):
    """Register fn(message_tuple) to observe every emitted message."""
    if fn not in _forwarders:
        _forwarders.append(fn)


def remove_forwarder(fn):
    """Undo add_forwarder(fn). Safe if it was never added."""
    try:
        _forwarders.remove(fn)
    except ValueError:
        pass


def inject(data=None, n=None, dedupe=False):
    """Inject the message in _buf (when data is None) or `data`.

    `dedupe=True` skips sending when the message is identical to the previous
    sent message (continuous controllers). Note/panic messages pass
    `dedupe=False` so repeated note-ons, note-offs, or all-notes-off are never
    silently dropped.
    """
    global _last_msg, _last_bytes
    if data is None:
        msg = (_buf[0], _buf[1], _buf[2]) if n is None else tuple(_buf[:n])
        if dedupe and msg == _last_msg:
            return
        _last_msg = msg
        _last_bytes = bytes(msg)
        tulip.midi_local(_last_bytes)
        # Forward AFTER local send so a slow/absent BLE link cannot delay the
        # synth, and only for messages that actually changed (when deduped).
        if _forwarders:
            _forward(msg)
    else:
        tulip.midi_local(data)
        if _forwarders:
            _t = tuple(data[:3]) if len(data) >= 3 else tuple(data)
            _forward(_t)

def note_on(key, vel=None, ch=None):
    """Key index (0-based from the keyboard's lowest key) -> MIDI note-on."""
    if vel is None:
        vel = _velocity
    if ch is None:
        ch = _channel
    ch = ch & 0x0F
    # If this key was somehow already active (e.g. missed note_off), release
    # its previous latched note first so no voice gets stranded.
    prev = _active_notes.pop(key, None)
    if prev is not None:
        _buf[0] = 0x80 | prev[0]
        _buf[1] = prev[1]
        _buf[2] = 0
        inject()
    note = _base_note + key + 12 * _octave_shift
    if note < 0:
        note = 0
    elif note > 127:
        note = 127
    _active_notes[key] = (ch, note)
    _buf[0] = 0x90 | ch
    _buf[1] = note
    _buf[2] = vel & 0x7F
    inject()


def note_off(key, ch=None):
    """Release the exact (channel, note) latched when `key` was pressed."""
    latched = _active_notes.pop(key, None)
    if latched is not None:
        ch, note = latched
        # If another held key is sounding the same (ch, note) (e.g. after an
        # octave switch), wait for the last key holding it to release.
        for other in _active_notes.values():
            if other == latched:
                return
    else:
        if ch is None:
            ch = _channel
        ch = ch & 0x0F
        note = _base_note + key + 12 * _octave_shift
        if note < 0:
            note = 0
        elif note > 127:
            note = 127
    _buf[0] = 0x80 | ch
    _buf[1] = note
    _buf[2] = 0
    inject()


def all_notes_off(ch=None):
    """Panic: release any latched keys and send CC123 all-notes-off."""
    if ch is None:
        ch = _channel
    ch = ch & 0x0F
    if _active_notes:
        for k in list(_active_notes.keys()):
            if _active_notes[k][0] == ch:
                _active_notes.pop(k, None)
    _buf[0] = 0xB0 | ch
    _buf[1] = 123
    _buf[2] = 0
    inject()


def pitch_bend(value, ch=None):
    """value -1.0..1.0 -> 14-bit pitch bend (0xE0), center = 0x2000."""
    global _last_pb
    if ch is None:
        ch = _channel
    # +0.5 rounds instead of truncating: truncation put the neutral stick at
    # 8191 (0x7F 0x3F) instead of the true 14-bit center 8192 (0x00 0x40), i.e.
    # a permanent 1-LSB detune with the stick at rest.
    v = int((max(-1.0, min(1.0, value)) + 1.0) * 8191.5 + 0.5)
    if v > 16383:
        v = 16383
    key = ((ch & 0x0F) << 14) | v
    if key == _last_pb:
        return
    _last_pb = key
    _buf[0] = 0xE0 | (ch & 0x0F)
    _buf[1] = v & 0x7F
    _buf[2] = (v >> 7) & 0x7F
    _joystick()


def cc(controller, value, ch=None):
    """Send a Control Change (joystick Y -> CC1 modulation, etc.)."""
    if ch is None:
        ch = _channel
    c = controller & 0x7F
    v = max(0, min(127, int(value)))
    k = ((ch & 0x0F) << 7) | c
    if _last_cc.get(k) == v:
        return
    _last_cc[k] = v
    _buf[0] = 0xB0 | (ch & 0x0F)
    _buf[1] = c
    _buf[2] = v
    if c == 1:
        _joystick()
    else:
        inject()

def program_change(program, ch=None):
    """Patch navigation rides MIDI too (§12): emit Program Change so it goes
    through AMY's bank-aware PC handler, same as an external controller."""
    if ch is None:
        ch = _channel
    _buf[0] = 0xC0 | (ch & 0x0F)
    _buf[1] = program & 0x7F
    _buf[2] = 0
    inject(n=2)