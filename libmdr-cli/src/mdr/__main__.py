#!/usr/bin/env python3
"""
usage:
    mdr [option=value ...] <context> [show]
    mdr [option=value ...] <context> [set] key=value [key=value ...]
    mdr [option=value ...] <context> <action>
    mdr <context> help

examples:
    mdr anc set mode=amb level=15 voice=on
    mdr anc mode=nc
    mdr device=XM6 eq preset=bright clearbass=3
    mdr playback volume+=2
    mdr playback toggle
    mdr json=on battery
    mdr connection priority=stability
    mdr safe
    mdr guidance state=on volume=10
    mdr controls left=volume
    mdr paired target=Phone action=playback
    mdr general index=0 value=on
    mdr power autopause=on gesture=on
    mdr interval=5 watch

fuzzy matching is also supported, with prefix matching unique ones, the above is equivalent to:
    mdr a set m=amb l=15 v=on
    mdr a m=nc
    mdr d=XM6 e p=b c=3
    mdr pl v+=2
    mdr pl t
    mdr j=on b

use the verb 'help' to show usage, keys and examples for a context:
    mdr playback help
    ...
"""

from __future__ import annotations

import dataclasses
import difflib
import json
import math
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, Iterator, Literal, get_args, get_origin, get_type_hints

from libmdr import Headphones, MDRError
from libmdr import constants as C
from libmdr import result as R
from libmdr_bt import create_connection

CURRENT, DESIRED = C.PROPERTY_CURRENT, C.PROPERTY_DESIRED
DISCOVERY = C.HEADPHONES_INIT_DISCOVERY
RO = "read-only"
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
KV_RE = re.compile(r"^(\w+)([+-]?=)(.*)$")


class UsageError(Exception):
    pass


class Unsupported(Exception):
    pass


def resolve(word: str, choices: list[str], what: str, see: str = "") -> str:
    """Match ``word`` exactly or by unique prefix; otherwise suggest close matches."""
    w = word.lower()
    if w in choices:
        return w
    hits = [c for c in choices if c.startswith(w)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        message = f"ambiguous {what} {word!r}, could be: {', '.join(hits)}"
    else:
        message = f"unknown {what} {word!r}"
        close = difflib.get_close_matches(w, choices, n=3, cutoff=0.6)
        if close:
            message += f"\n\ndid you mean {' or '.join(map(repr, close))}?"
    if see:
        message += f"\nsee '{see}'"
    raise UsageError(message)


# --------------------------------------------------------------------------- #
# Models. Field names are the keys accepted on the command line; Annotated
# notes show up in `mdr <context> help`.
# --------------------------------------------------------------------------- #


@dataclass
class Options:
    device: Annotated[str, "MAC address or part of the name; default $MDR_DEVICE"] = ""
    ble: Annotated[bool, "connect over BLE (Windows)"] = False
    protocol: Literal["auto", "v1", "v2"] = "auto"
    timeout: Annotated[float, "seconds per step"] = 10.0
    json: Annotated[bool, "JSON output"] = False
    verbose: Annotated[bool, "connection and init timings on stderr"] = False
    interval: Annotated[float, "watch refresh seconds; 0 = notifications only"] = 5.0


@dataclass
class Info:
    model: str
    series: str
    firmware: str
    protocol: str
    features: list[str]
    uid: str = ""
    color: int = 0
    codec: str = "unknown"


@dataclass
class Battery:
    main: int | None = None
    left: int | None = None
    right: int | None = None
    case: int | None = None
    charging: list[str] = field(default_factory=list)
    charging_states: dict[str, str] = field(default_factory=dict)
    thresholds: dict[str, int] = field(default_factory=dict)


@dataclass
class NoiseControl:
    mode: Literal["off", "nc", "amb", "wind"]
    level: Annotated[int, "ambient level; see level_range"]
    voice: Annotated[bool, "focus on voice"]
    adaptive: Annotated[bool, "adaptive ambient sound"]
    button: Literal["none", "nc_amb_off", "nc_amb", "nc_off", "amb_off"] = "none"
    sensitivity: Literal["low", "standard", "high"] = "standard"
    level_range: Annotated[dict[str, int], RO] = field(default_factory=dict)


@dataclass
class SpeakToChat:
    state: bool
    sensitivity: Literal["auto", "low", "high"] = "auto"
    timeout: Literal["short", "medium", "long", "manual"] = "medium"


@dataclass
class Equalizer:
    preset: Annotated[str, "name from 'presets'"]
    bands: Annotated[list[int], "5 bands: -10..10, 10 bands: -6..6"]
    clearbass: Annotated[int, "-10..10"]
    dsee: bool
    presets: Annotated[list[str], RO] = field(default_factory=list)
    available: Annotated[bool, RO] = True
    dsee_available: Annotated[bool, RO] = True
    dsee_type: Annotated[str, RO] = ""
    frequencies: Annotated[list[int | None], RO] = field(default_factory=list)
    band_range: Annotated[dict[str, int], RO] = field(default_factory=dict)
    clearbass_range: Annotated[dict[str, int], RO] = field(default_factory=dict)


@dataclass
class Playback:
    volume: Annotated[int, "see volume_range"]
    status: Annotated[str, RO] = ""
    title: Annotated[str, RO] = ""
    artist: Annotated[str, RO] = ""
    album: Annotated[str, RO] = ""
    genre: Annotated[str, RO] = ""
    volume_range: Annotated[dict[str, int], RO] = field(default_factory=dict)


@dataclass
class Power:
    autooff: Annotated[int, "minutes, 0 = never; see autooff_options"]
    wearing: Literal["disabled", "removed"] = "disabled"
    autopause: bool = False
    gesture: bool = False
    autooff_options: Annotated[list[int], RO] = field(default_factory=list)


@dataclass
class Listening:
    mode: Literal["standard", "background", "cinema", "voiceboost", "leakage"]
    room: Literal["unknown", "small", "medium", "large"]
    available: Annotated[bool, RO] = True
    blockers: Annotated[list[str], RO] = field(default_factory=list)
    modes: Annotated[list[str], RO] = field(default_factory=list)


@dataclass
class VoiceAssistant:
    assistant: Literal["none", "recognition", "google", "alexa", "xiaowei", "sony", "other"]
    available: Annotated[bool, RO] = False
    key: Annotated[str, RO] = ""
    options: Annotated[list[str], RO] = field(default_factory=list)
    unavailable: Annotated[list[str], RO] = field(default_factory=list)


@dataclass
class ConnectionMode:
    priority: Literal["quality", "stability"]


@dataclass
class SafeListening:
    preview: Annotated[bool, RO]
    db: Annotated[int | None, RO, "N/A until a reading is available"] = field(
        default=None, metadata={"nullable": True}
    )


@dataclass
class VoiceGuidance:
    state: bool
    volume: Annotated[int, "see volume_range"]
    volume_range: Annotated[dict[str, int], RO] = field(default_factory=dict)


@dataclass
class Wearing:
    status: str


@dataclass
class Pairing:
    state: bool


@dataclass
class PairedSources:
    target: Annotated[str, "paired source name or address; required for set"] = ""
    action: Annotated[Literal["connect", "disconnect", "playback", "unpair"],
                      "use action=... with target=...; default connect; playback selects the source"] = "connect"
    sources: Annotated[list[dict[str, Any]], RO] = field(default_factory=list)


@dataclass
class SourceSwitch:
    state: bool
    result: Annotated[str, RO] = ""


@dataclass
class Controls:
    left: Annotated[str, "action name from options"] = ""
    right: Annotated[str, "action name from options"] = ""
    custom: Annotated[str, "action name from options"] = ""
    c: Annotated[str, "action name from options"] = ""
    nc_amb: Annotated[str, "action name from options"] = ""
    nc_ambient: Annotated[str, "action name from options"] = ""
    options: Annotated[dict[str, list[str]], RO] = field(default_factory=dict)
    types: Annotated[dict[str, str], RO] = field(default_factory=dict)


@dataclass
class GeneralSettings:
    index: Annotated[int, "setting index from settings"] = 0
    value: Annotated[str, "on|off for booleans; option index or subject for lists"] = ""
    settings: Annotated[list[dict[str, Any]], RO] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# key=value <-> dataclass
# --------------------------------------------------------------------------- #


def unwrap(tp: Any) -> tuple[Any, list[str]]:
    if get_origin(tp) is Annotated:
        base, *notes = get_args(tp)
        return base, list(notes)
    return tp, []


def parse_value(tp: Any, text: str, key: str) -> Any:
    tp, _ = unwrap(tp)
    if get_origin(tp) is Literal:
        return resolve(text, list(get_args(tp)), f"{key} value")
    if get_origin(tp) is list:
        (item,) = get_args(tp)
        return [parse_value(item, t.strip(), key) for t in text.split(",") if t.strip()]
    if tp is bool:
        if text.lower() in ("on", "yes", "true", "1"):
            return True
        if text.lower() in ("off", "no", "false", "0"):
            return False
        raise UsageError(f"{key} must be on or off")
    try:
        return tp(text)
    except ValueError:
        raise UsageError(f"{key} expects {tp.__name__}, got {text!r}") from None


def apply(obj: Any, pairs: list[str]) -> Any:
    """Return a copy of ``obj`` with ``key=value`` pairs applied."""
    hints = get_type_hints(type(obj), include_extras=True)
    writable = [k for k, tp in hints.items() if RO not in unwrap(tp)[1]]
    changes: dict[str, Any] = {}
    for pair in pairs:
        m = KV_RE.match(pair)
        if not m:
            raise UsageError(f"expected key=value, got {pair!r}")
        key, op, text = m.group(1).lower(), m.group(2), m.group(3)
        if key in hints and key not in writable:
            raise UsageError(f"key {key!r} is read-only")
        key = resolve(key, writable, "key")
        base, _ = unwrap(hints[key])
        value = parse_value(base, text, key)
        if op != "=":
            if base not in (int, float):
                raise UsageError(f"{key}{op} only works on numbers")
            current = changes.get(key, getattr(obj, key))
            value = current + value if op == "+=" else current - value
        changes[key] = value
    return dataclasses.replace(obj, **changes)


def describe(tp: Any) -> tuple[str, str]:
    tp, notes = unwrap(tp)
    if get_origin(tp) is Literal:
        kind = "|".join(get_args(tp))
    elif tp is bool:
        kind = "on|off"
    elif get_origin(tp) is list:
        kind = f"{describe(get_args(tp)[0])[0]},..."
    elif get_origin(tp) is dict:
        kind = "object"
    elif get_origin(tp) is type(int | None):
        kind = "|".join(describe(arg)[0] if arg is not type(None) else "N/A" for arg in get_args(tp))
    else:
        kind = tp.__name__
    return kind, ", ".join(n for n in notes if n != RO)


def print_keys(model: type, writable_only: bool = True) -> None:
    hints = get_type_hints(model, include_extras=True)
    for f in dataclasses.fields(model):
        if writable_only and RO in unwrap(hints[f.name])[1]:
            continue
        kind, note = describe(hints[f.name])
        if RO in unwrap(hints[f.name])[1]:
            note = ", ".join(filter(None, (RO, note)))
        print(f"    {f.name + '=' + kind:<28} {note}".rstrip())


def fmt(value: Any) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, dict):
        return ", ".join(f"{k}={fmt(v)}" for k, v in value.items()) or "(none)"
    if isinstance(value, list):
        separator = "," if all(type(v) is int for v in value) else ", "
        return separator.join(map(fmt, value)) or "(none)"
    return str(value)


def is_structured(value: Any) -> bool:
    return bool(value) and (isinstance(value, dict) or
                            (isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value)))


def human_lines(value: Any, indent: int = 0) -> Iterator[str]:
    """Render mappings as indented fields and shallow record lists as tables."""
    pad = " " * indent
    if isinstance(value, dict) and value:
        for key, item in value.items():
            if is_structured(item):
                yield f"{pad}{key}:"
                yield from human_lines(item, indent + 2)
            else:
                yield f"{pad}{key}: {fmt(item)}"
    elif isinstance(value, list) and is_structured(value):
        if all(isinstance(row, dict) and all(not is_structured(cell) for cell in row.values()) for row in value):
            columns = list(dict.fromkeys(key for row in value for key in row))
            if columns:
                rows = [[str(key) for key in columns]]
                for row in value:
                    rows.append([fmt(row.get(key)).replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
                                 for key in columns])
                widths = [max(len(row[i]) for row in rows) for i in range(len(columns))]
                rows.insert(1, ["-" * width for width in widths])
                for row in rows:
                    yield pad + "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
                return
        for item in value:
            if is_structured(item):
                yield f"{pad}-"
                yield from human_lines(item, indent + 2)
            else:
                yield f"{pad}- {fmt(item)}"
    else:
        yield f"{pad}{fmt(value)}"


def emit_human(data: dict[str, Any], prefix: str = "") -> None:
    if prefix:
        pairs = " ".join(f"{k}={fmt(v)}" for k, v in data.items() if not is_structured(v))
        blocks = {k: v for k, v in data.items() if is_structured(v)}
        lines = [f"{prefix} {pairs}".rstrip()]
        if blocks:
            lines.extend(human_lines(blocks, indent=2))
    else:
        lines = list(human_lines(data)) if data else []
    if lines:
        print("\n".join(lines), flush=True)


def as_dict(obj: Any) -> dict[str, Any]:
    nullable = {f.name for f in dataclasses.fields(obj) if f.metadata.get("nullable")}
    return {k: v for k, v in dataclasses.asdict(obj).items() if k in nullable or (v is not None and v != "")}


def emit(obj: Any, opts: Options) -> None:
    data = as_dict(obj)
    if opts.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        emit_human(data)


# --------------------------------------------------------------------------- #
# Device access
# --------------------------------------------------------------------------- #


def flag(enabled: bool) -> int:
    return C.TRUE if enabled else C.FALSE


def require(hp: Headphones, *features: int) -> None:
    for f in features:
        if not hp.feature_available(f):
            raise Unsupported(f"device does not support {C.FEATURE_NAMES.get(f, f)}")


def enum_values(prefix: str, exclude: tuple[str, ...] = ()) -> dict[str, int]:
    """Use ABI identifiers, including newer values absent from display-name maps."""
    return {
        name[len(prefix):].lower(): value
        for name, value in vars(C).items()
        if name.startswith(prefix) and isinstance(value, int)
        and name[len(prefix):] != "UNKNOWN" and not name[len(prefix):].startswith(exclude)
    }


def enum_label(values: dict[str, int], ident: int) -> str:
    return next((name for name, value in values.items() if value == ident), "unknown")


def optional(read: Callable[[], Any], default: Any = None) -> Any:
    try:
        return read()
    except MDRError as exc:
        if exc.code not in (R.ERROR_NOT_FOUND, R.ERROR_NOT_SUPPORTED):
            raise
        return default


def read_range(hp: Headphones, prefix: str, index: int = 0) -> dict[str, int]:
    out = {}
    for name in ("MIN", "MAX", "STEP"):
        value = optional(lambda: hp.get_value(getattr(C, f"VALUE_{prefix}_{name}"), index))
        if value is not None:
            out[name.lower()] = int(value)
    return out


def check_range(hp: Headphones, prefix: str, value: int, index: int = 0) -> None:
    limits = read_range(hp, prefix, index)
    low, high, step = limits.get("min"), limits.get("max"), limits.get("step", 0)
    if (low is not None and value < low) or (high is not None and value > high):
        raise UsageError(f"{prefix.lower()} must be in {low}..{high}")
    if low is not None and step > 0 and (value - low) % step:
        raise UsageError(f"{prefix.lower()} must use steps of {step} from {low}")


def log(opts: Options, message: str) -> None:
    if opts.verbose:
        print(message, file=sys.stderr)


def find_device(pc, query: str) -> str:
    if MAC_RE.match(query):
        return query.replace("-", ":").upper()
    devices = pc.devices()
    q = query.lower()
    matches = [d for d in devices if d.name.lower() == q] or [d for d in devices if q in d.name.lower()]
    if len(matches) == 1:
        return matches[0].address
    if not matches:
        raise UsageError(f"no paired device matches {query!r}" if query else "no paired devices")
    listing = "\n".join(f"  {d.address}  {d.name}" for d in matches)
    raise UsageError(f"several devices match, pass device=...\n{listing}")


def open_link(pc, address: str, opts: Options) -> int:
    v2, v1 = (R.SERVICE_UUID_V2, C.PROTOCOL_V2), (R.SERVICE_UUID_V1, C.PROTOCOL_V1)
    services = [(R.SERVICE_UUID_BLE, C.PROTOCOL_V2)] if opts.ble else {
        "auto": [v2, v1], "v2": [v2], "v1": [v1]
    }[opts.protocol]
    errors = []
    for uuid, protocol in services:
        try:
            pc.connect(address, uuid)
            deadline = time.monotonic() + opts.timeout
            while (code := pc.poll(100)) != R.OK:
                if code not in (R.INPROGRESS, R.ERROR_TIMEOUT):
                    raise MDRError(code, pc.last_error() or None)
                if time.monotonic() > deadline:
                    raise MDRError(R.ERROR_TIMEOUT)
                if code == R.INPROGRESS:
                    time.sleep(0.01)
            return protocol
        except MDRError as e:
            errors.append(f"{C.PROTOCOL_NAMES[protocol]}: {e}")
            pc.disconnect()
    raise MDRError(R.ERROR_NO_CONNECTION, f"cannot connect to {address} ({'; '.join(errors)})")


def wait(hp: Headphones, target: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while (event := hp.poll()) != target:
        if event == C.EVENT_ALERT:
            print(f"device asks: {hp.get_text(C.TEXT_LAST_ALERT)}", file=sys.stderr)
        if time.monotonic() > deadline:
            raise MDRError(R.ERROR_TIMEOUT, f"timed out waiting for {C.EVENT_NAMES[target]}")
        if event == C.EVENT_NONE:
            time.sleep(0.005)


def commit(hp: Headphones, timeout: float) -> None:
    if hp.is_dirty():
        hp.request_commit()
        wait(hp, C.EVENT_APPLY_COMPLETE, timeout)


def wait_voice_settings(hp: Headphones, timeout: float) -> None:
    """Wait for the parameter report, not just initialization's final GET ACK.

    Capability/status events also use EVENT_VOICE_ASSISTANT_CHANGED, so waiting
    for that event alone does not guarantee the selected assistant is cached.
    """
    deadline = time.monotonic() + timeout
    while hp.get_voice_assistant(CURRENT).assistant == C.VOICE_ASSISTANT_UNKNOWN:
        if time.monotonic() >= deadline:
            raise MDRError(R.ERROR_TIMEOUT, "timed out waiting for readable voice-assistant settings")
        event = hp.poll()
        if event == C.EVENT_ALERT:
            print(f"device asks: {hp.get_text(C.TEXT_LAST_ALERT)}", file=sys.stderr)
        if event == C.EVENT_NONE:
            time.sleep(0.005)


def refresh(hp: Headphones, flags: int, timeout: float, protocol: int = C.PROTOCOL_V2) -> None:
    """Wait for actual telemetry as well as the final GET acknowledgement."""
    pending = {C.EVENT_SYNC_COMPLETE}
    # Each advertised battery group has its own GET response; L/R share one.
    battery_reports = sum(hp.feature_available(feature) for feature in (
        C.FEATURE_BATTERY_SINGLE, C.FEATURE_BATTERY_LEFT_RIGHT, C.FEATURE_BATTERY_CASE
    )) if flags & C.HEADPHONES_SYNC_BATTERY else 0
    # V2: combined metadata, volume, status. V1: four text reports, volume, status.
    # All use PLAYBACK_CHANGED, so a volume/metadata event alone is not enough.
    playback_reports = (6 if protocol == C.PROTOCOL_V1 else 3) if (
        flags & C.HEADPHONES_SYNC_PLAYBACK and hp.feature_available(C.FEATURE_PLAYBACK_CONTROL)
    ) else 0
    if flags & C.HEADPHONES_SYNC_SAFE_LISTENING:
        pending.add(C.EVENT_SAFE_LISTENING_CHANGED)
    if flags & C.HEADPHONES_SYNC_WEARING_STATUS:
        pending.add(C.EVENT_WEARING_STATUS_CHANGED)
    deadline = time.monotonic() + timeout
    while not hp.is_ready():
        if time.monotonic() >= deadline:
            raise MDRError(R.ERROR_TIMEOUT, "timed out waiting to start telemetry refresh")
        if hp.poll() == C.EVENT_NONE:
            time.sleep(0.005)
    hp.request_sync(flags)
    while pending or battery_reports or playback_reports:
        event = hp.poll()
        pending.discard(event)
        if event == C.EVENT_BATTERY_CHANGED and battery_reports:
            battery_reports -= 1
        if event == C.EVENT_PLAYBACK_CHANGED and playback_reports:
            playback_reports -= 1
        if event == C.EVENT_ALERT:
            print(f"device asks: {hp.get_text(C.TEXT_LAST_ALERT)}", file=sys.stderr)
        if (pending or battery_reports or playback_reports) and time.monotonic() >= deadline:
            raise MDRError(R.ERROR_TIMEOUT, "timed out waiting for refreshed telemetry")
        if event == C.EVENT_NONE:
            time.sleep(0.005)


def wait_connection_settings(hp: Headphones, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while hp.get_connection_mode(CURRENT).audio_priority == C.AUDIO_PRIORITY_UNKNOWN:
        if time.monotonic() >= deadline:
            raise MDRError(R.ERROR_TIMEOUT, "timed out waiting for connection-priority settings")
        if hp.poll() == C.EVENT_NONE:
            time.sleep(0.005)


@contextmanager
def connect(opts: Options, init: int) -> Iterator[tuple[Headphones, int]]:
    """Connect, run the requested init and yield ``(headphones, protocol)``."""
    with create_connection(ble=opts.ble) as pc:
        t0 = time.monotonic()
        address = find_device(pc, opts.device)
        protocol = open_link(pc, address, opts)
        log(opts, f"connected to {address} ({C.PROTOCOL_NAMES[protocol]}) in {time.monotonic() - t0:.2f}s")
        try:
            with Headphones(pc.connection, protocol_version=protocol) as hp:
                t0 = time.monotonic()
                hp.request_init(init)
                wait(hp, C.EVENT_INITIALIZE_COMPLETE, opts.timeout)
                if init & C.HEADPHONES_INIT_VOICE_ASSISTANT and hp.feature_available(C.FEATURE_VOICE_ASSISTANT):
                    wait_voice_settings(hp, opts.timeout)
                if init & C.HEADPHONES_INIT_CONNECTION and hp.feature_available(C.FEATURE_CONNECTION_MODE):
                    wait_connection_settings(hp, opts.timeout)
                log(opts, f"init 0x{init:05x} in {time.monotonic() - t0:.2f}s")
                yield hp, protocol
        finally:
            pc.disconnect()


# --------------------------------------------------------------------------- #
# Contexts: read(hp, protocol, view) -> model, write(hp, protocol, old, new)
# --------------------------------------------------------------------------- #


def read_info(hp: Headphones, proto: int, view: int) -> Info:
    model = hp.get_model()
    return Info(
        model=hp.get_text(C.TEXT_MODEL_NAME),
        series=hp.get_text(C.TEXT_MODEL_SERIES),
        firmware=hp.get_text(C.TEXT_FIRMWARE_VERSION),
        protocol=C.PROTOCOL_NAMES[proto],
        features=[
            C.FEATURE_NAMES.get(f, str(f))
            for f in range(1, C.FEATURE_MAX_VALUE + 1)
            if hp.feature_available(f)
        ],
        uid=optional(lambda: hp.get_text(C.TEXT_UNIQUE_ID), ""),
        color=int(model.model_color),
        codec=enum_label(enum_values("AUDIO_CODEC_"), int(model.audio_codec)),
    )


def read_battery(hp: Headphones, proto: int, view: int) -> Battery:
    out = Battery()
    for b in hp.get_batteries():
        part = C.BATTERY_PART_NAMES.get(b.part)
        if part:
            setattr(out, part, int(b.level_percent))
            if b.charging == C.CHARGING_YES:
                out.charging.append(part)
            out.charging_states[part] = enum_label(enum_values("CHARGING_"), int(b.charging))
            out.thresholds[part] = int(b.update_threshold_percent)
    return out


NOISE_MODES = {
    "off": C.NOISE_MODE_OFF,
    "nc": C.NOISE_MODE_CANCELLING,
    "amb": C.NOISE_MODE_AMBIENT,
    "wind": C.NOISE_MODE_WIND_NOISE_REDUCTION,
}


NOISE_BUTTONS = {
    "none": C.NOISE_BUTTON_NONE,
    "nc_amb_off": C.NOISE_BUTTON_NOISE_AMBIENT_OFF,
    "nc_amb": C.NOISE_BUTTON_NOISE_AMBIENT,
    "nc_off": C.NOISE_BUTTON_NOISE_OFF,
    "amb_off": C.NOISE_BUTTON_AMBIENT_OFF,
}
ADAPTIVE_SENSITIVITIES = enum_values("ADAPTIVE_SENSITIVITY_")
SPEECH_SENSITIVITIES = enum_values("SPEECH_SENSITIVITY_")
SPEAK_TIMEOUTS = enum_values("SPEAK_TIMEOUT_")


def read_anc(hp: Headphones, proto: int, view: int) -> NoiseControl:
    nc = hp.get_noise_control(view)
    return NoiseControl(
        enum_label(NOISE_MODES, nc.mode), int(nc.ambient_level),
        bool(nc.focus_on_voice), bool(nc.adaptive_ambient),
        enum_label(NOISE_BUTTONS, nc.button_mode),
        enum_label(ADAPTIVE_SENSITIVITIES, nc.adaptive_sensitivity),
        read_range(hp, "AMBIENT_LEVEL"),
    )


def write_anc(hp: Headphones, proto: int, old: NoiseControl, new: NoiseControl) -> None:
    nc = hp.get_noise_control(DESIRED)
    if new.mode != old.mode:
        features = {"nc": C.FEATURE_NOISE_CANCELLING, "amb": C.FEATURE_AMBIENT_SOUND,
                    "wind": C.FEATURE_WIND_NOISE_REDUCTION}
        if new.mode in features:
            require(hp, features[new.mode])
        nc.mode = NOISE_MODES[new.mode]
    if new.level != old.level:
        require(hp, C.FEATURE_AMBIENT_SOUND)
        check_range(hp, "AMBIENT_LEVEL", new.level)
        nc.ambient_level = new.level
    if new.voice != old.voice:
        require(hp, C.FEATURE_AMBIENT_SOUND)
        nc.focus_on_voice = flag(new.voice)
    if new.adaptive != old.adaptive:
        require(hp, C.FEATURE_ADAPTIVE_AMBIENT_SOUND)
        nc.adaptive_ambient = flag(new.adaptive)
    if new.button != old.button:
        require(hp, C.FEATURE_NOISE_CONTROL_BUTTON)
        nc.button_mode = NOISE_BUTTONS[new.button]
    if new.sensitivity != old.sensitivity:
        require(hp, C.FEATURE_ADAPTIVE_AMBIENT_SOUND)
        nc.adaptive_sensitivity = ADAPTIVE_SENSITIVITIES[new.sensitivity]
    nc.changing_asm_level = C.FALSE
    hp.set_noise_control(nc)


def read_stc(hp: Headphones, proto: int, view: int) -> SpeakToChat:
    value = hp.get_speak_to_chat(view)
    return SpeakToChat(bool(value.enabled), enum_label(SPEECH_SENSITIVITIES, value.sensitivity),
                       enum_label(SPEAK_TIMEOUTS, value.timeout))


def write_stc(hp: Headphones, proto: int, old: SpeakToChat, new: SpeakToChat) -> None:
    value = hp.get_speak_to_chat(DESIRED)
    value.enabled = flag(new.state)
    if new.sensitivity != old.sensitivity:
        value.sensitivity = SPEECH_SENSITIVITIES[new.sensitivity]
    if new.timeout != old.timeout:
        value.timeout = SPEAK_TIMEOUTS[new.timeout]
    hp.set_speak_to_chat(value)


def eq_presets(hp: Headphones) -> dict[int, str]:
    if not hp.feature_available(C.FEATURE_EQUALIZER):
        return {}
    ids = hp.get_equalizer_presets()
    if not ids:
        return {k: v for k, v in C.EQUALIZER_PRESET_NAMES.items() if k != C.EQ_UNKNOWN}
    return {
        pid: hp.equalizer_preset_name(i) or C.EQUALIZER_PRESET_NAMES.get(pid, str(pid))
        for i, pid in enumerate(ids)
    }


def read_eq(hp: Headphones, proto: int, view: int) -> Equalizer:
    if not (hp.feature_available(C.FEATURE_EQUALIZER) or hp.feature_available(C.FEATURE_DSEE)):
        raise Unsupported("device does not support equalizer or DSEE")
    eq = hp.get_equalizer(view)
    names = eq_presets(hp)
    preset = int(eq.preset)
    return Equalizer(
        preset=names.get(preset) or C.EQUALIZER_PRESET_NAMES.get(preset, str(preset)),
        bands=hp.get_equalizer_bands(view),
        clearbass=int(eq.clear_bass),
        dsee=bool(eq.dsee_enabled),
        presets=list(names.values()),
        available=bool(eq.available),
        dsee_available=bool(eq.dsee_available),
        dsee_type=C.DSEE_TYPE_NAMES.get(eq.dsee_type, "Unknown"),
        frequencies=[optional(lambda i=i: hp.get_value(C.VALUE_EQUALIZER_BAND_FREQUENCY, i))
                     for i in range(eq.band_count)],
        band_range=read_range(hp, "EQUALIZER_BAND", int(eq.band_count)),
        clearbass_range=read_range(hp, "EQUALIZER_CLEAR_BASS"),
    )


def write_eq(hp: Headphones, proto: int, old: Equalizer, new: Equalizer) -> None:
    if new.preset != old.preset:
        require(hp, C.FEATURE_EQUALIZER)

        def norm(s: str) -> str:
            return re.sub(r"[^a-z0-9]", "", s.lower())

        ids = [pid for pid, name in eq_presets(hp).items() if norm(name) == norm(new.preset)]
        if not ids:
            raise UsageError(f"unknown preset {new.preset!r}, see 'mdr eq'")
        hp.set_equalizer_preset(ids[0])
    if new.bands != old.bands:
        require(hp, C.FEATURE_EQUALIZER)
        if len(new.bands) != len(old.bands):
            raise UsageError(f"bands needs {len(old.bands)} values for this device")
        for band in new.bands:
            check_range(hp, "EQUALIZER_BAND", band, len(new.bands))
        hp.set_equalizer_bands(new.bands)
    if new.clearbass != old.clearbass:
        require(hp, C.FEATURE_EQUALIZER)
        check_range(hp, "EQUALIZER_CLEAR_BASS", new.clearbass)
        hp.set_equalizer_clear_bass(new.clearbass)
    if new.dsee != old.dsee:
        require(hp, C.FEATURE_DSEE)
        hp.set_dsee(new.dsee)


def read_playback(hp: Headphones, proto: int, view: int) -> Playback:
    pb = hp.get_playback(view)
    return Playback(
        volume=int(pb.volume),
        status=C.PLAYBACK_STATUS_NAMES.get(pb.status, "Unknown").lower(),
        title=hp.get_text(C.TEXT_TRACK_TITLE),
        artist=hp.get_text(C.TEXT_TRACK_ARTIST),
        album=hp.get_text(C.TEXT_TRACK_ALBUM),
        genre=hp.get_text(C.TEXT_TRACK_GENRE),
        volume_range=read_range(hp, "PLAYBACK_VOLUME"),
    )


def write_playback(hp: Headphones, proto: int, old: Playback, new: Playback) -> None:
    if new.volume != old.volume:
        require(hp, C.FEATURE_PLAYBACK_VOLUME)
        check_range(hp, "PLAYBACK_VOLUME", new.volume)
        hp.set_volume(new.volume)


def playback_action(name: str) -> Callable[[Headphones, Callable[[], None]], None]:
    def run(hp: Headphones, done: Callable[[], None]) -> None:
        require(hp, C.FEATURE_PLAYBACK_CONTROL)
        if name == "toggle":
            hp.toggle_playback()
        else:
            hp.playback_command(getattr(C, f"PLAYBACK_{name.upper()}"))
        done()

    return run


WEARING_MODES = {"disabled": C.WEARING_POWER_DISABLED, "removed": C.WEARING_POWER_WHEN_REMOVED}


def read_power(hp: Headphones, proto: int, view: int) -> Power:
    power = hp.get_power(view)
    count = optional(lambda: hp.get_value(C.VALUE_AUTO_POWER_OFF_OPTION_COUNT), 0)
    return Power(
        int(power.auto_power_off_minutes), enum_label(WEARING_MODES, power.wearing_power),
        bool(power.auto_pause), bool(power.head_gesture),
        [hp.get_value(C.VALUE_AUTO_POWER_OFF_OPTION, i) for i in range(count)],
    )


def write_power(hp: Headphones, proto: int, old: Power, new: Power) -> None:
    power = hp.get_power(DESIRED)
    if new.autooff != old.autooff:
        require(hp, C.FEATURE_AUTO_POWER_OFF)
        if new.autooff < 0 or (old.autooff_options and new.autooff not in old.autooff_options):
            raise UsageError(f"autooff must be one of {old.autooff_options}")
        power.auto_power_off_minutes = new.autooff
    if new.wearing != old.wearing:
        require(hp, C.FEATURE_WEARING_DETECTION)
        power.wearing_power = WEARING_MODES[new.wearing]
    if new.autopause != old.autopause:
        require(hp, C.FEATURE_AUTO_PAUSE)
        power.auto_pause = flag(new.autopause)
    if new.gesture != old.gesture:
        require(hp, C.FEATURE_HEAD_GESTURE)
        power.head_gesture = flag(new.gesture)
    hp.set_power(power)


def power_off(hp: Headphones, done: Callable[[], None]) -> None:
    require(hp, C.FEATURE_SHUTDOWN)
    hp.shutdown()
    try:
        done()
    except MDRError:
        pass  # The link usually drops before the ACK arrives.


LISTENING_MODES = {
    "standard": C.LISTENING_STANDARD,
    "background": C.LISTENING_BACKGROUND_MUSIC,
    "cinema": C.LISTENING_CINEMA,
    "voiceboost": C.LISTENING_VOICE_BOOST,
    "leakage": C.LISTENING_SOUND_LEAKAGE_REDUCTION,
}
LISTENING_FEATURES = {
    C.LISTENING_BACKGROUND_MUSIC: C.FEATURE_LISTENING_BACKGROUND_MUSIC,
    C.LISTENING_CINEMA: C.FEATURE_LISTENING_CINEMA,
    C.LISTENING_VOICE_BOOST: C.FEATURE_LISTENING_VOICE_BOOST,
    C.LISTENING_SOUND_LEAKAGE_REDUCTION: C.FEATURE_LISTENING_SOUND_LEAKAGE_REDUCTION,
}
ROOM_SIZES = {name.lower(): value for value, name in C.ROOM_SIZE_NAMES.items()}
VOICE_ASSISTANTS = {
    "none": C.VOICE_ASSISTANT_NONE,
    "recognition": C.VOICE_ASSISTANT_VOICE_RECOGNITION,
    "google": C.VOICE_ASSISTANT_GOOGLE_ASSISTANT,
    "alexa": C.VOICE_ASSISTANT_AMAZON_ALEXA,
    "xiaowei": C.VOICE_ASSISTANT_TENCENT_XIAOWEI,
    "sony": C.VOICE_ASSISTANT_SONY_VOICE_CONTROL,
    "other": C.VOICE_ASSISTANT_OTHER_DEVICE,
}


def read_listening(hp: Headphones, proto: int, view: int) -> Listening:
    value = hp.get_listening(view)
    status = hp.get_listening_status(int(value.mode))
    mode = next((name for name, ident in LISTENING_MODES.items() if ident == value.mode), "unknown")
    room = C.ROOM_SIZE_NAMES.get(value.background_room, "Unknown").lower()
    blockers = [name for bit, name in C.LISTENING_BLOCKER_NAMES.items() if bit and status.blockers & bit]
    modes = [name for name, ident in LISTENING_MODES.items()
             if ident == C.LISTENING_STANDARD or hp.feature_available(LISTENING_FEATURES[ident])]
    return Listening(mode, room, bool(status.available), blockers, modes)


def write_listening(hp: Headphones, proto: int, old: Listening, new: Listening) -> None:
    if (old.mode, old.room) == (new.mode, new.room):
        return
    value = hp.get_listening(DESIRED)
    value.mode = LISTENING_MODES[new.mode]
    value.background_room = ROOM_SIZES[new.room]
    hp.set_listening(value)


def read_voice(hp: Headphones, proto: int, view: int) -> VoiceAssistant:
    value = hp.get_voice_assistant(view)
    names = {ident: name for name, ident in VOICE_ASSISTANTS.items()}
    options = hp.get_voice_assistant_options()

    def label(ident: int) -> str:
        return names.get(ident, C.VOICE_ASSISTANT_NAMES.get(ident, str(ident)))

    return VoiceAssistant(
        assistant=label(int(value.assistant)),
        available=bool(value.available),
        key=C.VOICE_ASSISTANT_KEY_NAMES.get(value.key, str(value.key)),
        options=[label(int(option.assistant)) for option in options],
        unavailable=[label(int(option.assistant)) for option in options if not option.available],
    )


def write_voice(hp: Headphones, proto: int, old: VoiceAssistant, new: VoiceAssistant) -> None:
    if new.assistant != old.assistant:
        hp.set_voice_assistant(VOICE_ASSISTANTS[new.assistant])


CONNECTION_PRIORITIES = enum_values("AUDIO_PRIORITY_")
CONTROL_KEYS = enum_values("ASSIGNABLE_ACTION_KEY_", ("TYPE_",))
CONTROL_TYPES = enum_values("ASSIGNABLE_ACTION_KEY_TYPE_")
CONTROL_ACTIONS = enum_values("ASSIGNABLE_", ("ACTION_KEY_",))
PAIRED_ACTIONS = {"connect": C.PAIRED_DEVICE_CONNECT, "disconnect": C.PAIRED_DEVICE_DISCONNECT,
                  "playback": C.PAIRED_DEVICE_SELECT_PLAYBACK, "unpair": C.PAIRED_DEVICE_UNPAIR}


def read_connection(hp: Headphones, proto: int, view: int) -> ConnectionMode:
    return ConnectionMode(enum_label(CONNECTION_PRIORITIES, hp.get_connection_mode(view).audio_priority))


def write_connection(hp: Headphones, proto: int, old: ConnectionMode, new: ConnectionMode) -> None:
    if new.priority != old.priority:
        print("Changing connection priority may disconnect the headphones.", file=sys.stderr)
        value = hp.get_connection_mode(DESIRED)
        value.audio_priority = CONNECTION_PRIORITIES[new.priority]
        hp.set_connection_mode(value)


def read_safe(hp: Headphones, proto: int, view: int) -> SafeListening:
    value = hp.get_safe_listening(view)
    return SafeListening(bool(value.preview), None if value.sound_pressure == 0xff else int(value.sound_pressure))


def read_guidance(hp: Headphones, proto: int, view: int) -> VoiceGuidance:
    value = hp.get_voice_guidance(view)
    return VoiceGuidance(bool(value.enabled), int(value.volume), read_range(hp, "VOICE_GUIDANCE_VOLUME"))


def write_guidance(hp: Headphones, proto: int, old: VoiceGuidance, new: VoiceGuidance) -> None:
    value = hp.get_voice_guidance(DESIRED)
    value.enabled = flag(new.state)
    if new.volume != old.volume:
        require(hp, C.FEATURE_VOICE_GUIDANCE_VOLUME)
        check_range(hp, "VOICE_GUIDANCE_VOLUME", new.volume)
        value.volume = new.volume
    hp.set_voice_guidance(value)


def read_wearing(hp: Headphones, proto: int, view: int) -> Wearing:
    return Wearing(enum_label(enum_values("WEARING_STATUS_"), hp.get_wearing_status()))


def read_pairing(hp: Headphones, proto: int, view: int) -> Pairing:
    return Pairing(bool(hp.get_pairing(view).enabled))


def write_pairing(hp: Headphones, proto: int, old: Pairing, new: Pairing) -> None:
    if new.state != old.state:
        hp.set_pairing(new.state)


def read_paired(hp: Headphones, proto: int, view: int) -> PairedSources:
    return PairedSources(sources=[{"name": d.name, "address": d.address, "connected": d.connected,
                                   "playback": d.playback} for d in hp.get_paired_devices()])


def write_paired(hp: Headphones, proto: int, old: PairedSources, new: PairedSources) -> None:
    if not new.target:
        raise UsageError("paired set needs target=name-or-address")
    query = new.target.lower()
    address = query.replace("-", "").replace(":", "")
    matches = [d for d in old.sources if d["name"].lower() == query or
               d["address"].lower().replace("-", "").replace(":", "") == address]
    if not matches:
        matches = [d for d in old.sources if query in d["name"].lower()]
    if len(matches) != 1:
        raise UsageError(f"paired target {new.target!r} matches {len(matches)} sources; use an exact address")
    hp.set_paired_device(PAIRED_ACTIONS[new.action], matches[0]["address"])


def read_source(hp: Headphones, proto: int, view: int) -> SourceSwitch:
    return SourceSwitch(hp.get_source_switch_control(view),
                        enum_label(enum_values("SOURCE_SWITCH_CONTROL_"), hp.get_source_switch_control_result()))


def write_source(hp: Headphones, proto: int, old: SourceSwitch, new: SourceSwitch) -> None:
    if new.state != old.state:
        hp.set_source_switch_control(new.state)


def read_controls(hp: Headphones, proto: int, view: int) -> Controls:
    out = Controls()
    for control in hp.get_assignable_controls(view):
        key = enum_label(CONTROL_KEYS, control.location)
        if key not in CONTROL_KEYS:
            continue
        setattr(out, key, enum_label(CONTROL_ACTIONS, control.action))
        out.options[key] = [enum_label(CONTROL_ACTIONS, action)
                            for action in hp.get_assignable_control_actions(control.location)]
        out.types[key] = enum_label(CONTROL_TYPES, control.type)
    return out


def write_controls(hp: Headphones, proto: int, old: Controls, new: Controls) -> None:
    changes = []
    for key, location in CONTROL_KEYS.items():
        action = getattr(new, key)
        if action == getattr(old, key):
            continue
        if key not in old.options:
            raise Unsupported(f"device has no assignable {key} key")
        action = resolve(action, old.options[key], f"{key} action", "mdr controls")
        if action not in CONTROL_ACTIONS:
            raise Unsupported(f"action {action!r} has no supported ABI identifier")
        changes.append((location, CONTROL_ACTIONS[action]))
    for location, action in changes:
        hp.set_assignable_control(location, action)


def read_general(hp: Headphones, proto: int, view: int) -> GeneralSettings:
    out = GeneralSettings()
    for info in hp.get_general_setting_info():
        index = int(info.index)
        value = hp.get_general_setting(index, view)
        setting = {
            "index": index, "type": enum_label(enum_values("GENERAL_SETTING_"), info.type),
            "writable": bool(info.writable), "text_is_key": bool(info.text_is_key),
            "subject": optional(lambda: hp.general_setting_subject(index), ""),
            "summary": optional(lambda: hp.general_setting_summary(index), ""),
        }
        if info.type == C.GENERAL_SETTING_BOOLEAN:
            setting["value"] = bool(value.boolean_value)
        elif info.type == C.GENERAL_SETTING_LIST:
            setting["value"] = int(value.list_value)
            setting["options"] = [
                {"index": option, "subject": optional(lambda: hp.general_setting_option_subject(index, option), ""),
                 "summary": optional(lambda: hp.general_setting_option_summary(index, option), ""),
                 "text_is_key": hp.general_setting_option_text_is_key(index, option)}
                for option in range(info.option_count)
            ]
        out.settings.append(setting)
    return out


def write_general(hp: Headphones, proto: int, old: GeneralSettings, new: GeneralSettings) -> None:
    setting = next((s for s in old.settings if s["index"] == new.index), None)
    if setting is None:
        raise UsageError(f"unknown general setting index {new.index}; see 'mdr general'")
    if not setting["writable"]:
        raise Unsupported(f"general setting {new.index} is read-only")
    if not new.value:
        raise UsageError("general set needs value=...")
    if setting["type"] == "boolean":
        hp.set_general_setting(new.index, parse_value(bool, new.value, "value"))
    elif setting["type"] == "list":
        try:
            option = int(new.value)
        except ValueError:
            query = new.value.lower()
            matches = [o for o in setting["options"] if o["subject"].lower() == query]
            if not matches:
                matches = [o for o in setting["options"] if o["subject"].lower().startswith(query)]
            if len(matches) != 1:
                raise UsageError(f"option {new.value!r} is unknown or ambiguous; use its numeric index")
            option = matches[0]["index"]
        if not 0 <= option < len(setting["options"]):
            raise UsageError(f"option index must be in 0..{len(setting['options']) - 1}")
        hp.set_general_setting_option(new.index, option)
    else:
        raise Unsupported(f"unsupported general setting type {setting['type']}")


@dataclass
class Context:
    help: str
    model: type
    init: int
    read: Callable[[Headphones, int, int], Any]
    write: Callable[[Headphones, int, Any, Any], None] | None = None
    actions: dict[str, Callable[[Headphones, Callable[[], None]], None]] = field(default_factory=dict)
    feature: int | None = None
    sync: int = C.HEADPHONES_SYNC_NONE
    examples: tuple[str, ...] = ()


CONTEXTS: dict[str, Context] = {
    "info": Context("model, firmware, codec and supported features", Info,
                    DISCOVERY | C.HEADPHONES_INIT_CONNECTION, read_info),
    "battery": Context("fresh battery levels", Battery, DISCOVERY | C.HEADPHONES_INIT_BATTERY,
                       read_battery, sync=C.HEADPHONES_SYNC_BATTERY),
    "anc": Context("noise cancelling / ambient sound", NoiseControl,
                   DISCOVERY | C.HEADPHONES_INIT_NOISE_CONTROL, read_anc, write_anc,
                   examples=("mode=nc  # enable noise cancelling",
                             "set mode=amb level=15 voice=on  # ambient sound with voice focus")),
    "stc": Context("speak-to-chat", SpeakToChat, DISCOVERY | C.HEADPHONES_INIT_SPEAK_TO_CHAT,
                   read_stc, write_stc, feature=C.FEATURE_SPEAK_TO_CHAT,
                   examples=("state=on  # enable speak-to-chat",
                             "set sensitivity=high timeout=short")),
    "eq": Context("equalizer and DSEE", Equalizer,
                  DISCOVERY | C.HEADPHONES_INIT_EQUALIZER | C.HEADPHONES_INIT_DSEE,
                  read_eq, write_eq,
                  examples=("preset=bright  # choose a name listed in presets",
                            "set clearbass=3 dsee=on")),
    "playback": Context("fresh playback status, metadata, volume and media keys", Playback,
                        DISCOVERY | C.HEADPHONES_INIT_PLAYBACK, read_playback, write_playback,
                        actions={a: playback_action(a) for a in ("play", "pause", "toggle", "next", "prev")},
                        sync=C.HEADPHONES_SYNC_PLAYBACK,
                        examples=("volume+=2  # increase volume by two steps",
                                  "toggle  # toggle play/pause",
                                  "play", "pause", "next", "prev")),
    "power": Context("auto power off and shutdown", Power, DISCOVERY | C.HEADPHONES_INIT_POWER,
                     read_power, write_power, actions={"off": power_off},
                     examples=("autooff=0  # disable the auto-off timer",
                               "set autopause=on gesture=on",
                               "off  # power off the headphones")),
    "listening": Context("listening mode, room size and blockers", Listening,
                         DISCOVERY | C.HEADPHONES_INIT_LISTENING_MODE,
                         read_listening, write_listening, feature=C.FEATURE_LISTENING_MODE,
                         examples=("mode=background  # choose a mode listed in modes",
                                   "set mode=cinema room=small")),
    "voice": Context("voice assistant and available options", VoiceAssistant,
                     DISCOVERY | C.HEADPHONES_INIT_VOICE_ASSISTANT,
                     read_voice, write_voice, feature=C.FEATURE_VOICE_ASSISTANT,
                     examples=("assistant=none  # disable the voice assistant",
                               "set assistant=google  # choose an assistant listed in options")),
    "connection": Context("connection priority: quality or stability (may disconnect)", ConnectionMode,
                          DISCOVERY | C.HEADPHONES_INIT_CONNECTION, read_connection, write_connection,
                          feature=C.FEATURE_CONNECTION_MODE,
                          examples=("priority=quality",
                                    "set priority=stability  # may disconnect the headphones")),
    "safe": Context("fresh safe-listening sound pressure (dB) and preview status (read-only)", SafeListening,
                    DISCOVERY, read_safe, feature=C.FEATURE_SAFE_LISTENING,
                    sync=C.HEADPHONES_SYNC_SAFE_LISTENING),
    "guidance": Context("voice guidance enable/disable and volume", VoiceGuidance,
                        DISCOVERY | C.HEADPHONES_INIT_VOICE_GUIDANCE, read_guidance, write_guidance,
                        feature=C.FEATURE_VOICE_GUIDANCE,
                        examples=("state=off  # disable voice guidance",
                                  "set state=on volume=10  # use a volume within volume_range")),
    "wearing": Context("fresh proximity-sensor wearing status", Wearing,
                       DISCOVERY | C.HEADPHONES_INIT_WEARING_STATUS, read_wearing,
                       feature=C.FEATURE_WEARING_STATUS, sync=C.HEADPHONES_SYNC_WEARING_STATUS),
    "pairing": Context("headphones pairing mode", Pairing, DISCOVERY | C.HEADPHONES_INIT_PERIPHERALS,
                       read_pairing, write_pairing, feature=C.FEATURE_PAIRING_MODE,
                       examples=("state=on  # enter pairing mode",
                                 "set state=off  # leave pairing mode")),
    "paired": Context("headphone-side paired sources",
                      PairedSources, DISCOVERY | C.HEADPHONES_INIT_PERIPHERALS,
                      read_paired, write_paired, feature=C.FEATURE_PAIRED_DEVICE_MANAGEMENT,
                      examples=('target="Phone" action=connect  # use a source name from sources',
                                'target="Phone" action=disconnect',
                                'target="Phone" action=playback  # select the playback source, not a play command',
                                'set target="Phone" action=unpair  # remove the source pairing')),
    "source": Context("source-switch control and result", SourceSwitch,
                      DISCOVERY | C.HEADPHONES_INIT_PERIPHERALS, read_source, write_source,
                      feature=C.FEATURE_SOURCE_SWITCH_CONTROL,
                      examples=("state=on  # enable source-switch control",
                                "set state=off  # disable source-switch control")),
    "controls": Context("button/touch assignments and supported actions", Controls,
                        DISCOVERY | C.HEADPHONES_INIT_ASSIGNABLE_CONTROLS, read_controls, write_controls,
                        feature=C.FEATURE_ASSIGNABLE_CONTROLS,
                        examples=("left=volume  # choose an action listed in options for left",
                                  "set right=playback  # choose an action listed in options for right")),
    "general": Context("device-defined boolean/list settings, descriptions and options", GeneralSettings,
                       DISCOVERY | C.HEADPHONES_INIT_GENERAL_SETTINGS, read_general, write_general,
                       feature=C.FEATURE_GENERAL_SETTINGS,
                       examples=("index=0 value=on  # boolean setting; use an index from settings",
                                 "set index=0 value=1  # list setting; use an option index from settings")),
}

WATCH_EVENTS = {
    C.EVENT_BATTERY_CHANGED: "battery",
    C.EVENT_NOISE_CONTROL_CHANGED: "anc",
    C.EVENT_SPEAK_TO_CHAT_CHANGED: "stc",
    C.EVENT_EQUALIZER_CHANGED: "eq",
    C.EVENT_PLAYBACK_CHANGED: "playback",
    C.EVENT_POWER_CHANGED: "power",
    C.EVENT_LISTENING_MODE_CHANGED: "listening",
    C.EVENT_VOICE_ASSISTANT_CHANGED: "voice",
    C.EVENT_CONNECTION_MODE_CHANGED: "connection",
    C.EVENT_SAFE_LISTENING_CHANGED: "safe",
    C.EVENT_VOICE_GUIDANCE_CHANGED: "guidance",
    C.EVENT_WEARING_STATUS_CHANGED: "wearing",
    C.EVENT_PAIRING_CHANGED: "pairing",
    C.EVENT_PAIRED_DEVICES_CHANGED: "paired",
    C.EVENT_ASSIGNABLE_CONTROLS_CHANGED: "controls",
    C.EVENT_GENERAL_SETTINGS_CHANGED: "general",
}


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_devices(opts: Options) -> None:
    with create_connection(ble=opts.ble) as pc:
        devices = pc.devices()
    if opts.json:
        print(json.dumps([dataclasses.asdict(d) for d in devices], ensure_ascii=False))
    for d in [] if opts.json else devices:
        print(f"{d.address}  {d.name}")


def cmd_watch(opts: Options) -> None:
    if not math.isfinite(opts.interval) or opts.interval < 0:
        raise UsageError("interval must be finite and non-negative")
    with connect(opts, C.HEADPHONES_INIT_DEFAULT) as (hp, proto):
        print("watching, Ctrl+C to stop", file=sys.stderr)
        need_sync = C.HEADPHONES_SYNC_NONE
        next_refresh = time.monotonic()
        while True:
            now = time.monotonic()
            if opts.interval and now >= next_refresh:
                need_sync |= C.HEADPHONES_SYNC_DEFAULT
                next_refresh = now + opts.interval
            if need_sync and hp.is_ready():
                hp.request_sync(need_sync)
                need_sync = C.HEADPHONES_SYNC_NONE
            event = hp.poll()
            if event == C.EVENT_NONE:
                time.sleep(0.01)
                continue
            if event == C.EVENT_NEED_SYNC:
                need_sync |= hp.get_sync()
            name = WATCH_EVENTS.get(event)
            data = as_dict(CONTEXTS[name].read(hp, proto, CURRENT)) if name else {}
            data.pop("presets", None)
            stamp, label = time.strftime("%H:%M:%S"), name or C.EVENT_NAMES.get(event, str(event))
            if opts.json:
                print(json.dumps({"time": stamp, "event": label, **data}, ensure_ascii=False), flush=True)
            else:
                emit_human(data, prefix=f"{stamp} {label}")


def cmd_context(name: str, ctx: Context, verb: str, pairs: list[str], opts: Options) -> None:
    if verb == "set" and not pairs:
        raise UsageError("set needs key=value")
    if verb != "set" and pairs:
        raise UsageError(f"'{name} {verb}' takes no key=value")

    with connect(opts, ctx.init) as (hp, proto):
        probe_wearing = ctx.feature == C.FEATURE_WEARING_STATUS
        if ctx.feature and not probe_wearing:
            require(hp, ctx.feature)
        if ctx.sync:
            refresh(hp, ctx.sync, opts.timeout, proto)
        if probe_wearing:
            require(hp, ctx.feature)
        if verb == "show":
            emit(ctx.read(hp, proto, CURRENT), opts)
        elif verb == "set":
            old = ctx.read(hp, proto, DESIRED)
            ctx.write(hp, proto, old, apply(old, pairs))
            commit(hp, opts.timeout)
            emit(ctx.read(hp, proto, DESIRED), opts)
        else:
            ctx.actions[verb](hp, lambda: commit(hp, opts.timeout))


def print_usage() -> None:
    print(__doc__.strip())
    print("\ncontexts:")
    print(f"    {'devices':<10} paired Bluetooth devices")
    for name, ctx in CONTEXTS.items():
        print(f"    {name:<10} {ctx.help}")
    print(f"    {'watch':<10} stay connected and print device events")
    print("\noptions:")
    print_keys(Options)


def context_verbs(ctx: Context) -> list[str]:
    return ["show"] + (["set"] if ctx.write else []) + list(ctx.actions)


def print_context_help(name: str, ctx: Context) -> None:
    print(f"mdr {name} - {ctx.help}\n\nverbs: {' | '.join(context_verbs(ctx))}")
    print(f"\nusage:\n    mdr [option=value ...] {name} [show]")
    if ctx.write:
        print(f"    mdr [option=value ...] {name} [set] key=value [key=value ...]")
    if ctx.actions:
        print(f"    mdr [option=value ...] {name} <{' | '.join(ctx.actions)}>")
    print("\nOmit the verb to show current values; key=value implies set." if ctx.write else
          "\nOmit the verb to show current values.")
    print("Global options (e.g. device=..., json=on) go before the context.")
    print("\nkeys:" if ctx.write else "\nfields (read-only):")
    print_keys(ctx.model, writable_only=False)
    print(f"\nexamples:\n    mdr {name}  # same as 'mdr {name} show'")
    for example in ctx.examples:
        print(f"    mdr {name} {example}")
    print(f"    mdr json=on {name}  # show as JSON")
    print("\nAvailable features, values and ranges depend on the headphones.")


def print_standalone_help(name: str) -> None:
    if name == "devices":
        description = "list Bluetooth devices paired with this computer"
        examples = ("mdr devices",
                    "mdr json=on devices  # list as JSON")
    else:
        description = "stay connected and print device events; Ctrl+C to stop"
        examples = ("mdr watch",
                    "mdr device=XM6 interval=5 watch  # refresh every five seconds",
                    "mdr interval=0 watch  # notifications only",
                    "mdr json=on watch  # print events as JSON")
    print(f"mdr {name} - {description}\n\nusage:\n    mdr [option=value ...] {name}")
    print("\nGlobal options go before the command.\n\noptions:")
    print_keys(Options)
    print("\nexamples:")
    for example in examples:
        print(f"    {example}")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        split = next((i for i, a in enumerate(args) if "=" not in a), len(args))
        opts = apply(Options(device=os.environ.get("MDR_DEVICE", "")), args[:split])
        if not math.isfinite(opts.timeout) or opts.timeout <= 0:
            raise UsageError("timeout must be finite and positive")
        rest = args[split:]
        if not rest or rest[0].lower() in ("help", "-h", "--help", "/?"):
            print_usage()
            return 0 if rest else 2

        name = resolve(rest.pop(0), ["devices", *CONTEXTS, "watch", "help"], "context", "mdr help")
        if name == "help":
            print_usage()
        elif name in ("devices", "watch") and rest and rest[0].lower() == "help":
            print_standalone_help(name)
        elif name == "devices":
            cmd_devices(opts)
        elif name == "watch":
            cmd_watch(opts)
        else:
            ctx = CONTEXTS[name]
            if rest and "=" not in rest[0]:
                word = rest.pop(0)
                if ctx.write is None and word.lower() == "set":
                    raise UsageError(f"'{name}' is read-only")
                verb = resolve(word, [*context_verbs(ctx), "help"], "verb", f"mdr {name} help")
            else:
                verb = "set" if rest else "show"
            if verb == "set" and ctx.write is None:
                raise UsageError(f"'{name}' is read-only")
            if verb == "help":
                print_context_help(name, ctx)
            else:
                cmd_context(name, ctx, verb, rest, opts)
        return 0
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Unsupported as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except MDRError as e:
        print(f"error: {e}", file=sys.stderr)
        return {R.ERROR_INVALID_ARGUMENT: 2, R.ERROR_NOT_SUPPORTED: 3}.get(e.code, 1)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
