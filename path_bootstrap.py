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


def get_workspace_root(current_file: str) -> Path:
    """Return the folder that contains genesys-python, z-input and z-output."""
    current = Path(current_file).resolve()
    for parent in [current.parent, *current.parents]:
        if (parent / "genesys_auth.py").exists():
            return parent.parent
    return current.parent.parent


def _script_folder_name(current_file: str) -> str:
    return Path(current_file).resolve().parent.name


def get_output_dir(current_file: str, create: bool = True) -> Path:
    """Return <workspace>/z-output/<script folder name>, e.g. z-output/interaction-export."""
    out = get_workspace_root(current_file) / "z-output" / _script_folder_name(current_file)
    if create:
        out.mkdir(parents=True, exist_ok=True)
    return out


def get_input_dir(current_file: str, create: bool = True) -> Path:
    """Return <workspace>/z-input/<script folder name>, e.g. z-input/interaction-export."""
    inp = get_workspace_root(current_file) / "z-input" / _script_folder_name(current_file)
    if create:
        inp.mkdir(parents=True, exist_ok=True)
    return inp


def get_default_input_file(current_file: str, extension: str) -> str:
    """Return z-input/<script folder>/<script_name>.<extension> under the workspace root."""
    ext = extension.lstrip(".")
    return str(get_input_dir(current_file) / f"{Path(current_file).resolve().stem}.{ext}")


def resolve_output_path(current_file: str, path) -> Path:
    """Return `path` unchanged if absolute; otherwise place it inside the script's z-output folder."""
    p = Path(path)
    return p if p.is_absolute() else get_output_dir(current_file) / p
