from hypothesis import given
from hypothesis import strategies as st

from tuya2mqtt import profiles
from tuya2mqtt.profiles import Entity, ProfileError, ValidationError

KEY = r"[a-z0-9_]{1,64}"


@given(st.text(max_size=2000) | st.binary(max_size=2000))
def test_parse_profile_only_raises_profile_error(data: str | bytes) -> None:
    try:
        profiles.parse_profile(data, "fuzz")
    except ProfileError:
        pass


@given(st.text(max_size=200))
def test_slug_matches_key_pattern(text: str) -> None:
    import re

    out = profiles.slug(text)
    assert out == "" or re.fullmatch(KEY, out)


@given(
    st.one_of(
        st.none(),
        st.text(max_size=50),
        st.integers(),
        st.dictionaries(
            st.text(max_size=5), st.none() | st.integers() | st.text(max_size=5), max_size=5
        ),
    )
)
def test_parse_mapping_is_total(raw: object) -> None:
    assert isinstance(profiles.parse_mapping(raw), dict)


def _number(scale: int) -> Entity:
    doc = profiles.parse_profile(
        "name: t\nentities:\n  - entity: number\n    name: N\n    dps:\n"
        "      - id: 1\n        name: value\n        type: integer\n"
        "        range: {min: -100000, max: 100000}\n"
        f"        mapping: [{{scale: {10**scale}}}]\n",
        "t",
    )
    return profiles.build_profile(doc, {}, "t").entities[0]


@given(st.text(max_size=300))
def test_validate_never_leaks_other_errors(payload: str) -> None:
    entity = _number(1)
    try:
        entity.validate(payload)
    except ValidationError:
        pass


@given(st.integers(min_value=-100000, max_value=100000), st.sampled_from([0, 1, 2]))
def test_format_validate_round_trip(raw: int, scale: int) -> None:
    entity = _number(scale)
    assert entity.validate(entity.format(raw)) == raw


FIELD = st.sampled_from(["force", "step", "value", "dps_val", "optional", "conditions", "invert"])
SCALAR = st.none() | st.booleans() | st.integers(-5, 2000) | st.text(max_size=8)


@given(st.dictionaries(FIELD, SCALAR, max_size=5), st.dictionaries(FIELD, SCALAR, max_size=5))
def test_parse_profile_fuzzed_dp_fields(
    dp_fields: dict[str, object], entry: dict[str, object]
) -> None:
    import json

    text = json.dumps(
        {
            "entities": [
                {
                    "entity": "select",
                    "dps": [{"id": 1, "name": "option", **dp_fields, "mapping": [entry]}],
                }
            ]
        }
    )
    try:
        profiles.parse_profile(text, "fuzz")
    except ProfileError:
        pass


@given(
    st.dictionaries(
        st.integers(-5, 300),
        st.none() | st.booleans() | st.integers() | st.text(max_size=5),
        max_size=8,
    )
)
def test_select_profile_is_total(reported: dict[int, object]) -> None:
    doc = profiles.parse_profile(
        "name: t\nproducts: [{id: p1}]\nentities:\n  - entity: switch\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n",
        "t",
    )
    catalog = profiles.Catalog(vendored=(doc,))
    assert profiles.select_profile(catalog, device_id="d", product_id="p1", reported=reported)


@given(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=400) | st.binary()
)
def test_format_raises_only_format_error(raw: object) -> None:
    kinds = (profiles.DpType.BOOLEAN, profiles.DpType.INTEGER, profiles.DpType.ENUM)
    for dp_type in (*kinds, profiles.DpType.STRING, profiles.DpType.RAW):
        entity = Entity(
            key="k",
            dp=1,
            name="k",
            component=profiles.Component.SENSOR,
            dp_type=dp_type,
            options=("a",) if dp_type is profiles.DpType.ENUM else (),
        )
        try:
            out = entity.format(raw)
        except profiles.FormatError:
            continue
        assert len(out) <= profiles.MAX_PAYLOAD or dp_type is profiles.DpType.INTEGER


@given(st.text(max_size=80))
def test_device_id_pattern_matches_discovery(text: str) -> None:
    from tuya2mqtt.discovery import Device

    try:
        Device(text, "n")
        accepted = True
    except ValueError:
        accepted = False
    assert accepted == bool(profiles.DEVICE_ID_RE.fullmatch(text))
