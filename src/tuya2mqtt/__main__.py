"""Command-line entry point.

`tuya2mqtt [--config PATH]` runs the bridge. `tuya2mqtt health --live` and
`tuya2mqtt health --ready` read the heartbeat file and exit 0 when the check passes.
"""

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence
from importlib import metadata
from pathlib import Path

from tuya2mqtt import config, health, logs
from tuya2mqtt.devices import DeviceListError, read_devices
from tuya2mqtt.profiles import ProfileError, load_catalog
from tuya2mqtt.runtime import Runtime

log = logging.getLogger("tuya2mqtt")


def version() -> str:
    """Return the installed version of the bridge."""
    try:
        return metadata.version("tuya2mqtt")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tuya2mqtt", description="Tuya to MQTT bridge.")
    parser.add_argument(
        "--config",
        type=Path,
        default=config.DEFAULT_PATH,
        help=f"Read the settings from this YAML file (default: {config.DEFAULT_PATH}).",
    )
    sub = parser.add_subparsers(dest="command")
    check = sub.add_parser("health", help="Check the heartbeat file of a running bridge.")
    mode = check.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="Pass when the bridge runs.")
    mode.add_argument(
        "--ready", action="store_true", help="Pass when the bridge runs and MQTT is up."
    )
    return parser


async def _serve(runtime: Runtime) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await runtime.run(stop)


def run(path: Path) -> int:
    """Load the settings, the devices, and the profiles, then serve until SIGTERM."""
    try:
        cfg = config.load(path)
    except config.ConfigError as err:
        print(f"tuya2mqtt: {err}", file=sys.stderr)
        return 2
    logs.setup(cfg.log_level)
    bridge_version = version()
    log.info("Bridge %s starting", bridge_version, extra={"event": "bridge_start"})
    try:
        devices = read_devices(cfg.devices_file, cfg.min_version)
        catalog = load_catalog(cfg.profiles_dir)
        runtime = Runtime(cfg, devices, catalog, version=bridge_version)
    except (DeviceListError, ProfileError, OSError) as err:
        log.error("Cannot start: %s", err, extra={"event": "bridge_start_failed"})
        return 2
    asyncio.run(_serve(runtime))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command in `argv` and return the exit code."""
    args = _parser().parse_args(argv)
    if args.command == "health":
        return 0 if health.check(health.default_path(), ready=args.ready) else 1
    return run(args.config)


if __name__ == "__main__":
    sys.exit(main())
