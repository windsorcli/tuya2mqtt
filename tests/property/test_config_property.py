from pathlib import Path
from typing import Any

import yaml
from hypothesis import given
from hypothesis import strategies as st

from tuya2mqtt import config
from tuya2mqtt.config import ConfigError

TEXT = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cc", "Cs")),
    min_size=1,
    max_size=40,
)
PATH = TEXT.map(lambda t: "/" + t)
PORT = st.integers(min_value=1, max_value=65535)
LEVEL = st.from_regex(r"[A-Za-z0-9_-]{1,16}", fullmatch=True)
TOPIC = st.lists(LEVEL, min_size=1, max_size=3).map("/".join)
SETTINGS = frozenset(
    "mqtt host port transport ws_path user password_file client_id tls enabled ca_file"
    " cert_file key_file metrics base_topic homeassistant discovery_topic status_topic"
    " devices_file profiles_dir min_version log_level".split()
)


@st.composite
def valid_docs(draw: st.DrawFn) -> dict[str, Any]:
    mqtt: dict[str, Any] = {"host": draw(TEXT), "user": draw(TEXT), "password_file": draw(PATH)}
    if draw(st.booleans()):
        mqtt["port"] = draw(PORT)
    if draw(st.booleans()):
        mqtt["transport"] = draw(st.sampled_from(["tcp", "websockets"]))
    if draw(st.booleans()):
        mqtt["tls"] = {"enabled": draw(st.booleans())}
    doc: dict[str, Any] = {"mqtt": mqtt, "devices_file": draw(PATH)}
    if draw(st.booleans()):
        doc["metrics"] = {"enabled": draw(st.booleans()), "port": draw(PORT)}
    if draw(st.booleans()):
        doc["base_topic"] = draw(LEVEL)
    if draw(st.booleans()):
        doc["homeassistant"] = {
            "enabled": draw(st.booleans()),
            "discovery_topic": draw(TOPIC),
            "status_topic": draw(TOPIC),
        }
    if draw(st.booleans()):
        doc["min_version"] = draw(st.sampled_from(["3.3", "3.4", "3.5"]))
    if draw(st.booleans()):
        doc["log_level"] = draw(st.sampled_from(list(config.LOG_LEVELS)))
    return doc


@given(st.one_of(st.text(max_size=500), st.binary(max_size=500)))
def test_any_input_gives_a_config_or_a_config_error(data: str | bytes) -> None:
    try:
        cfg = config.load_text(data)
    except ConfigError:
        return
    assert isinstance(cfg, config.Config)


@given(valid_docs())
def test_valid_documents_load(doc: dict[str, Any]) -> None:
    cfg = config.load_text(yaml.safe_dump(doc))
    assert cfg.mqtt.host == doc["mqtt"]["host"]
    assert cfg.devices_file == Path(doc["devices_file"])
    assert cfg.base_topic == doc.get("base_topic", "tuya2mqtt")
    assert cfg.metrics.port == doc.get("metrics", {}).get("port", 9464)


@given(valid_docs(), st.sampled_from(["", "mqtt", "mqtt.tls", "metrics"]), LEVEL)
def test_an_unknown_key_at_any_level_fails(doc: dict[str, Any], where: str, key: str) -> None:
    section = doc
    for part in filter(None, where.split(".")):
        section = section.setdefault(part, {})
    if key in SETTINGS:
        return
    section[key] = 1
    try:
        config.load_text(yaml.safe_dump(doc))
    except ConfigError as err:
        assert "is not a setting" in str(err)
    else:
        raise AssertionError("an unknown key loaded")
