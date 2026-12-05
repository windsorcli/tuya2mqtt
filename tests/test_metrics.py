import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from tuya2mqtt.metrics import CONTENT_TYPE, RESULTS, MetricsServer, Registry


def test_registry_counts_and_renders() -> None:
    reg = Registry("1.0.0")
    reg.add_device("d1", 'Hall "main"')
    reg.set_mqtt_connected(True)
    reg.set_device_connected("d1", True)
    reg.count_reconnect("d1")
    reg.count_dp_update("d1")
    reg.count_dp_update("d1")
    reg.count_command("d1", "accepted")
    with pytest.raises(ValueError):
        reg.count_command("d1", "lost")
    assert reg.value("tuya2mqtt_dp_updates_total", device_id="d1", device_name='Hall "main"') == 2
    text = reg.render().decode()
    assert "# TYPE tuya2mqtt_commands_total counter" in text
    assert 'tuya2mqtt_build_info{version="1.0.0"} 1' in text
    assert "tuya2mqtt_mqtt_connected 1" in text
    assert 'device_name="Hall \\"main\\""' in text
    for result in RESULTS:
        assert f'result="{result}"' in text


@pytest.fixture
def server() -> Iterator[MetricsServer]:
    srv = MetricsServer(Registry("1.0.0"), 0, host="127.0.0.1")
    srv.start()
    yield srv
    srv.stop()


def test_server_serves_only_get_metrics(server: MetricsServer) -> None:
    base = f"http://127.0.0.1:{server.port}"
    with urllib.request.urlopen(f"{base}/metrics") as resp:  # noqa: S310
        assert resp.status == 200
        assert resp.headers["Content-Type"] == CONTENT_TYPE
        assert b"tuya2mqtt_build_info" in resp.read()
    for path in ("/", "/metrics/x", "/health"):
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"{base}{path}")  # noqa: S310
        assert err.value.code == 404
    post = urllib.request.Request(f"{base}/metrics", data=b"x", method="POST")  # noqa: S310
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(post)  # noqa: S310
    assert err.value.code == 501
