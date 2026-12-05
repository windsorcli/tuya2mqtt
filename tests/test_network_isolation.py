import os
import socket

import pytest


@pytest.mark.skipif(
    os.environ.get("TUYA2MQTT_NETWORK_BLOCKED") != "1",
    reason="runs only in the network-blocked CI job",
)
def test_outbound_connection_fails() -> None:
    with pytest.raises(OSError), socket.create_connection(("1.1.1.1", 443), timeout=3):
        pass
