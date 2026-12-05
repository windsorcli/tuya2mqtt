import json
from pathlib import Path

import pytest

from tuya2mqtt import profiles
from tuya2mqtt.profiles import Catalog, Component, ProfileError, ValidationError

FIXTURES = Path(__file__).parent / "fixtures" / "tuya_local"

MAPPING = {
    "1": {"code": "switch_1", "type": "Boolean", "values": "{}"},
    "2": {
        "code": "temp_set",
        "type": "Integer",
        "values": json.dumps({"min": 0, "max": 1000, "scale": 1, "step": 5, "unit": "C"}),
    },
    "3": {"code": "mode", "type": "Enum", "values": {"range": ["a", "b"]}},
    "4": {"code": "note", "type": "String", "values": {}},
}


def test_mapping_profile_is_read_only() -> None:
    profile = profiles.profile_from_mapping(profiles.parse_mapping(MAPPING))
    assert profile is not None
    assert not any(e.writable for e in profile.entities)
    kinds = {e.dp: e.component for e in profile.entities}
    assert kinds[1] is Component.BINARY_SENSOR
    assert kinds[2] is Component.SENSOR
    assert kinds[3] is Component.SENSOR


def test_parse_mapping_is_total() -> None:
    assert profiles.parse_mapping("nope") == {}
    assert profiles.parse_mapping({"x": 1, "5": "bad"}) == {}


def test_fallback_is_disabled_by_default() -> None:
    profile = profiles.fallback_profile({1: True, 2: 5})
    assert profile.entities
    assert all(not e.enabled_by_default for e in profile.entities)


def test_vendored_fixtures_load() -> None:
    load = profiles.load_directory(FIXTURES)
    assert not load.errors
    assert {d.name for d in load.docs}


def test_builtin_profiles_load() -> None:
    load = profiles.load_builtin()
    assert not load.errors
    assert len(load.docs) >= 3


def test_selection_order() -> None:
    builtin = profiles.load_builtin().docs
    catalog = Catalog(builtin=builtin)
    by_cat = profiles.select_profile(catalog, device_id="d1", category="cz")
    assert by_cat.source == "builtin"
    by_map = profiles.select_profile(catalog, device_id="d1", category="cz", mapping=MAPPING)
    assert by_map.source != "builtin"
    none = profiles.select_profile(catalog, device_id="d1", reported={1: True})
    assert none.entities
    assert all(not e.enabled_by_default for e in none.entities)


def _writable_profile() -> profiles.Profile:
    doc = profiles.parse_profile(
        "name: t\nproduct_ids: [p1]\nentities:\n"
        "  - entity: switch\n    name: Power\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n"
        "  - entity: number\n    name: Level\n    dps:\n"
        "      - {id: 2, name: value, type: integer, range: {min: 0, max: 100}}\n",
        "test",
    )
    return profiles.build_profile(doc, {}, "user:product")


def test_validators() -> None:
    profile = _writable_profile()
    power = profile.entities[0]
    assert power.validate("ON") is True
    with pytest.raises(ValidationError):
        power.validate("on")
    level = profile.entities[1]
    assert level.validate("42") == 42
    for bad in ("101", "-1", "abc", "", "1e3"):
        with pytest.raises(ValidationError):
            level.validate(bad)


@pytest.mark.parametrize(
    "text",
    [
        "a: &x [1]\nb: *x\n",
        "name: !!python/object/apply:os.system [x]\n",
        "[" * 40 + "]" * 40,
        ":\n  - [",
        "",
        "- 1\n",
    ],
)
def test_untrusted_yaml_is_rejected(text: str) -> None:
    with pytest.raises(ProfileError):
        profiles.parse_profile(text, "t")


def test_oversize_file_is_rejected() -> None:
    with pytest.raises(ProfileError):
        profiles.parse_profile(b"#" * (profiles.MAX_FILE_BYTES + 1), "t")
