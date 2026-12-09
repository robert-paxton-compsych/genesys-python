#!/usr/bin/env python3
"""Export Genesys Cloud user prompts to XLSX and download prompt recordings.

Exports one row per prompt language resource with columns:
- Name
- Description
- TTS or recording
- Language

If a resource has a recording (media_uri), the file is downloaded and saved using
that prompt's name as the base filename.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

PAGE_SIZE = 100
MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0


def backoff_seconds(attempt: int) -> float:
    return min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)


def api_call_with_retry(func, *args, **kwargs):
    for attempt in range(MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status in (429, 502, 503, 504) and attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(f"  API busy (HTTP {exc.status}); retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            raise


def requests_get_with_retry(url: str, *, timeout: int = 120):
    last_error: Optional[Exception] = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = requests.get(url, stream=True, timeout=timeout)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(f"  Download retry in {delay:.1f}s after error: {exc}")
                time.sleep(delay)
                continue
            break

    raise RuntimeError(f"Failed to download after retries: {last_error}")


def authenticate() -> PureCloudPlatformClientV2.api_client.ApiClient:
    cfg = load_genesys_config(echo_environment=False)
    PureCloudPlatformClientV2.configuration.host = cfg.api_host
    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(cfg.client_id, cfg.client_secret)
        )
    except ApiException as exc:
        print(f"Authentication failed: {exc}")
        sys.exit(1)

    print(f"Authentication successful (host: {cfg.api_host})")
    return api_client


def sanitize_filename(value: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*]+', "_", value or "")
    safe = safe.strip().rstrip(".")
    return safe or "prompt"


def pick_extension_from_url(media_uri: str) -> str:
    path = urlparse(media_uri).path
    ext = Path(path).suffix.lower()
    if ext:
        return ext
    return ".wav"


def unique_recording_path(
    recordings_dir: Path,
    prompt_name: str,
    language: Optional[str],
    ext: str,
    used_paths: Set[Path],
) -> Path:
    base_name = sanitize_filename(prompt_name)
    language_slug = sanitize_filename((language or "").replace("-", "_"))

    candidates: List[str] = [base_name]
    if language_slug:
        candidates.append(f"{base_name}_{language_slug}")

    for stem in candidates:
        candidate = recordings_dir / f"{stem}{ext}"
        if candidate not in used_paths and not candidate.exists():
            used_paths.add(candidate)
            return candidate

    suffix = 2
    stem = candidates[-1]
    while True:
        candidate = recordings_dir / f"{stem}_{suffix}{ext}"
        if candidate not in used_paths and not candidate.exists():
            used_paths.add(candidate)
            return candidate
        suffix += 1


def list_all_prompts(architect_api: PureCloudPlatformClientV2.ArchitectApi) -> List:
    prompts = []
    page_number = 1

    while True:
        page = api_call_with_retry(
            architect_api.get_architect_prompts,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break

        prompts.extend(entities)
        print(f"Fetched prompts page {page_number}: {len(entities)} prompts")

        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    prompts.sort(key=lambda p: (getattr(p, "name", "") or "").casefold())
    return prompts


def iter_prompt_rows(prompt) -> Iterable[Tuple[str, str, str, str, Optional[str]]]:
    prompt_name = getattr(prompt, "name", "") or ""
    description = getattr(prompt, "description", "") or ""
    resources = getattr(prompt, "resources", None) or []

    if not resources:
        yield (prompt_name, description, "None", "", None)
        return

    for resource in resources:
        language = getattr(resource, "language", "") or ""
        media_uri = getattr(resource, "media_uri", None)
        tts_string = getattr(resource, "tts_string", None)

        if media_uri:
            mode = "Recording"
        elif tts_string:
            mode = "TTS"
        else:
            mode = "None"

        yield (prompt_name, description, mode, language, media_uri)


def export_to_xlsx(rows: List[Tuple[str, str, str, str]], xlsx_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "User Prompts"

    headers = ["Name", "Description", "TTS or recording", "Language"]
    ws.append(headers)
    for row in rows:
        ws.append(list(row))

    header_font = Font(bold=True)
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        width = max(len(header) + 2, 18)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws.column_dimensions["A"].width = 42
    ws.column_dimensions["B"].width = 70
    ws.column_dimensions["C"].width = 20
    ws.column_dimensions["D"].width = 16

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:D{max(ws.max_row, 1)}"

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(xlsx_path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export Genesys Cloud user prompts to XLSX and download recordings."
    )
    parser.add_argument(
        "--output-dir",
        default=str(ROOT_DIR / "output" / "user-prompt-export"),
        help="Output folder for the XLSX file and recordings.",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Do not download recording-backed prompt resources.",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    recordings_dir = output_dir / "recordings"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    xlsx_path = output_dir / f"user_prompts_{timestamp}.xlsx"

    api_client = authenticate()
    architect_api = PureCloudPlatformClientV2.ArchitectApi(api_client)

    prompts = list_all_prompts(architect_api)
    print(f"Total prompts: {len(prompts)}")

    rows_for_xlsx: List[Tuple[str, str, str, str]] = []
    used_paths: Set[Path] = set()
    downloaded = 0
    failed_downloads = 0

    if not args.no_download:
        recordings_dir.mkdir(parents=True, exist_ok=True)

    for prompt in prompts:
        for prompt_name, description, mode, language, media_uri in iter_prompt_rows(prompt):
            rows_for_xlsx.append((prompt_name, description, mode, language))

            if mode != "Recording" or args.no_download or not media_uri:
                continue

            ext = pick_extension_from_url(media_uri)
            target_path = unique_recording_path(
                recordings_dir,
                prompt_name,
                language,
                ext,
                used_paths,
            )

            try:
                response = requests_get_with_retry(media_uri)
                with target_path.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            handle.write(chunk)
                downloaded += 1
            except Exception as exc:
                failed_downloads += 1
                print(f"  Failed to download recording for '{prompt_name}' ({language}): {exc}")

    export_to_xlsx(rows_for_xlsx, xlsx_path)

    print(f"Wrote XLSX: {xlsx_path}")
    print(f"Rows written: {len(rows_for_xlsx)}")
    if args.no_download:
        print("Recording download skipped (--no-download).")
    else:
        print(f"Recordings downloaded: {downloaded}")
        if failed_downloads:
            print(f"Recording download failures: {failed_downloads}")


if __name__ == "__main__":
    main()
