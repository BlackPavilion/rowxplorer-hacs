#!/usr/bin/env python3
"""Check the robot firmware version through the SEB cloud MQTT shadow.

Connects to the SEB IoT cloud (AWS IoT over WSS, SigV4) using the same
credentials as the ``rowxplorer`` integration, reads the robot's shadow and
reports the installed firmware, comparing it with the latest known version.

Usage:
    python check_firmware.py [--config PATH] [--latest 2.7.2]

Runs inside the HA container (config at ``/config``) or anywhere with
``paho-mqtt`` installed and access to the HA config dir.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_LATEST = "2.7.2"


def find_entry(config_path: Path) -> dict:
    """Return the ``data`` dict of the rowxplorer config entry."""
    data = json.loads(config_path.read_text())
    for entry in data["data"]["entries"]:
        if entry.get("domain") == "rowxplorer":
            return entry["data"]
    raise SystemExit(f"no rowxplorer entry in {config_path}")


def import_lib() -> None:
    """Make ``rowxplorer_lib`` importable (repo checkout or HA config dir)."""
    candidates = [
        Path(__file__).resolve().parent.parent / "custom_components" / "rowxplorer",
        Path("/config/custom_components/rowxplorer"),
    ]
    for candidate in candidates:
        if (candidate / "rowxplorer_lib").is_dir():
            sys.path.insert(0, str(candidate))
            return
    raise SystemExit("rowxplorer_lib not found (repo checkout or /config)")


def version_tuple(text: str) -> tuple[int, ...]:
    """Parse the trailing semantic version out of a firmware version string."""
    matches = re.findall(r"\d+(?:\.\d+)+", text)
    if not matches:
        raise SystemExit(f"cannot parse firmware version from {text!r}")
    return tuple(int(part) for part in matches[-1].split("."))


def main() -> None:
    parser = argparse.ArgumentParser(description="Check robot firmware via the SEB shadow")
    parser.add_argument(
        "--config",
        default="/config/.storage/core.config_entries",
        help="path to the HA core.config_entries storage file",
    )
    parser.add_argument(
        "--latest",
        default=DEFAULT_LATEST,
        help="latest known firmware version, for comparison",
    )
    args = parser.parse_args()

    entry = find_entry(Path(args.config))
    import_lib()
    from rowxplorer_lib.seb_auth import SebAuth, SebAuthConfig
    from rowxplorer_lib.seb_mqtt import SebMqttClient, SebMqttConfig

    auth = SebAuth(SebAuthConfig(refresh_token=entry["refresh_token"]))
    client = SebMqttClient(
        SebMqttConfig(
            mqtt_endpoint=entry["mqtt_endpoint"],
            product_id=entry.get("product_id", "VAC001"),
            robot_id=entry["robot_id"],
        ),
        auth,
    )
    client.connect()
    try:
        thing = f"{client.config.product_id}-{client.config.robot_id}"
        pub_topic = f"$aws/things/{thing}/shadow/get"
        sub_topic = f"$aws/things/{thing}/shadow/get/accepted"
        event = threading.Event()
        slot: dict = {}
        client._waiters.setdefault(sub_topic, []).append((event, slot))
        client._subscribe(sub_topic)
        client._client.publish(pub_topic, "{}", qos=0)
        if not event.wait(client.config.timeout):
            raise SystemExit(
                f"no shadow response on {sub_topic} within {client.config.timeout}s"
            )
    finally:
        client.disconnect()

    firmware = slot["data"].get("state", {}).get("reported", {}).get("firmware", {})
    if not firmware:
        raise SystemExit(f"shadow has no firmware info: {json.dumps(slot['data'])[:300]}")

    version = firmware.get("version", "")
    files = {f.get("type"): f.get("version") for f in firmware.get("files", [])}
    updated = firmware.get("updateDate")
    updated_str = (
        datetime.fromtimestamp(updated, tz=timezone.utc).strftime("%Y-%m-%d")
        if updated
        else "?"
    )
    print(f"firmware installed : {version}")
    print(f"  files            : {files}")
    print(f"  priority         : {firmware.get('priority', '?')}")
    print(f"  update date      : {updated_str}")

    installed = version_tuple(version)
    latest = version_tuple(args.latest)
    if installed > latest:
        print(f"\nNEW FIRMWARE: {version} > {args.latest} (latest known)")
    elif installed == latest:
        print(f"\nUp to date ({version} == latest known {args.latest})")
    else:
        print(f"\nOlder than latest known: {version} < {args.latest}")


if __name__ == "__main__":
    main()