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

### Entity types

A profile maps each Tuya data point (DP) of a device to a Home
Assistant entity. The bridge sends a discovery message for these entity
types:

| Entity type     | Tuya DP types                                                 | Takes `set` |
| --------------- | ------------------------------------------------------------- | ----------- |
| `switch`        | boolean                                                       | Yes         |
| `number`        | integer                                                       | Yes         |
| `select`        | enum, or a string DP that has a list of options               | Yes         |
| `light`         | boolean switch, integer brightness, integer color temperature | Yes         |
| `binary_sensor` | boolean                                                       | No          |
| `sensor`        | integer, enum, string, bitfield, or raw                       | No          |

Each entity reads one DP, except `light`. A `light` needs a boolean
`switch` DP. Its `brightness` and `color_temp` DPs are optional, and
each one needs a DP range. The light leaves out a DP that has no range.

A `number` needs a DP range with a minimum and a maximum, and a
`select` needs a list of options. The bridge skips the entity when one
of these is missing.

When a profile marks a DP `readonly: true`, the entity does not take
`set`. A `switch` DP then shows as a `binary_sensor`, and a `number` or
`select` DP shows as a `sensor`.

The bridge skips all other entity types and logs a warning. The most
common types that the bridge does not support are `climate`, `fan`,
`cover`, and `lock`. The other entities of the same profile still work.

When no user profile or vendored profile matches a device, the bridge
makes a profile from the `tinytuya wizard` mapping of the device. All
entities in this profile are read-only: a boolean DP is a
`binary_sensor`, and each other DP is a `sensor`. To control the
device, add a user profile for its device ID or product ID.

### Bridge topics

The bridge publishes a retained JSON array to `<base>/bridge/devices`. Each
item has these fields:

- `id`: the Tuya device ID.
- `name`: the `name` of the device in `devices.json`. A client can use it to
  find the current ID of a device after a new pairing.
- `ip`: the IP address of the device.
- `version`: the Tuya protocol version.
- `profile`: the name of the profile that the device uses.
- `connected`: `true` when the bridge has a session with the device.
- `last_seen`: the time of the last message from the device, or `null` before the first.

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
