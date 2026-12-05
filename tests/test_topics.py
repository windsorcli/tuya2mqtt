import pytest

from tuya2mqtt.topics import (
    PayloadError,
    Topics,
    decode_payload,
    format_bool,
    format_integer,
    parse_bool,
    parse_enum,
    parse_integer,
)


def test_topic_names() -> None:
    t = Topics()
    assert t.bridge_state == "tuya2mqtt/bridge/state"
    assert t.bridge_info == "tuya2mqtt/bridge/info"
    assert t.bridge_devices == "tuya2mqtt/bridge/devices"
    assert t.set_filter == "tuya2mqtt/+/+/set"
    assert t.availability("abc") == "tuya2mqtt/abc/availability"
    assert t.state("abc", "switch_1") == "tuya2mqtt/abc/switch_1/state"
    assert t.command("abc", "switch_1") == "tuya2mqtt/abc/switch_1/set"
    assert t.discovery("switch", "abc", "switch_1") == (
        "homeassistant/switch/tuya2mqtt/abc_switch_1/config"
    )


@pytest.mark.parametrize("base", ["", "a/+", "a/#", "a//b", "/a", "a/"])
def test_bad_base_topic(base: str) -> None:
    with pytest.raises(PayloadError):
        Topics(base=base)


@pytest.mark.parametrize("segment", ["", "a/b", "+", "#", "a b", "x" * 65])
def test_bad_segment(segment: str) -> None:
    with pytest.raises(PayloadError):
        Topics().state(segment, "k")
    with pytest.raises(PayloadError):
        Topics().state("d", segment)


def test_bad_component() -> None:
    with pytest.raises(PayloadError):
        Topics().discovery("Switch/x", "d", "k")


def test_parse_command_topic() -> None:
    assert Topics().parse_command_topic("tuya2mqtt/abc/switch_1/set") == ("abc", "switch_1")
    assert Topics(base="a/b").parse_command_topic("a/b/d/k/set") == ("d", "k")


@pytest.mark.parametrize(
    "topic",
    [
        "tuya2mqtt/abc/set",
        "tuya2mqtt/abc/k/x/set",
        "tuya2mqtt/abc/k/state",
        "other/abc/k/set",
        "tuya2mqtt/bridge/k/set",
        "tuya2mqtt//k/set",
    ],
)
def test_parse_command_topic_rejects(topic: str) -> None:
    with pytest.raises(PayloadError):
        Topics().parse_command_topic(topic)


def test_decode_payload() -> None:
    assert decode_payload(b" ON\r\n") == "ON"
    for bad in (b"", b"  ", b"\xff", b"a\x00b", b"a\nb", b"x" * 257):
        with pytest.raises(PayloadError):
            decode_payload(bad)


def test_bool() -> None:
    assert parse_bool("ON") is True
    assert parse_bool("OFF") is False
    assert format_bool(True) == "ON"
    with pytest.raises(PayloadError):
        parse_bool("on")


def test_integer() -> None:
    assert parse_integer("21.5", scale=1, minimum=0, maximum=1000) == 215
    assert parse_integer("-3", scale=0, minimum=-10, maximum=10) == -3
    assert parse_integer("20", scale=1, minimum=0, maximum=1000, step=5) == 200
    assert format_integer(215, 1) == "21.5"
    assert format_integer(-5, 1) == "-0.5"
    assert format_integer(7, 0) == "7"
    for bad in ("21.55", "1e3", "nan", "Infinity", "+1", "0x10", "1_000", "2001", "", "1."):
        with pytest.raises(PayloadError):
            parse_integer(bad, scale=1, minimum=0, maximum=20000)
    with pytest.raises(PayloadError):
        parse_integer("21", scale=0, minimum=0, maximum=100, step=5)


def test_integer_bad_spec() -> None:
    with pytest.raises(ValueError):
        parse_integer("1", scale=10, minimum=0, maximum=1)
    with pytest.raises(ValueError):
        parse_integer("1", scale=0, minimum=2, maximum=1)


def test_enum() -> None:
    assert parse_enum("auto", ("auto", "manual")) == "auto"
    with pytest.raises(PayloadError):
        parse_enum("Auto", ("auto", "manual"))
