"""Device profiles: the map from Tuya data points (DPs) to entities.

A profile comes from one source, chosen in this order. The first match wins and
profiles are never merged:

1. A user profile for the device ID.
2. A user profile for the product ID.
3. A vendored Tuya Local profile for the product ID. A profile whose DPs do not fit the
   DPs of the device is skipped with a warning.
4. A vendored Tuya Local profile whose DP set equals the DP set of the device.
5. A read-only profile made from the `tinytuya wizard` mapping of the device.
6. A built-in profile for the Tuya category code.
7. A read-only fallback profile made from the DPs that the device reports.

A user, vendored, or built-in profile MAY leave out the type and range of a DP.
The bridge then takes them from the wizard mapping of the device.

Profile files are untrusted input. The loader parses them with `yaml.safe_load`
after it checks size, depth, and aliases, and it validates every field.
A field that changes the meaning of a value and that the bridge cannot apply (`conditions`,
`constraint`, `invert`, `precision`) makes the file invalid.
"""

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Final

import yaml

log = logging.getLogger(__name__)

MAX_FILE_BYTES: Final = 256 * 1024
MAX_FILES: Final = 1024
MAX_YAML_EVENTS: Final = 50_000
MAX_YAML_DEPTH: Final = 12
MAX_ENTITIES: Final = 256
MAX_DPS_PER_ENTITY: Final = 32
MAX_OPTIONS: Final = 256
MAX_IDS: Final = 4096
MAX_MAPPING_DPS: Final = 256
MAX_TEXT: Final = 128
MAX_PAYLOAD: Final = 255
MAX_SCALE: Final = 9
_BOUND: Final = 10**12

DEVICE_ID_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_KEY_RE: Final = re.compile(r"[a-z0-9_]{1,64}")
_CLASS_RE: Final = re.compile(r"[a-z_][a-z0-9_]{0,31}")
_NUMBER_RE: Final = re.compile(r"-?[0-9]{1,15}(\.[0-9]{1,15})?")
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")


class ProfileError(ValueError):
    """A profile file or a profile value is not valid."""


class ValidationError(ValueError):
    """A `set` payload does not fit the DP of an entity."""


class FormatError(ValueError):
    """A DP value from the device does not fit the DP type of an entity."""


class DpType(StrEnum):
    """The type of a Tuya DP, as the bridge reads it."""

    BOOLEAN = "boolean"
    INTEGER = "integer"
    ENUM = "enum"
    STRING = "string"
    BITFIELD = "bitfield"
    RAW = "raw"


class Component(StrEnum):
    """The Home Assistant component of an entity."""

    SWITCH = "switch"
    BINARY_SENSOR = "binary_sensor"
    SENSOR = "sensor"
    NUMBER = "number"
    SELECT = "select"
    LIGHT = "light"


type DpValue = bool | int | str

_WRITABLE_TYPES: Final = frozenset({DpType.BOOLEAN, DpType.INTEGER, DpType.ENUM})
_WRITABLE_COMPONENTS: Final = frozenset({"switch", "number", "select"})
_SUPPORTED: Final = frozenset(c.value for c in Component)
_PRIMARY_DP: Final = {
    "switch": "switch",
    "binary_sensor": "sensor",
    "sensor": "sensor",
    "number": "value",
    "select": "option",
}
_TUYA_LOCAL_TYPES: Final = {
    "boolean": DpType.BOOLEAN,
    "integer": DpType.INTEGER,
    "string": DpType.STRING,
    "bitfield": DpType.BITFIELD,
    "hex": DpType.RAW,
    "base64": DpType.RAW,
    "json": DpType.RAW,
    "utf16b64": DpType.RAW,
    "enum": DpType.ENUM,
    "raw": DpType.RAW,
}
_WIZARD_TYPES: Final = {
    "boolean": DpType.BOOLEAN,
    "integer": DpType.INTEGER,
    "enum": DpType.ENUM,
    "string": DpType.STRING,
    "bitmap": DpType.BITFIELD,
    "bitfield": DpType.BITFIELD,
    "json": DpType.RAW,
    "raw": DpType.RAW,
}
_STATE_CLASSES: Final = frozenset({"measurement", "total", "total_increasing"})
_UNSUPPORTED_FIELDS: Final = ("conditions", "constraint", "invert", "precision")
_REPORTED_TYPES: Final = {
    DpType.BOOLEAN: (bool,),
    DpType.INTEGER: (int,),
    DpType.ENUM: (str,),
    DpType.STRING: (str,),
    DpType.BITFIELD: (int,),
    DpType.RAW: (int, str),
}


@dataclass(frozen=True)
class Entity:
    """One DP of a device, with its type, range, and Home Assistant hints."""

    key: str
    dp: int
    name: str
    component: Component
    dp_type: DpType
    writable: bool = False
    scale: int = 0
    step: int | None = None
    minimum: int | None = None
    maximum: int | None = None
    options: tuple[str, ...] = ()
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    entity_category: str | None = None
    enabled_by_default: bool = True
    force: bool = False
    remap: tuple[tuple[str, str], ...] = ()
    _cut_logged: list[bool] = field(default_factory=list, init=False, compare=False, repr=False)

    def validate(self, payload: str) -> DpValue:
        """Convert a `set` payload to the raw DP value.

        A boolean payload is `ON` or `OFF`. An integer payload is a plain decimal in
        display units; the method applies `scale` and checks `minimum`, `maximum`, and `step`.
        An enum payload is one of `options`; the method returns the matching raw value.

        Args:
            payload: The text of the MQTT `set` message.

        Returns:
            The value to send to the device.

        Raises:
            ValidationError: The entity is read-only, or the payload does not fit the DP.
        """
        if not self.writable:
            raise ValidationError("entity is read-only")
        if len(payload) > MAX_PAYLOAD:
            raise ValidationError("payload is too long")
        match self.dp_type:
            case DpType.BOOLEAN:
                if payload not in ("ON", "OFF"):
                    raise ValidationError("boolean payload must be ON or OFF")
                return payload == "ON"
            case DpType.INTEGER:
                return self._validate_integer(payload)
            case DpType.ENUM:
                if payload not in self.options:
                    raise ValidationError("payload is not one of the options")
                for raw, label in self.remap:
                    if label == payload:
                        return raw
                return payload
            case _:
                raise ValidationError("DP type is not writable")

    def _validate_integer(self, payload: str) -> int:
        if not _NUMBER_RE.fullmatch(payload):
            raise ValidationError("payload is not a plain decimal number")
        scaled = Decimal(payload).scaleb(self.scale)
        if scaled != scaled.to_integral_value():
            raise ValidationError("payload has too many decimal places")
        raw = int(scaled)
        if self.minimum is not None and raw < self.minimum:
            raise ValidationError("payload is below the minimum")
        if self.maximum is not None and raw > self.maximum:
            raise ValidationError("payload is above the maximum")
        if self.step is not None and self.step > 1 and (raw - (self.minimum or 0)) % self.step:
            raise ValidationError("payload is not a multiple of the step")
        return raw

    def format(self, raw: object) -> str:
        """Convert a raw DP value to the text of a state message.

        An integer is scaled by `scale`: raw 215 with scale 1 gives `21.5`. An enum with a
        `value` remap gives the label of the raw value. The method cuts a string, enum,
        bitfield, or raw value at `MAX_PAYLOAD` characters and logs the first cut.

        Raises:
            FormatError: The value has the wrong Python type for the DP type, or an enum
                value is not one of the options.
        """
        kind = type(raw).__name__
        match self.dp_type:
            case DpType.BOOLEAN:
                if not isinstance(raw, bool):
                    raise FormatError(f"expected a boolean, got {kind}")
                return "ON" if raw else "OFF"
            case DpType.INTEGER:
                if isinstance(raw, bool) or not isinstance(raw, int):
                    raise FormatError(f"expected an integer, got {kind}")
                return f"{Decimal(raw).scaleb(-self.scale):.{self.scale}f}"
            case _:
                if isinstance(raw, bool) or not isinstance(raw, (int, str)):
                    raise FormatError(f"expected a string or an integer, got {kind}")
                text = str(raw)
                if self.dp_type is DpType.ENUM:
                    return self._enum_label(text)
                return self._cut(text)

    def _enum_label(self, text: str) -> str:
        if self.remap:
            for raw, label in self.remap:
                if raw == text:
                    return label
            raise FormatError("enum value is not one of the options")
        if self.options and text not in self.options:
            raise FormatError("enum value is not one of the options")
        return self._cut(text)

    def _cut(self, text: str) -> str:
        if len(text) <= MAX_PAYLOAD:
            return text
        if not self._cut_logged:
            self._cut_logged.append(True)
            log.warning(
                "Value of DP %d (%s) has %d characters; the state message keeps %d",
                self.dp,
                self.key,
                len(text),
                MAX_PAYLOAD,
            )
        return text[:MAX_PAYLOAD]

    @property
    def display_minimum(self) -> Decimal | None:
        """The lowest value in display units, or None if the DP has no minimum."""
        return None if self.minimum is None else Decimal(self.minimum).scaleb(-self.scale)

    @property
    def display_maximum(self) -> Decimal | None:
        """The highest value in display units, or None if the DP has no maximum."""
        return None if self.maximum is None else Decimal(self.maximum).scaleb(-self.scale)

    @property
    def display_step(self) -> Decimal | None:
        """The step in display units, or None if the DP has no step."""
        return None if self.step is None else Decimal(self.step).scaleb(-self.scale)


@dataclass(frozen=True)
class Light:
    """A Home Assistant light made from a switch, a brightness, and a colour temperature DP."""

    key: str
    name: str
    switch: Entity
    brightness: Entity | None = None
    color_temp: Entity | None = None


@dataclass(frozen=True)
class Profile:
    """The entities of one device and the lights built from them."""

    name: str
    source: str
    entities: tuple[Entity, ...]
    lights: tuple[Light, ...] = ()

    def entity(self, key: str) -> Entity | None:
        """Return the entity with this key, or None."""
        return next((e for e in self.entities if e.key == key), None)

    def entities_for_dp(self, dp: int) -> tuple[Entity, ...]:
        """Return every entity that reads this DP."""
        return tuple(e for e in self.entities if e.dp == dp)

    @property
    def light_members(self) -> frozenset[str]:
        """The keys of the entities that belong to a light. Discovery skips these."""
        keys: set[str] = set()
        for light in self.lights:
            keys.add(light.switch.key)
            for member in (light.brightness, light.color_temp):
                if member is not None:
                    keys.add(member.key)
        return frozenset(keys)

    @property
    def forced_dps(self) -> frozenset[int]:
        """The DPs that the profile marks `force`. The device sends these only on request."""
        return frozenset(e.dp for e in self.entities if e.force)


@dataclass(frozen=True)
class MappingDp:
    """One DP from the `mapping` of a wizard device entry."""

    dp: int
    code: str
    dp_type: DpType
    scale: int = 0
    step: int | None = None
    minimum: int | None = None
    maximum: int | None = None
    options: tuple[str, ...] = ()
    unit: str | None = None


@dataclass(frozen=True)
class DpSpec:
    """One DP of an entity in a profile file. A None field takes its value from the mapping."""

    dp: int
    name: str
    dp_type: DpType | None
    readonly: bool
    scale: int | None
    minimum: int | None
    maximum: int | None
    options: tuple[str, ...]
    unit: str | None
    state_class: str | None
    step: int | None = None
    force: bool = False
    optional: bool = False
    remap: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class EntitySpec:
    """One entity of a profile file, before the bridge joins it with the device mapping."""

    entity: str
    name: str | None
    hint: str | None
    device_class: str | None
    category: str | None
    dps: tuple[DpSpec, ...]


@dataclass(frozen=True)
class ProfileDoc:
    """A parsed and validated profile file."""

    name: str
    product_ids: frozenset[str]
    device_ids: frozenset[str]
    categories: frozenset[str]
    entities: tuple[EntitySpec, ...]
    source: str = ""

    @property
    def dp_specs(self) -> dict[int, tuple[DpSpec, ...]]:
        """The DP specs of all entities, grouped by DP ID."""
        out: dict[int, list[DpSpec]] = {}
        for entity in self.entities:
            for dp in entity.dps:
                out.setdefault(dp.dp, []).append(dp)
        return {dp: tuple(specs) for dp, specs in out.items()}

    def fits(self, reported: Mapping[int, object], *, exact: bool) -> bool:
        """Say whether the DPs of the device match the DPs of this profile.

        Every DP that is not optional must be present with a value of the DP type. If `exact`
        is true, the device must not report a DP that the profile lacks.
        """
        specs = self.dp_specs
        if not specs:
            return False
        for dp, group in specs.items():
            if dp not in reported:
                if all(not s.optional for s in group):
                    return False
                continue
            if not all(_value_fits(s.dp_type, reported[dp]) for s in group):
                return False
        return not exact or set(reported) <= set(specs)


@dataclass(frozen=True)
class Catalog:
    """The loaded profile files, grouped by source."""

    user: tuple[ProfileDoc, ...] = ()
    vendored: tuple[ProfileDoc, ...] = ()
    builtin: tuple[ProfileDoc, ...] = ()


@dataclass(frozen=True)
class DirectoryLoad:
    """The profiles of one directory and one message for each file that failed."""

    docs: tuple[ProfileDoc, ...]
    errors: tuple[str, ...] = field(default=())


def _value_fits(dp_type: DpType | None, value: object) -> bool:
    if dp_type is None:
        return True
    if isinstance(value, bool) and dp_type is not DpType.BOOLEAN:
        return False
    return isinstance(value, _REPORTED_TYPES[dp_type])


def slug(text: str) -> str:
    """Return `text` as a lowercase topic key part of at most 48 characters."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48]


def _title(text: str) -> str:
    return text.replace("_", " ").strip().capitalize()[:MAX_TEXT]


class _Keys:
    """Hands out entity keys that are unique within one profile."""

    def __init__(self) -> None:
        self._used: set[str] = set()

    def take(self, hint: str, dp: int) -> str:
        base = slug(hint) or f"dp{dp}"
        if base.startswith("diag_"):
            base = f"dp_{base}"
        key = base if base not in self._used else f"{base}_{dp}"
        n = 1
        while key in self._used:
            n += 1
            key = f"{base}_{dp}_{n}"
        self._used.add(key)
        return key


def _load_yaml(text: str) -> object:
    depth = 0
    events = 0
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            events += 1
            if events > MAX_YAML_EVENTS:
                raise ProfileError("YAML has too many nodes")
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
                raise ProfileError("YAML anchors and aliases are not allowed")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > MAX_YAML_DEPTH:
                    raise ProfileError("YAML nests too deeply")
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        return yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        if isinstance(exc, ProfileError):
            raise
        raise ProfileError(f"YAML is not valid: {type(exc).__name__}") from exc


def _map(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ProfileError(f"{where} must be a mapping with text keys")
    return value


def _list(value: object, where: str, limit: int) -> list[object]:
    if not isinstance(value, list):
        raise ProfileError(f"{where} must be a list")
    if len(value) > limit:
        raise ProfileError(f"{where} has more than {limit} items")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
        raise ProfileError(f"{where} must be text of 1 to {MAX_TEXT} characters")
    if _CONTROL_RE.search(value):
        raise ProfileError(f"{where} has a control character")
    return value


def _int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > _BOUND:
        raise ProfileError(f"{where} must be an integer")
    return value


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise ProfileError(f"{where} must be true or false")
    return value


def _word(value: object, where: str) -> str:
    text = _text(value, where)
    if not _CLASS_RE.fullmatch(text):
        raise ProfileError(f"{where} must use lowercase letters, digits, and underscores")
    return text


def _id_set(value: object, where: str, *, products: bool = False) -> frozenset[str]:
    items = _list(value, where, MAX_IDS)
    out: set[str] = set()
    for item in items:
        value = _map(item, where).get("id") if products else item
        if not isinstance(value, str) or not DEVICE_ID_RE.fullmatch(value):
            raise ProfileError(f"{where} has an item that is not a valid ID")
        out.add(value)
    return frozenset(out)


def _scale_exponent(divisor: int) -> int:
    exponent = round(math.log10(divisor)) if divisor > 0 else -1
    if exponent < 0 or exponent > MAX_SCALE or 10**exponent != divisor:
        return -1
    return exponent


def _reject_unsupported(item: dict[str, object], where: str) -> None:
    for name in _UNSUPPORTED_FIELDS:
        if name in item:
            raise ProfileError(f"{where}.{name} is not supported")


def _parse_mapping_entries(
    raw: object, where: str, dp_type: DpType | None
) -> tuple[int | None, int | None, tuple[str, ...], tuple[tuple[str, str], ...]]:
    scale: int | None = None
    step: int | None = None
    pairs: list[tuple[str, str]] = []
    remapped = False
    for index, entry in enumerate(_list(raw, where, MAX_OPTIONS)):
        mapped = _map(entry, f"{where}[{index}]")
        _reject_unsupported(mapped, f"{where}[{index}]")
        if "scale" in mapped:
            scale = _scale_exponent(_int(mapped["scale"], f"{where}[{index}].scale"))
        if "step" in mapped:
            step = _int(mapped["step"], f"{where}[{index}].step")
            if step < 1:
                raise ProfileError(f"{where}[{index}].step must be 1 or more")
        value = mapped.get("dps_val")
        if dp_type is DpType.BOOLEAN and "value" in mapped:
            raise ProfileError(
                f"{where}[{index}].value remaps a boolean DP, which is not supported"
            )
        if isinstance(mapped.get("value"), str) and isinstance(value, str):
            if dp_type not in (None, DpType.ENUM, DpType.STRING):
                raise ProfileError(f"{where}[{index}].value is allowed only for enum DPs")
            label = _text(mapped["value"], f"{where}[{index}].value")
            remapped = remapped or label != value
            pairs.append((_text(value, f"{where}[{index}].dps_val"), label))
        elif isinstance(value, (str, int)) and not isinstance(value, bool):
            text = _text(str(value), f"{where}[{index}].dps_val")
            pairs.append((text, text))
    labels = tuple(dict.fromkeys(label for _, label in pairs))
    if remapped and len({r for r, _ in pairs}) != len(pairs):
        raise ProfileError(f"{where} maps one raw value twice")
    return scale, step, labels, tuple(pairs) if remapped else ()


def _parse_dp(raw: object, where: str) -> DpSpec:
    item = _map(raw, where)
    _reject_unsupported(item, where)
    dp_type: DpType | None = None
    if "type" in item:
        word = _text(item["type"], f"{where}.type")
        if word not in _TUYA_LOCAL_TYPES:
            raise ProfileError(f"{where}.type {word} is not a supported DP type")
        dp_type = _TUYA_LOCAL_TYPES[word]
    minimum = maximum = None
    if "range" in item:
        bounds = _map(item["range"], f"{where}.range")
        minimum = _int(bounds["min"], f"{where}.range.min") if "min" in bounds else None
        maximum = _int(bounds["max"], f"{where}.range.max") if "max" in bounds else None
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ProfileError(f"{where}.range has a minimum above its maximum")
    scale, step, options, remap = _parse_mapping_entries(
        item.get("mapping", []), f"{where}.mapping", dp_type
    )
    state_class = item.get("class")
    if state_class is not None and state_class not in _STATE_CLASSES:
        state_class = None
    unit = _text(item["unit"], f"{where}.unit") if "unit" in item else None
    return DpSpec(
        dp=_int(item.get("id"), f"{where}.id"),
        name=_word(item.get("name"), f"{where}.name"),
        dp_type=dp_type,
        readonly=_bool(item["readonly"], f"{where}.readonly") if "readonly" in item else False,
        scale=scale,
        minimum=minimum,
        maximum=maximum,
        options=options,
        unit=unit,
        state_class=state_class if isinstance(state_class, str) else None,
        step=step,
        force=_bool(item["force"], f"{where}.force") if "force" in item else False,
        optional=_bool(item["optional"], f"{where}.optional") if "optional" in item else False,
        remap=remap,
    )


def _parse_entity(raw: object, where: str) -> EntitySpec:
    item = _map(raw, where)
    _reject_unsupported(item, where)
    name = _text(item["name"], f"{where}.name") if "name" in item else None
    translation = item.get("translation_key")
    hint = _word(translation, f"{where}.translation_key") if translation is not None else None
    device_class = _word(item["class"], f"{where}.class") if "class" in item else None
    category = _word(item["category"], f"{where}.category") if "category" in item else None
    dps = tuple(
        _parse_dp(d, f"{where}.dps[{i}]")
        for i, d in enumerate(_list(item.get("dps", []), f"{where}.dps", MAX_DPS_PER_ENTITY))
    )
    return EntitySpec(
        entity=_word(item.get("entity"), f"{where}.entity"),
        name=name,
        hint=hint,
        device_class=device_class,
        category=category,
        dps=dps,
    )


def parse_profile(text: str | bytes, source: str = "") -> ProfileDoc:
    """Parse and validate one profile file.

    The function treats the text as untrusted. It rejects YAML aliases, anchors, tags that
    build Python objects, nesting deeper than `MAX_YAML_DEPTH`, and files above the size limits.

    Args:
        text: The file content.
        source: A label for logs and for `ProfileDoc.source`, usually the file name.

    Raises:
        ProfileError: The file is not valid UTF-8 YAML or does not match the schema.
    """
    if len(text) > MAX_FILE_BYTES:
        raise ProfileError("profile file is too large")
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProfileError("profile file is not UTF-8") from exc
    doc = _map(_load_yaml(text), "profile")
    entities = tuple(
        _parse_entity(e, f"entities[{i}]")
        for i, e in enumerate(_list(doc.get("entities", []), "entities", MAX_ENTITIES))
    )
    return ProfileDoc(
        name=_text(doc.get("name", "Unnamed profile"), "name"),
        product_ids=_id_set(doc.get("products", []), "products", products=True),
        device_ids=_id_set(doc.get("device_ids", []), "device_ids"),
        categories=_id_set(doc.get("categories", []), "categories"),
        entities=entities,
        source=source,
    )


def load_directory(path: Path) -> DirectoryLoad:
    """Load every `.yaml` and `.yml` file of a directory, in name order.

    The function does not raise. It returns one error message for each file that fails.
    """
    docs: list[ProfileDoc] = []
    errors: list[str] = []
    try:
        names = sorted(p for p in path.iterdir() if p.suffix in (".yaml", ".yml"))
    except OSError as exc:
        return DirectoryLoad((), (f"{path}: {exc.strerror}",))
    if len(names) > MAX_FILES:
        return DirectoryLoad((), (f"{path}: more than {MAX_FILES} profile files",))
    for file in names:
        if file.name.startswith(".") or not file.is_file():
            continue
        try:
            with file.open("rb") as handle:
                data = handle.read(MAX_FILE_BYTES + 1)
            docs.append(parse_profile(data, source=file.name))
        except (OSError, ProfileError) as exc:
            errors.append(f"{file.name}: {exc}")
    return DirectoryLoad(tuple(docs), tuple(errors))


def load_builtin() -> DirectoryLoad:
    """Load the profiles that ship with the bridge."""
    root = resources.files("tuya2mqtt") / "profiles_data" / "builtin"
    with resources.as_file(root) as path:
        return load_directory(path)


def load_catalog(profiles_dir: Path | None = None, vendored_dir: Path | None = None) -> Catalog:
    """Load the built-in, vendored, and user profiles.

    Args:
        profiles_dir: The directory of user profiles, or None.
        vendored_dir: The directory of Tuya Local profiles, or None. A bad file here is
            logged and skipped.

    Raises:
        ProfileError: A built-in or user profile file is not valid.
    """
    parts: list[tuple[str, DirectoryLoad]] = [("built-in", load_builtin())]
    if vendored_dir is not None:
        parts.append(("vendored", load_directory(vendored_dir)))
        if not (vendored_dir / "LICENSE.md").is_file():
            log.warning("vendored profile directory %s has no LICENSE.md", vendored_dir)
    if profiles_dir is not None:
        parts.append(("user", load_directory(profiles_dir)))
    for label, loaded in parts:
        if loaded.errors and label != "vendored":
            raise ProfileError(f"{label} profiles: " + "; ".join(loaded.errors))
        for message in loaded.errors:
            log.warning("vendored profile skipped: %s", message)
    by_label = dict(parts)
    return Catalog(
        user=by_label["user"].docs if "user" in by_label else (),
        vendored=by_label["vendored"].docs if "vendored" in by_label else (),
        builtin=by_label["built-in"].docs,
    )


def _wizard_values(raw: object) -> dict[str, object]:
    if isinstance(raw, str) and len(raw) <= MAX_FILE_BYTES:
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _opt_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > _BOUND:
        return None
    return value


def parse_mapping(raw: object) -> dict[int, MappingDp]:
    """Read the `mapping` of a wizard device entry. Skip each DP that is not usable."""
    if not isinstance(raw, dict):
        return {}
    out: dict[int, MappingDp] = {}
    for key, item in list(raw.items())[:MAX_MAPPING_DPS]:
        if not isinstance(item, dict) or not isinstance(key, (str, int)):
            continue
        try:
            dp = int(key)
        except ValueError:
            continue
        code, kind = item.get("code"), item.get("type")
        if not isinstance(code, str) or not isinstance(kind, str) or dp < 0 or dp > _BOUND:
            continue
        dp_type = _WIZARD_TYPES.get(kind.lower())
        if dp_type is None:
            continue
        values = _wizard_values(item.get("values"))
        scale = _opt_int(values.get("scale")) or 0
        step = _opt_int(values.get("step"))
        options: tuple[str, ...] = ()
        listed = values.get("range")
        if isinstance(listed, list):
            options = tuple(
                dict.fromkeys(
                    v[:MAX_TEXT] for v in listed[:MAX_OPTIONS] if isinstance(v, str) and v
                )
            )
        unit = values.get("unit")
        out[dp] = MappingDp(
            dp=dp,
            code=code[:MAX_TEXT],
            dp_type=dp_type,
            scale=scale if 0 <= scale <= MAX_SCALE else 0,
            step=step if step is not None and step > 0 else None,
            minimum=_opt_int(values.get("min")),
            maximum=_opt_int(values.get("max")),
            options=options,
            unit=unit[:MAX_TEXT] if isinstance(unit, str) and unit else None,
        )
    return out


def _read_only_component(dp_type: DpType) -> Component:
    return Component.BINARY_SENSOR if dp_type is DpType.BOOLEAN else Component.SENSOR


def profile_from_mapping(mapping: Mapping[int, MappingDp]) -> Profile | None:
    """Make a read-only profile from the wizard mapping. Return None if it has no DPs."""
    keys = _Keys()
    entities = tuple(
        Entity(
            key=keys.take(m.code, m.dp),
            dp=m.dp,
            name=_title(m.code),
            component=_read_only_component(m.dp_type),
            dp_type=m.dp_type,
            scale=m.scale,
            step=m.step,
            minimum=m.minimum,
            maximum=m.maximum,
            options=m.options,
            unit=m.unit,
        )
        for _, m in sorted(mapping.items())
    )
    return Profile("Tuya mapping", "mapping", entities) if entities else None


def fallback_profile(reported: Mapping[int, object]) -> Profile:
    """Make a read-only profile, disabled by default, from the DPs that a device reports."""
    entities: list[Entity] = []
    for dp, value in sorted(reported.items())[:MAX_MAPPING_DPS]:
        if isinstance(value, bool):
            dp_type = DpType.BOOLEAN
        elif isinstance(value, int):
            dp_type = DpType.INTEGER
        elif isinstance(value, str):
            dp_type = DpType.STRING
        else:
            continue
        entities.append(
            Entity(
                key=f"dp{dp}",
                dp=dp,
                name=f"DP {dp}",
                component=_read_only_component(dp_type),
                dp_type=dp_type,
                enabled_by_default=False,
            )
        )
    return Profile("Fallback", "fallback", tuple(entities))


@dataclass(frozen=True)
class _Shape:
    dp_type: DpType
    scale: int
    step: int | None
    minimum: int | None
    maximum: int | None
    options: tuple[str, ...]
    remap: tuple[tuple[str, str], ...]
    unit: str | None


def _resolve(dp: DpSpec, mapped: MappingDp | None) -> _Shape | None:
    dp_type = dp.dp_type or (mapped.dp_type if mapped else None)
    if dp_type is None:
        return None
    if dp.scale is not None and dp.scale < 0:
        return None
    return _Shape(
        dp_type=dp_type,
        scale=dp.scale if dp.scale is not None else (mapped.scale if mapped else 0),
        step=dp.step if dp.step is not None else (mapped.step if mapped else None),
        minimum=dp.minimum if dp.minimum is not None else (mapped.minimum if mapped else None),
        maximum=dp.maximum if dp.maximum is not None else (mapped.maximum if mapped else None),
        options=dp.options or (mapped.options if mapped else ()),
        remap=dp.remap if dp.options else (),
        unit=dp.unit or (mapped.unit if mapped else None),
    )


def _primary(spec: EntitySpec) -> DpSpec | None:
    wanted = _PRIMARY_DP.get(spec.entity)
    return next((d for d in spec.dps if d.name == wanted), spec.dps[0] if spec.dps else None)


def _build_entity(
    spec: EntitySpec,
    dp: DpSpec,
    shape: _Shape,
    keys: _Keys,
    *,
    key_hint: str | None = None,
    name: str | None = None,
    force_writable: bool = False,
) -> Entity | None:
    kind = spec.entity
    dp_type = shape.dp_type
    if kind == "select" and dp_type is DpType.STRING and shape.options:
        dp_type = DpType.ENUM
    needs = {"switch": DpType.BOOLEAN, "binary_sensor": DpType.BOOLEAN}
    needs |= {"number": DpType.INTEGER, "select": DpType.ENUM}
    if kind in needs and needs[kind] is not dp_type:
        return None
    if shape.remap and dp_type is not DpType.ENUM:
        return None
    writable = (kind in _WRITABLE_COMPONENTS or force_writable) and not dp.readonly
    if writable and dp_type not in _WRITABLE_TYPES:
        return None
    if writable and dp_type is DpType.INTEGER and (shape.minimum is None or shape.maximum is None):
        return None
    if writable and dp_type is DpType.ENUM and not shape.options:
        return None
    if writable:
        component = {
            DpType.BOOLEAN: Component.SWITCH,
            DpType.INTEGER: Component.NUMBER,
            DpType.ENUM: Component.SELECT,
        }[dp_type]
    else:
        component = _read_only_component(dp_type)
    category = spec.category if spec.category in ("config", "diagnostic") else None
    if not writable and category == "config":
        category = None
    hint = key_hint or spec.name or spec.hint or dp.name
    return Entity(
        key=keys.take(hint, dp.dp),
        dp=dp.dp,
        name=name or (spec.name or _title(spec.hint or dp.name)),
        component=component,
        dp_type=dp_type,
        writable=writable,
        scale=shape.scale,
        step=shape.step,
        minimum=shape.minimum,
        maximum=shape.maximum,
        options=shape.options if dp_type is DpType.ENUM else (),
        unit=shape.unit,
        device_class=spec.device_class,
        state_class=dp.state_class,
        entity_category=category,
        force=dp.force,
        remap=shape.remap if dp_type is DpType.ENUM else (),
    )


def _present(dp: DpSpec | None, reported: Mapping[int, object]) -> DpSpec | None:
    return None if dp is not None and dp.optional and dp.dp not in reported else dp


def _build_light(
    spec: EntitySpec,
    mapping: Mapping[int, MappingDp],
    keys: _Keys,
    reported: Mapping[int, object] | None,
) -> tuple[list[Entity], Light] | None:
    by_name = {d.name: d for d in spec.dps}
    switch_dp, bright_dp = by_name.get("switch"), by_name.get("brightness")
    temp_dp = by_name.get("color_temp")
    if reported:
        bright_dp = _present(bright_dp, reported)
        temp_dp = _present(temp_dp, reported)
    if switch_dp is None:
        return None
    base = spec.name or spec.hint or "light"
    sw_shape = _resolve(switch_dp, mapping.get(switch_dp.dp))
    if sw_shape is None or sw_shape.dp_type is not DpType.BOOLEAN:
        return None
    switch = _build_entity(
        spec, switch_dp, sw_shape, keys, key_hint=f"{base}_switch", force_writable=True
    )
    if switch is None or not switch.writable:
        return None
    brightness = _light_level(spec, bright_dp, mapping, keys, f"{base}_brightness")
    color_temp = _light_level(spec, temp_dp, mapping, keys, f"{base}_color_temp")
    if color_temp is not None and (color_temp.minimum or 0) >= (color_temp.maximum or 0):
        color_temp = None
    members = [switch] + [m for m in (brightness, color_temp) if m is not None]
    light = Light(
        key=keys.take(base, switch_dp.dp),
        name=spec.name or _title(spec.hint or "light"),
        switch=switch,
        brightness=brightness,
        color_temp=color_temp,
    )
    return members, light


def _light_level(
    spec: EntitySpec,
    dp: DpSpec | None,
    mapping: Mapping[int, MappingDp],
    keys: _Keys,
    key_hint: str,
) -> Entity | None:
    if dp is None:
        return None
    shape = _resolve(dp, mapping.get(dp.dp))
    if shape is None or shape.dp_type is not DpType.INTEGER:
        return None
    entity = _build_entity(spec, dp, shape, keys, key_hint=key_hint, force_writable=True)
    return entity if entity is not None and entity.writable else None


def build_profile(
    doc: ProfileDoc,
    mapping: Mapping[int, MappingDp],
    source: str,
    reported: Mapping[int, object] | None = None,
) -> Profile:
    """Make a profile from a profile file. Skip each entity that the bridge cannot support.

    If `reported` has DPs, skip each entity whose DPs are all optional and not reported.
    A light drops each optional level DP that is not in it.
    """
    keys = _Keys()
    entities: list[Entity] = []
    lights: list[Light] = []
    for spec in doc.entities:
        if reported and spec.dps and all(d.optional and d.dp not in reported for d in spec.dps):
            continue
        if spec.entity not in _SUPPORTED:
            log.warning("profile entity skipped: unsupported type %s", spec.entity)
            continue
        if spec.entity == "light":
            built = _build_light(spec, mapping, keys, reported)
            if built is None:
                log.warning("profile entity skipped: light needs a switch DP")
                continue
            entities.extend(built[0])
            lights.append(built[1])
            continue
        dp = _primary(spec)
        shape = _resolve(dp, mapping.get(dp.dp)) if dp else None
        entity = _build_entity(spec, dp, shape, keys) if dp and shape else None
        if entity is None:
            log.warning("profile entity skipped: %s does not fit its DP", spec.entity)
            continue
        entities.append(entity)
    return Profile(doc.name, source, tuple(entities), tuple(lights))


def _first(docs: Iterable[ProfileDoc], match: str, field_name: str) -> list[ProfileDoc]:
    return [d for d in docs if match in getattr(d, field_name)]


def _vendored_by_product(
    docs: Iterable[ProfileDoc], product_id: str, reported: Mapping[int, object] | None
) -> list[ProfileDoc]:
    matches = _first(docs, product_id, "product_ids") if product_id else []
    if not reported:
        return matches[:1]
    fitting = [d for d in matches if d.fits(reported, exact=False)]
    if matches and not fitting:
        log.warning(
            "Vendored profile %s matches product %s but its DPs do not fit the DPs of the device",
            matches[0].name,
            product_id,
        )
    return fitting[:1]


def _vendored_by_dps(
    docs: Iterable[ProfileDoc], reported: Mapping[int, object]
) -> list[ProfileDoc]:
    fitting = [d for d in docs if d.fits(reported, exact=True)]
    return sorted(fitting, key=lambda d: -len(d.dp_specs))[:1]


def select_profile(
    catalog: Catalog,
    *,
    device_id: str,
    product_id: str | None = None,
    category: str | None = None,
    mapping: object = None,
    reported: Mapping[int, object] | None = None,
) -> Profile:
    """Pick the profile of a device by the order in the module docstring.

    `reported` holds the DPs of the device. If it is empty or None, the vendored profile
    of the product ID is used without a check of its DPs, and the DP set step is skipped.
    """
    parsed = parse_mapping(mapping)
    candidates: list[tuple[str, list[ProfileDoc]]] = [
        ("user:device", _first(catalog.user, device_id, "device_ids")),
        ("user:product", _first(catalog.user, product_id or "", "product_ids")),
        ("vendored", _vendored_by_product(catalog.vendored, product_id or "", reported)),
        ("vendored:dps", _vendored_by_dps(catalog.vendored, reported) if reported else []),
    ]
    for source, docs in candidates:
        for doc in docs[:1]:
            profile = build_profile(doc, parsed, source, reported)
            if profile.entities:
                return profile
    from_mapping = profile_from_mapping(parsed)
    if from_mapping is not None:
        return from_mapping
    for doc in _first(catalog.builtin, category or "", "categories")[:1]:
        profile = build_profile(doc, parsed, "builtin", reported)
        if profile.entities:
            return profile
    return fallback_profile(reported or {})
