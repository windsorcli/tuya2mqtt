"""Command-line entry point."""

import sys

from tuya2mqtt import config


def main() -> int:
    try:
        cfg = config.load()
    except ValueError as err:
        print(f"tuya2mqtt: {err}", file=sys.stderr)
        return 2
    print(f"tuya2mqtt: MQTT broker {cfg.mqtt_host}:{cfg.mqtt_port}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
