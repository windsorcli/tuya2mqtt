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


def _doc(entities: str, name: str = "t") -> profiles.ProfileDoc:
    return profiles.parse_profile(
        f"name: {name}\nproducts: [{{id: p1}}]\nentities:\n{entities}", "t"
    )


SWITCH_FORCE = (
    "  - entity: switch\n    name: Power\n    dps:\n"
    "      - {id: 1, name: switch, type: boolean, force: true}\n"
)


def test_force_is_read() -> None:
    profile = profiles.build_profile(_doc(SWITCH_FORCE), {}, "t")
    assert profile.entities[0].force
    assert profile.forced_dps == frozenset({1})


@pytest.mark.parametrize(
    "field", ["conditions: []", "constraint: x", "invert: true", "precision: 2"]
)
def test_unsupported_fields_are_rejected(field: str) -> None:
    for place in ("dp", "mapping"):
        dp = f"      - {{id: 1, name: sensor, type: integer, {field}}}\n"
        if place == "mapping":
            dp = f"      - {{id: 1, name: sensor, type: integer, mapping: [{{{field}}}]}}\n"
        with pytest.raises(ProfileError, match="not supported"):
            _doc("  - entity: sensor\n    dps:\n" + dp)


def test_unixtime_names_the_type() -> None:
    with pytest.raises(ProfileError, match="unixtime"):
        _doc("  - entity: sensor\n    dps:\n      - {id: 1, name: sensor, type: unixtime}\n")


def test_boolean_value_remap_is_rejected() -> None:
    text = (
        "  - entity: switch\n    dps:\n      - id: 1\n        name: switch\n        type: boolean\n"
        "        mapping: [{dps_val: true, value: false}]\n"
    )
    with pytest.raises(ProfileError):
        _doc(text)


SELECT = (
    "  - entity: select\n    name: Mode\n    dps:\n      - id: 3\n        name: option\n"
    "        type: string\n        mapping:\n"
    "          - {dps_val: '0', value: eco}\n          - {dps_val: '1', value: boost}\n"
    "          - {dps_val: eco, value: eco}\n"
)


def test_value_remap_round_trip() -> None:
    entity = profiles.build_profile(_doc(SELECT), {}, "t").entities[0]
    assert entity.options == ("eco", "boost")
    assert entity.format("1") == "boost"
    assert entity.validate("boost") == "1"
    assert entity.validate("eco") == "0"
    with pytest.raises(profiles.FormatError):
        entity.format("9")


def test_step_is_read() -> None:
    text = (
        "  - entity: number\n    name: N\n    dps:\n      - id: 2\n        name: value\n"
        "        type: integer\n        range: {min: 0, max: 100}\n        mapping: [{step: 5}]\n"
    )
    entity = profiles.build_profile(_doc(text), {}, "t").entities[0]
    assert entity.step == 5
    with pytest.raises(ValidationError):
        entity.validate("3")


def test_format_rejects_unexpected_types() -> None:
    profile = _writable_profile()
    power, level = profile.entities
    for bad in (0, 1, "true", None, 1.0):
        with pytest.raises(profiles.FormatError):
            power.format(bad)
    for bad in (True, 1.5, "7", None):
        with pytest.raises(profiles.FormatError):
            level.format(bad)


def test_enum_outside_options_is_an_error() -> None:
    entity = profiles.build_profile(_doc(SELECT.replace("value: boost", "value: eco2")), {}, "t")
    assert entity.entities[0].options
    plain = profiles.Entity(
        key="m",
        dp=1,
        name="m",
        component=Component.SENSOR,
        dp_type=profiles.DpType.ENUM,
        options=("a", "b"),
    )
    assert plain.format("a") == "a"
    with pytest.raises(profiles.FormatError):
        plain.format("c")


def test_long_value_is_cut_and_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    entity = profiles.Entity(
        key="blob", dp=9, name="b", component=Component.SENSOR, dp_type=profiles.DpType.RAW
    )
    with caplog.at_level("WARNING", logger="tuya2mqtt.profiles"):
        assert len(entity.format("x" * 400)) == profiles.MAX_PAYLOAD
        entity.format("y" * 400)
    assert len([r for r in caplog.records if "blob" in r.getMessage()]) == 1
    assert entity.format("short") == "short"


LIGHT = (
    "  - entity: light\n    name: Lamp\n    dps:\n"
    "      - {id: 1, name: switch, type: boolean}\n"
    "      - {id: 2, name: brightness, type: integer, range: {min: 10, max: 1000}}\n"
    "      - {id: 3, name: color_temp, type: integer, range: {min: 0, max: 1000}}\n"
)


def test_light_has_color_temp() -> None:
    profile = profiles.build_profile(_doc(LIGHT), {}, "t")
    light = profile.lights[0]
    assert light.color_temp is not None
    assert light.color_temp.key in profile.light_members


DPS_DOC = (
    "  - entity: switch\n    name: Power\n    dps:\n"
    "      - {id: 1, name: switch, type: boolean}\n"
    "      - {id: 9, name: x, type: integer, optional: true}\n"
)


def test_dp_set_match(caplog: pytest.LogCaptureFixture) -> None:
    doc = profiles.parse_profile(f"name: dps\nentities:\n{DPS_DOC}", "d.yaml")
    other = profiles.parse_profile(f"name: o\nproducts: [{{id: p1}}]\nentities:\n{DPS_DOC}", "o")
    catalog = Catalog(vendored=(doc,))
    hit = profiles.select_profile(catalog, device_id="d", product_id="zz", reported={1: True})
    assert hit.source == "vendored:dps"
    miss = profiles.select_profile(catalog, device_id="d", reported={1: True, 2: 5})
    assert miss.source == "fallback"
    wrong = profiles.select_profile(catalog, device_id="d", reported={1: 5})
    assert wrong.source == "fallback"
    with caplog.at_level("WARNING", logger="tuya2mqtt.profiles"):
        mismatch = profiles.select_profile(
            Catalog(vendored=(other,)), device_id="d", product_id="p1", reported={1: 5}
        )
    assert mismatch.source == "fallback"
    assert "matches product p1" in caplog.text
    unchecked = profiles.select_profile(Catalog(vendored=(other,)), device_id="d", product_id="p1")
    assert unchecked.source == "vendored"


def test_bad_mapping_still_selects_a_profile() -> None:
    catalog = Catalog(builtin=profiles.load_builtin().docs)
    for bad in (None, "x", {"1": 5}, [1]):
        profile = profiles.select_profile(catalog, device_id="d", category="cz", mapping=bad)
        assert profile.entities


def test_device_id_pattern_is_shared() -> None:
    from tuya2mqtt.discovery import Device

    assert profiles.DEVICE_ID_RE.fullmatch("bf1234")
    assert not profiles.DEVICE_ID_RE.fullmatch("a.b")
    with pytest.raises(ValueError):
        Device("a.b", "x")


def test_vendored_notice_is_present() -> None:
    notice = (FIXTURES / "LICENSE.md").read_text()
    assert "Copyright 2018 Nik Rolls" in notice
    assert "ACKNOWLEDGEMENTS.md" in notice
    assert "ACKNOWLEDGEMENTS.md" in (FIXTURES / "UPSTREAM").read_text()


def test_missing_license_is_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="tuya2mqtt.profiles"):
        profiles.load_catalog(vendored_dir=tmp_path)
    assert "no LICENSE.md" in caplog.text


def _builtin() -> Catalog:
    return Catalog(builtin=profiles.load_builtin().docs)


def test_power_strip_category_gets_two_outlets() -> None:
    reported = {1: False, 2: True, 9: 0, 10: 0}
    profile = profiles.select_profile(_builtin(), device_id="d", category="pc", reported=reported)
    assert profile.source == "builtin"
    assert [(e.dp, e.component, e.writable) for e in profile.entities] == [
        (1, Component.SWITCH, True),
        (2, Component.SWITCH, True),
    ]
    assert len({e.key for e in profile.entities}) == 2


def test_absent_optional_outlet_is_not_built() -> None:
    profile = profiles.select_profile(
        _builtin(), device_id="d", category="pc", reported={1: True, 9: 0}
    )
    assert [e.dp for e in profile.entities] == [1]


def test_socket_gets_second_outlet_only_when_reported() -> None:
    one = {1: True, 18: 0, 19: 0, 20: 1209}
    two = {**one, 2: False}
    single = profiles.select_profile(_builtin(), device_id="d", category="cz", reported=one)
    double = profiles.select_profile(_builtin(), device_id="d", category="cz", reported=two)
    assert 2 not in {e.dp for e in single.entities}
    assert {1, 2, 18, 19, 20} <= {e.dp for e in double.entities}


def test_air_quality_category_gets_sensors() -> None:
    reported = {2: 257, 3: 423, 4: 524, 5: 0, 6: 1, 7: 8, 8: 7, 9: 11, 102: True, 103: "level_2"}
    profile = profiles.select_profile(
        _builtin(), device_id="d", category="hjjcy", reported=reported
    )
    assert profile.source == "builtin"
    by_dp = {e.dp: e for e in profile.entities}
    assert set(by_dp) == {2, 3, 4, 5, 6, 7, 8, 9}
    assert all(e.enabled_by_default and not e.writable for e in profile.entities)
    assert by_dp[2].format(257) == "25.7"
    assert by_dp[3].format(423) == "42.3"
    assert by_dp[4].format(524) == "524"


def test_builtin_dj_color_temp_follows_reported_dps() -> None:
    catalog = Catalog(builtin=profiles.load_builtin().docs)
    both = {20: True, 22: 500, 23: 300}
    with_temp = profiles.select_profile(catalog, device_id="d", category="dj", reported=both)
    assert with_temp.lights[0].color_temp is not None
    dim_only = profiles.select_profile(
        catalog, device_id="d", category="dj", reported={20: True, 22: 500}
    )
    assert dim_only.lights[0].color_temp is None
    assert dim_only.lights[0].brightness is not None


OPTIONAL_TEMP = LIGHT.replace(
    "color_temp, type: integer,", "color_temp, type: integer, optional: true,"
)


def test_optional_color_temp_needs_a_reported_dp() -> None:
    doc = _doc(OPTIONAL_TEMP)
    assert profiles.build_profile(doc, {}, "t", {1: True, 2: 5}).lights[0].color_temp is None
    assert profiles.build_profile(doc, {}, "t", {1: True, 3: 5}).lights[0].color_temp is not None
    assert profiles.build_profile(doc, {}, "t", {}).lights[0].color_temp is not None


def test_color_temp_with_empty_range_is_dropped() -> None:
    flat = OPTIONAL_TEMP.replace("min: 0, max: 1000}}\n", "min: 5, max: 5}}\n")
    assert profiles.build_profile(_doc(flat), {}, "t", {3: 5}).lights[0].color_temp is None


def test_optional_brightness_needs_a_reported_dp() -> None:
    text = LIGHT.replace("brightness, type: integer,", "brightness, type: integer, optional: true,")
    light = profiles.build_profile(_doc(text), {}, "t", {1: True}).lights[0]
    assert light.brightness is None
