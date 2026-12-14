#!/usr/bin/env python3
"""List Genesys Cloud public IP ranges for the US-West (usw2 / us-west-2) region.

Uses GET /api/v2/ipranges (UtilitiesApi.get_ipranges), filters entities to the
usw2 region, and prints them grouped by service and direction.

Usage:
    python list_usw2_ip_ranges.py [--csv out.csv] [--region usw2]
"""

import argparse
import csv
import re
import sys
from collections import defaultdict
from pathlib import Path

import PureCloudPlatformClientV2

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, resolve_output_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

# Region aliases: the API reports AWS-style names (e.g. "us-west-2"), while
# Genesys Cloud shorthand is "usw2". Compare on a normalized form.
REGION_ALIASES = {"usw2": {"usw2", "uswest2"}}


def normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def region_matches(entry_region: str, wanted: str) -> bool:
    wanted_n = normalize(wanted)
    accepted = REGION_ALIASES.get(wanted_n, {wanted_n})
    return normalize(entry_region) in accepted


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--region", default="usw2", help="Region to filter on (default: usw2)")
    parser.add_argument("--csv", metavar="FILE", help="Also write results to a CSV file")
    args = parser.parse_args()

    config = load_genesys_config()
    PureCloudPlatformClientV2.configuration.host = config.api_host
    api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
        config.client_id, config.client_secret
    )
    utilities_api = PureCloudPlatformClientV2.UtilitiesApi(api_client)

    listing = utilities_api.get_ipranges()
    entities = listing.entities or []
    print(f"Retrieved {len(entities)} IP range entries across all regions.")

    matched = [e for e in entities if region_matches(e.region, args.region)]
    if not matched:
        regions = sorted({e.region for e in entities if e.region})
        print(f"No entries found for region '{args.region}'. Regions returned: {', '.join(regions)}")
        sys.exit(1)

    grouped = defaultdict(list)
    for e in matched:
        grouped[(e.service or "(none)", e.direction or "(none)")].append(e.cidr)

    print(f"\n{len(matched)} ranges for region '{args.region}'")
    print("=" * 60)
    for (service, direction), cidrs in sorted(grouped.items()):
        print(f"\n[{service}] direction={direction} ({len(cidrs)})")
        for cidr in sorted(set(cidrs)):
            print(f"  {cidr}")

    unique = sorted({e.cidr for e in matched if e.cidr})
    print(f"\nTotal unique CIDRs: {len(unique)}")

    if args.csv:
        args.csv = resolve_output_path(__file__, args.csv)
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["region", "service", "direction", "cidr"])
            for e in sorted(matched, key=lambda x: (x.service or "", x.direction or "", x.cidr or "")):
                writer.writerow([e.region, e.service, e.direction, e.cidr])
        print(f"CSV written to: {args.csv}")


def stop_sdk_observer() -> None:
    """Stop the SDK's watchdog file observer so the process can exit.

    The SDK starts a non-daemon watchdog Observer thread when imported; left
    running, it keeps the interpreter alive after main() returns.
    """
    observer = getattr(PureCloudPlatformClientV2.configuration, "_observer", None)
    if observer is not None:
        try:
            observer.stop()
            observer.join(timeout=2)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.stdout.flush()
        stop_sdk_observer()
