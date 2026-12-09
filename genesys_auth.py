#!/usr/bin/env python3
"""Shared Genesys Cloud .env credential loading and validation helpers."""

from dataclasses import dataclass
import os
import sys

from dotenv import load_dotenv

DEFAULT_API_HOST = "https://api.usw2.pure.cloud"


@dataclass(frozen=True)
class GenesysConfig:
    env: str
    client_id: str
    client_secret: str
    api_host: str


def load_genesys_config(*, echo_environment: bool = True) -> GenesysConfig:
    """Load and validate Genesys Cloud settings from .env/environment."""
    load_dotenv()

    env = os.environ.get("GENESYS_ENV", "prod")
    if env.lower() not in ("dev", "prod"):
        print(f"ERROR: GENESYS_ENV must be 'dev' or 'prod', got '{env}'")
        sys.exit(1)

    env_prefix = env.upper()
    client_id = os.environ.get(f"{env_prefix}_GENESYS_CLOUD_CLIENT_ID")
    client_secret = os.environ.get(f"{env_prefix}_GENESYS_CLOUD_CLIENT_SECRET")
    api_host = os.environ.get(
        f"{env_prefix}_GENESYS_CLOUD_ENVIRONMENT_HOST", DEFAULT_API_HOST
    )

    if not client_id:
        print(
            f"ERROR: {env_prefix}_GENESYS_CLOUD_CLIENT_ID not found in .env or environment"
        )
        sys.exit(1)
    if not client_secret:
        print(
            f"ERROR: {env_prefix}_GENESYS_CLOUD_CLIENT_SECRET not found in .env or environment"
        )
        sys.exit(1)
    if not api_host:
        print(
            f"ERROR: {env_prefix}_GENESYS_CLOUD_ENVIRONMENT_HOST not found in .env or environment"
        )
        sys.exit(1)

    if echo_environment:
        print(f"Using Genesys Cloud environment: {env_prefix}")

    return GenesysConfig(
        env=env,
        client_id=client_id,
        client_secret=client_secret,
        api_host=api_host,
    )
