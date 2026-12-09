#!/usr/bin/env python3
"""Ensure repository root is on sys.path for script-style execution from subfolders."""

from pathlib import Path
import sys


def ensure_repo_root_on_path(current_file: str) -> None:
    """Add repo root (folder containing genesys_auth.py) to sys.path if missing."""
    current = Path(current_file).resolve()

    for parent in [current.parent, *current.parents]:
        if (parent / "genesys_auth.py").exists():
            root = str(parent)
            if root not in sys.path:
                sys.path.insert(0, root)
            return

    # Fallback: keep existing behavior if helper file cannot be located.


def get_default_input_file(current_file: str, extension: str) -> str:
    """Return input/<script_name>.<extension> at repository root."""
    current = Path(current_file).resolve()
    ext = extension.lstrip(".")

    for parent in [current.parent, *current.parents]:
        if (parent / "genesys_auth.py").exists():
            return str(parent / "input" / f"{current.stem}.{ext}")

    # Fallback to local relative path if repo root cannot be discovered.
    return str(current.parent / "input" / f"{current.stem}.{ext}")
