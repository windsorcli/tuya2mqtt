# tuya2mqtt

## Requirements

tuya2mqtt supports Tuya Wi-Fi devices that have their own IP address on
the LAN. It does not support sub-devices behind a Tuya gateway. The
bridge skips each device in `devices.json` that has no usable `ip` and
logs its ID and name.

Give each device a fixed IP address, for example with a DHCP
reservation on your router. The bridge connects to the `ip` of each
device in `devices.json` on TCP port 6668, and it does not find devices
on the LAN. When a device gets a new address, the bridge cannot connect
to it. Run the tinytuya CLI again to write a new `devices.json`, then
restart the bridge.

## Quick start

## Configuration

## Home Assistant

## Security

## Development

Install [uv](https://docs.astral.sh/uv/). Then run these commands:

```bash
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Build the image with `docker build -t tuya2mqtt .`.

## License
