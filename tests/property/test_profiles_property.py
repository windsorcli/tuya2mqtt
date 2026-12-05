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
