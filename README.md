# tuya2mqtt

## Requirements

tuya2mqtt supports Tuya Wi-Fi devices that have their own IP address on
the LAN. It does not support sub-devices behind a Tuya gateway. The
bridge skips each device in `devices.json` that has no usable `ip` and
logs its ID and name.

Give each device a fixed IP address, for example with a DHCP
reservation on your router. The bridge connects to the `ip` of each
device in `devices.json` on TCP port 6668. By default, the bridge does
not find a device that gets a new address. Run the tinytuya CLI again to
write a new `devices.json`, then restart the bridge, or turn on
[discovery](#discovery).

## Quick start

## Configuration

### Discovery

Set `discovery.subnets` to a list of IPv4 CIDRs to let the bridge find a
device again after DHCP gives it a new address. The default is an empty
list, which turns discovery off.

```yaml
discovery:
  subnets:
    - 192.168.20.0/24
```

After 3 failed connects in a row, the bridge probes the subnets on TCP
port 6668. It uses the local key of the device to confirm each address
that answers, so only the device itself matches. The bridge does not call
the Tuya cloud and does not add a new device. The new address stays in
memory. The bridge does not write `devices.json` or `snapshot.json`, and
after a restart it starts from the `ip` in `devices.json` again. Each
move is logged at `info` level with the old and the new address. The
`ip` field of `bridge/devices` shows the new address.

Limits:

- The subnets can hold at most 1024 addresses in total. The bridge does
  not start when they hold more.
- One probe runs at a time. It opens at most 16 connections at a time,
  each with a 2 s timeout, and skips each address that has a device
  session. Devices that wait share the next probe.
- After a probe that finds nothing, the device waits at least 10 minutes
  for the next probe.
- A device on protocol 3.1 or 3.2 is not probed.
- A probe session can hold the one LAN session of a device for a short
  time, so another client can fail one connect.

The bridge can reach TCP port 6668 on each address of the subnets. Allow
that traffic in each firewall or network policy that sits between the
bridge and the devices.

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
- `exposes`: the settings that the device accepts through `set`, in a subset of the
  Zigbee2MQTT exposes format. The array has one item for each `light` entity and each
  writable `switch` entity of the profile, in profile order. An item has a `type`
  (`light` or `switch`) and a `features` array. Each feature has a `name`, a `type`, a
  `property`, and `access` 7. The `property` is the key level of the topic, for example
  `light_switch` in `<base>/<device id>/light_switch/set`.
  - `state` has `type` `binary`, `value_on` `ON`, and `value_off` `OFF`.
  - `brightness` has `type` `numeric`, and `value_min` and `value_max` from the DP range.
  - `color_temp` has `type` `numeric`, `value_min` and `value_max` from the DP range,
    and `kelvin_min` 2700 and `kelvin_max` 6500.

A `brightness` feature appears only when the profile has a brightness DP with a range,
and a `color_temp` feature only when it has a color temperature DP with a range.

A `set` message of 1 or more on the brightness key of a light turns the light on. The
bridge sends the switch DP and the brightness DP in one Tuya command.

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
