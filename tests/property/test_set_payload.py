from hypothesis import assume, given
from hypothesis import strategies as st

from tuya2mqtt.topics import (
    MAX_PAYLOAD_BYTES,
    PayloadError,
    Topics,
    decode_payload,
    format_integer,
    parse_integer,
)

INT32 = st.integers(min_value=-(2**31), max_value=2**31 - 1)
SEGMENT = st.from_regex(r"[A-Za-z0-9_.-]{1,64}", fullmatch=True)


@given(st.binary(max_size=2 * MAX_PAYLOAD_BYTES))
def test_decode_payload_returns_clean_text_or_payload_error(payload: bytes) -> None:
    try:
        text = decode_payload(payload)
    except PayloadError:
        return
    assert text
    assert text.isprintable()
    assert text == text.strip(" \t\r\n")
    assert len(text.encode("utf-8")) <= MAX_PAYLOAD_BYTES


@given(st.text(max_size=300))
def test_parse_command_topic_returns_safe_segments_or_payload_error(topic: str) -> None:
    t = Topics()
    try:
        device_id, key = t.parse_command_topic(topic)
    except PayloadError:
        return
    assert t.command(device_id, key) == topic
    for segment in (device_id, key):
        assert "/" not in segment and "+" not in segment and "#" not in segment


@given(SEGMENT, SEGMENT)
def test_command_topic_round_trip(device_id: str, key: str) -> None:
    assume(device_id != "bridge")
    t = Topics()
    assert t.parse_command_topic(t.command(device_id, key)) == (device_id, key)


@given(INT32, st.integers(min_value=0, max_value=9))
def test_integer_round_trip(raw: int, scale: int) -> None:
    text = format_integer(raw, scale)
    assert parse_integer(text, scale=scale, minimum=-(2**31), maximum=2**31 - 1) == raw


@given(
    st.one_of(
        st.text(max_size=40),
        st.from_regex(r"-?[0-9]{1,12}(\.[0-9]{1,4})?", fullmatch=True),
    ),
    st.integers(min_value=0, max_value=9),
    INT32,
    INT32,
    st.integers(min_value=1, max_value=1000),
)
def test_parse_integer_stays_in_spec(text: str, scale: int, low: int, high: int, step: int) -> None:
    minimum, maximum = min(low, high), max(low, high)
    try:
        raw = parse_integer(text, scale=scale, minimum=minimum, maximum=maximum, step=step)
    except PayloadError:
        return
    assert minimum <= raw <= maximum
    assert (raw - minimum) % step == 0
