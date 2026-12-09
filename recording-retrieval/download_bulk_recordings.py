"""Download and merge Genesys Cloud conversation recordings.

Given one or more conversation IDs, this script pulls every audio and screen
recording for the conversation and produces a single output file per conversation:

- If the conversation has no screen recordings, the two call-audio channels
  (agent/customer) are merged into a stereo <conversation_id>.mp3.
- If it has screen recordings, each agent's simultaneous monitor captures are
  stacked vertically at native resolution, then composited onto a black canvas
  timeline (sized to the largest agent's monitor stack) so each agent's screens
  only appear during their own time window — segments with no agent present
  (IVR-only, or a warm transfer between two agents) stay black. The call audio
  is muxed in, padded with silence if the video runs longer (e.g. wrap-up
  recording continuing after the call ends), producing <conversation_id>.mp4.

Usage:
    python download_bulk_recordings.py <conversation_id>
    python download_bulk_recordings.py -batch [file_path]
"""
import sys
import os
import time
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import requests
import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_default_input_file

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env

# --- Configuration ---
# Using values from the template, but environment variables are recommended
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

# --- FFMPEG Configuration ---
# Assumes ffmpeg is in a subfolder of the script's parent location
# FFMPEG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'ffmpeg', 'bin', 'ffmpeg.exe')
FFMPEG_PATH = r'C:\Users\rpaxton\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.2-full_build\bin\ffmpeg.exe'  # Update this path as needed
FFPROBE_PATH = os.path.join(os.path.dirname(FFMPEG_PATH), 'ffprobe.exe')

# All output and temp files are written here.
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output')
os.makedirs(OUTPUT_DIR, exist_ok=True)

# --- Screen recording compositing ---
# Screens are never scaled — the canvas is sized to fit the largest agent's
# monitor stack, at each monitor's native (100%) resolution.
OUTPUT_FPS = 15

# Lock to serialise console output from concurrent threads.
_print_lock = threading.Lock()


def tprint(*args, **kwargs):
    """Thread-safe print."""
    with _print_lock:
        print(*args, **kwargs)

def get_api_client():
    """Authenticate and return the API client by explicitly setting both hosts."""
    print("Authenticating with Genesys Cloud...")
    
    # Explicitly set both the API and Authentication hosts.
    PureCloudPlatformClientV2.configuration.host = API_HOST
    
    # Create an API client and get the credentials token.
    api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
    
    print("Authentication successful.")
    return api_client


def _download_url_to_file(download_url, temp_filename):
    """Download a URL to a temp file. Returns the filename, or None on failure."""
    response = requests.get(download_url, stream=True, timeout=300)
    response.raise_for_status()
    with open(temp_filename, 'wb') as f:
        for chunk in response.iter_content(chunk_size=8192):
            f.write(chunk)
    return temp_filename


_VIDEO_EXT_BY_CONTENT_TYPE = {
    'video/mp4': '.mp4',
    'video/webm': '.webm',
    'video/x-matroska': '.mkv',
}


def _download_video_url_to_file(download_url, temp_path_without_ext, default_ext='.mp4'):
    """Download a video URL, choosing the file extension from the response Content-Type.

    Returns the actual filename written (temp_path_without_ext + extension).
    """
    response = requests.get(download_url, stream=True, timeout=300)
    response.raise_for_status()
    content_type = response.headers.get('Content-Type', '').split(';')[0].strip().lower()
    ext = _VIDEO_EXT_BY_CONTENT_TYPE.get(content_type, default_ext)
    temp_filename = temp_path_without_ext + ext
    with open(temp_filename, 'wb') as f:
        for chunk in response.iter_content(chunk_size=8192):
            f.write(chunk)
    return temp_filename


def _parse_dt(value):
    """Parse a Genesys ISO8601 timestamp (str or datetime) into a datetime object."""
    if not value:
        return None
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    return value


def _probe_video_dimensions(path):
    """Return (width, height) of a video file's first video stream via ffprobe."""
    command = [
        FFPROBE_PATH, '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height',
        '-of', 'csv=s=x:p=0', path
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    width_str, height_str = result.stdout.strip().split('x')
    return int(width_str), int(height_str)


def _fetch_recordings_metadata(conversation_id, recording_api):
    """Fetch recording metadata for a conversation, retrying while it is being restored."""
    recordings_data = None
    metadata_retries = 6
    retry_delay = 20  # seconds between retries (up to ~2 minutes total)
    for attempt in range(1, metadata_retries + 1):
        recordings_data = recording_api.get_conversation_recordings(conversation_id)
        if recordings_data:
            break
        if attempt < metadata_retries:
            tprint(f"  Metadata returned empty (attempt {attempt}/{metadata_retries}), "
                  f"retrying in {retry_delay}s...")
            time.sleep(retry_delay)
    return recordings_data


def download_recording_segments(conversation_id, recording_api):
    """Download all audio and screen-recording segments for a conversation.

    Calls get_conversation_recording per recording ID with format_id='WEBM' for audio
    (populates media_uris with pre-signed download URLs, same method the Genesys UI
    uses), and with download=True for screen recordings (native video format).

    Returns a tuple:
      (participant_audio_files, screen_entries, timeline_start, timeline_end)
    where participant_audio_files is a dict of participant_key -> [audio segment paths],
    screen_entries is a list of dicts {'media_subject', 'start_time', 'end_time', 'file',
    'recording_id', 'segment_index'} — one per downloaded monitor segment (a screen
    recording's media_uris are simultaneous per-monitor tracks, not sequential chunks,
    so each is kept as its own entry for later stacking) — and timeline_start/timeline_end
    are the earliest start and latest end (datetime) across ALL recordings, the shared
    clock used to place each agent's screen block at the correct offset in the final
    composite video.
    """
    print(f"Fetching recording metadata for conversation: {conversation_id}")
    try:
        # Genesys triggers a background restore/generation process on the first
        # metadata request (e.g. restoring from archive). This can take 30-90 seconds.
        recordings_data = _fetch_recordings_metadata(conversation_id, recording_api)

        if not recordings_data:
            tprint("No recordings returned by the metadata API after retries.")
            tprint("  Possible causes: missing 'recording:recording:view' permission,")
            tprint("  or the recording is still processing.")
            return {}, [], None, None

        audio_recordings = [r for r in recordings_data if r.media == 'audio']
        screen_recordings = sorted(
            (r for r in recordings_data if r.media == 'screen'),
            key=lambda r: r.start_time or ''
        )

        if not audio_recordings and not screen_recordings:
            tprint(f"Found {len(recordings_data)} recording(s), but none are audio or screen "
                  f"(types: {list({r.media for r in recordings_data})}).")
            return {}, [], None, None

        # Shared timeline reference spans every recording, so the final composite
        # video and audio line up against the same absolute clock.
        all_starts = [d for d in (_parse_dt(r.start_time) for r in recordings_data) if d]
        all_ends = [d for d in (_parse_dt(r.end_time) for r in recordings_data) if d]
        timeline_start = min(all_starts) if all_starts else None
        timeline_end = max(all_ends) if all_ends else None

        participant_files = {}
        if audio_recordings:
            tprint(f"Found {len(audio_recordings)} audio recording(s). Fetching download URLs...")
            audio_index = 0
            for recording in audio_recordings:
                tprint(f"  Requesting recording {recording.id}...")
                rec_detail = recording_api.get_conversation_recording(
                    conversation_id, recording.id, format_id='WEBM'
                )

                if not rec_detail.media_uris:
                    tprint(f"  No media_uris returned for recording {recording.id} — skipping.")
                    continue

                for segment_index, uri_data in rec_detail.media_uris.items():
                    download_url = uri_data.media_uri
                    if not download_url:
                        tprint(f"  Empty media_uri for segment {segment_index} — skipping.")
                        continue

                    temp_filename = os.path.join(OUTPUT_DIR, f"temp_{conversation_id}_{audio_index}.webm")
                    tprint(f"  Downloading segment {segment_index} to {temp_filename}...")
                    _download_url_to_file(download_url, temp_filename)

                    participant_key = f"participant_{audio_index % 2}"
                    participant_files.setdefault(participant_key, []).append(temp_filename)
                    tprint(f"  Saved {temp_filename} (assigned to {participant_key})")
                    audio_index += 1

            if not participant_files:
                tprint("No audio segments were downloaded.")

        screen_entries = []
        if screen_recordings:
            tprint(f"Found {len(screen_recordings)} screen recording(s). Fetching download URLs...")
            for recording in screen_recordings:
                tprint(f"  Requesting screen recording {recording.id}...")
                rec_detail = recording_api.get_conversation_recording(
                    conversation_id, recording.id, download=True
                )

                if not rec_detail.media_uris:
                    tprint(f"  No media_uris returned for screen recording {recording.id} — skipping.")
                    continue

                # Each media_uris entry is a simultaneous monitor track for this agent
                # (mirrors how audio's segments map to separate participants), not a
                # sequential chunk — so every segment becomes its own screen entry to
                # be vstacked, rather than being concatenated end-to-end.
                for segment_index, uri_data in sorted(
                    rec_detail.media_uris.items(), key=lambda kv: int(kv[0])
                ):
                    download_url = uri_data.media_uri
                    if not download_url:
                        tprint(f"  Empty media_uri for screen segment {segment_index} — skipping.")
                        continue

                    temp_path_without_ext = os.path.join(
                        OUTPUT_DIR, f"temp_screen_{conversation_id}_{recording.id}_{segment_index}"
                    )
                    tprint(f"  Downloading screen segment {segment_index}...")
                    temp_filename = _download_video_url_to_file(download_url, temp_path_without_ext)
                    tprint(f"  Saved {temp_filename}")

                    screen_entries.append({
                        'media_subject': recording.media_subject or recording.id,
                        'start_time': _parse_dt(recording.start_time),
                        'end_time': _parse_dt(recording.end_time),
                        'file': temp_filename,
                        'recording_id': recording.id,
                        'segment_index': int(segment_index),
                    })

            if not screen_entries:
                tprint("No screen recording segments were downloaded.")

        return participant_files, screen_entries, timeline_start, timeline_end

    except PureCloudPlatformClientV2.ApiException as e:
        tprint(f"API error fetching recordings: {e}")
        return {}, [], None, None

def merge_segments_stereo(participant_files, output_filename):
    """Merge audio segments into a stereo file using ffmpeg."""
    if not participant_files:
        print("No segments to merge.")
        return False
        
    if not os.path.exists(FFMPEG_PATH):
        print(f"Error: FFMPEG not found at {FFMPEG_PATH}")
        print("Please ensure ffmpeg/bin/ffmpeg.exe is in the correct location.")
        return False

    # Get participant lists
    participants = list(participant_files.keys())
    
    if len(participants) == 0:
        print("No participant audio found.")
        return False
    elif len(participants) == 1:
        print(f"Only one participant found, creating mono recording...")
        return merge_single_participant(participant_files[participants[0]], output_filename)
    else:
        print(f"Found {len(participants)} participants, creating stereo recording...")
        return merge_two_participants(participant_files, output_filename)

def merge_single_participant(segment_files, output_filename):
    """Merge segments from a single participant, transcoding to MP3 if needed."""
    if not segment_files:
        print("No segments to merge for single participant.")
        return False

    # If there is exactly one segment and it is already MP3, just rename it.
    if len(segment_files) == 1 and segment_files[0].lower().endswith('.mp3'):
        print("Single segment is already MP3 — copying directly.")
        import shutil
        shutil.copy2(segment_files[0], output_filename)
        return True

    print(f"Merging {len(segment_files)} segments from single participant...")

    # Include the conversation ID in the filelist name to avoid collisions
    # when multiple threads run concurrently.
    uid = os.path.splitext(os.path.basename(output_filename))[0]
    filelist_path = os.path.join(OUTPUT_DIR, f'filelist_{uid}.txt')
    with open(filelist_path, 'w') as f:
        for filename in segment_files:
            f.write(f"file '{filename}'\n")

    # Transcode to MP3 via ffmpeg.
    command = [
        FFMPEG_PATH,
        '-f', 'concat',
        '-safe', '0',
        '-i', filelist_path,
        '-c:a', 'libmp3lame',
        '-q:a', '2',
        output_filename
    ]

    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
        print("Single participant merge successful.")
        return True
    except subprocess.CalledProcessError as e:
        print("Error during ffmpeg merge process.")
        print(f"ffmpeg stdout: {e.stdout}")
        print(f"ffmpeg stderr: {e.stderr}")
        return False
    finally:
        if os.path.exists(filelist_path):
            os.remove(filelist_path)

def merge_two_participants(participant_files, output_filename):
    """Merge segments from two participants into stereo channels."""
    participants = list(participant_files.keys())

    # Unique prefix derived from the output filename prevents file collisions
    # between concurrent threads.
    uid = os.path.splitext(os.path.basename(output_filename))[0]

    # Create concatenated files for each participant first
    temp_concat_files = []
    
    for i, participant in enumerate(participants[:2]):  # Only take first 2 participants
        segment_files = participant_files[participant]
        if not segment_files:
            continue
            
        print(f"Concatenating {len(segment_files)} segments for {participant}...")

        # Derive extension from the first segment so ffmpeg sees the right container.
        first_ext = os.path.splitext(segment_files[0])[1] if segment_files else ".webm"
        # Create temp concatenated file for this participant
        temp_concat_file = os.path.join(OUTPUT_DIR, f"temp_concat_{uid}_{participant}{first_ext}")
        temp_concat_files.append(temp_concat_file)

        # Create file list for this participant
        filelist_path = os.path.join(OUTPUT_DIR, f'filelist_{uid}_{participant}.txt')
        with open(filelist_path, 'w') as f:
            for filename in segment_files:
                f.write(f"file '{filename}'\n")
        
        # Concatenate this participant's segments
        concat_command = [
            FFMPEG_PATH,
            '-f', 'concat',
            '-safe', '0',
            '-i', filelist_path,
            '-c', 'copy',
            temp_concat_file
        ]
        
        try:
            subprocess.run(concat_command, check=True, capture_output=True, text=True)
            print(f"  Concatenation successful for {participant}")
        except subprocess.CalledProcessError as e:
            print(f"  Error concatenating {participant}: {e}")
            # Clean up and return False
            for tf in temp_concat_files:
                if os.path.exists(tf):
                    os.remove(tf)
            if os.path.exists(filelist_path):
                os.remove(filelist_path)
            return False
        finally:
            if os.path.exists(filelist_path):
                os.remove(filelist_path)
    
    if len(temp_concat_files) < 2:
        print("Not enough participant audio tracks for stereo mixing.")
        # Fall back to single participant if we only have one
        if len(temp_concat_files) == 1:
            return merge_single_participant_file(temp_concat_files[0], output_filename)
        return False
    
    # Now mix the two concatenated files into stereo
    print("Mixing participants into stereo channels...")
    
    # Mix command: left channel = participant_0, right channel = participant_1
    mix_command = [
        FFMPEG_PATH,
        '-i', temp_concat_files[0],  # Left channel (usually agent)
        '-i', temp_concat_files[1],  # Right channel (usually customer)
        '-filter_complex', '[0:a][1:a]amerge=inputs=2[aout]',
        '-map', '[aout]',
        '-c:a', 'libmp3lame',
        '-q:a', '2',
        '-ac', '2',  # Ensure stereo output
        output_filename
    ]
    
    try:
        subprocess.run(mix_command, check=True, capture_output=True, text=True)
        print("Stereo merge successful.")
        return True
    except subprocess.CalledProcessError as e:
        print("Error during stereo mixing process.")
        print(f"ffmpeg stdout: {e.stdout}")
        print(f"ffmpeg stderr: {e.stderr}")
        return False
    finally:
        # Clean up temporary concatenated files
        for temp_file in temp_concat_files:
            if os.path.exists(temp_file):
                os.remove(temp_file)

def merge_single_participant_file(input_file, output_filename):
    """Convert a single concatenated file to MP3, or copy if already MP3."""
    # If the file is already MP3, avoid a lossy re-encode.
    if input_file.lower().endswith('.mp3'):
        print("File is already MP3 — copying directly.")
        import shutil
        shutil.copy2(input_file, output_filename)
        if os.path.exists(input_file):
            os.remove(input_file)
        return True

    command = [
        FFMPEG_PATH,
        '-i', input_file,
        '-c:a', 'libmp3lame',
        '-q:a', '2',
        output_filename
    ]

    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
        print("Single file conversion successful.")
        return True
    except subprocess.CalledProcessError as e:
        print("Error during file conversion.")
        print(f"ffmpeg stdout: {e.stdout}")
        print(f"ffmpeg stderr: {e.stderr}")
        return False
    finally:
        if os.path.exists(input_file):
            os.remove(input_file)

def build_screen_block(recordings_group, block_output_path):
    """Stack one agent's simultaneous screen recordings into a single vertical clip.

    Monitors are never scaled — each plays at its native (100%) resolution. A single
    monitor capture is used as-is; multiple simultaneous captures (multi-monitor
    agents) are vstacked in a vertical line, padding any narrower monitor with black
    bars to match the widest one so they can be stacked without resizing.

    Returns (success, block_width, block_height).
    """
    if not recordings_group:
        return False, 0, 0

    if not os.path.exists(FFMPEG_PATH):
        print(f"Error: FFMPEG not found at {FFMPEG_PATH}")
        return False, 0, 0

    # Deterministic top-to-bottom ordering across runs.
    ordered = sorted(recordings_group, key=lambda r: (r['recording_id'], r['segment_index']))
    try:
        dims = [_probe_video_dimensions(r['file']) for r in ordered]
    except (subprocess.CalledProcessError, ValueError) as e:
        print(f"Error probing screen recording dimensions: {e}")
        return False, 0, 0

    target_width = max(w for w, _ in dims)
    block_height = sum(h for _, h in dims)

    inputs = []
    for r in ordered:
        inputs.extend(['-i', r['file']])

    stack_labels = []
    filter_parts = []
    for i, (w, h) in enumerate(dims):
        label = f"s{i}"
        # Pad narrower monitors to target_width (centered) instead of scaling, so
        # vstack can join them without resizing any monitor's actual pixels.
        filter_parts.append(
            f"[{i}:v]fps={OUTPUT_FPS},format=yuv420p,"
            f"pad={target_width}:{h}:({target_width}-{w})/2:0:color=black[{label}]"
        )
        stack_labels.append(f"[{label}]")

    if len(ordered) == 1:
        final_label = stack_labels[0]
    else:
        filter_parts.append(f"{''.join(stack_labels)}vstack=inputs={len(ordered)}[stacked]")
        final_label = "[stacked]"

    filter_complex = ';'.join(filter_parts)

    command = [
        FFMPEG_PATH, *inputs,
        '-filter_complex', filter_complex,
        '-map', final_label, '-an',
        '-c:v', 'libx264', '-preset', 'fast', '-crf', '23',
        block_output_path
    ]

    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
        return True, target_width, block_height
    except subprocess.CalledProcessError as e:
        print(f"Error building screen block from {len(ordered)} monitor(s).")
        print(f"ffmpeg stdout: {e.stdout}")
        print(f"ffmpeg stderr: {e.stderr}")
        return False, 0, 0

def assemble_final_video(canvas_blocks, audio_path, total_duration_seconds, canvas_width, canvas_height, output_path):
    """Composite per-agent screen blocks onto a black canvas timeline and mux in the call audio.

    Each entry in canvas_blocks is a dict {'file', 'offset'} where 'offset' is the number
    of seconds after the timeline start that the block should begin playing. Blocks are
    centered on the canvas without any scaling. Time outside a block's own window stays
    black (e.g. IVR-only segments or agent-to-agent transfers with no active screen
    recording). Audio is padded with silence if the video timeline (which can extend
    through wrap-up) runs longer than the call audio.
    """
    if not os.path.exists(FFMPEG_PATH):
        print(f"Error: FFMPEG not found at {FFMPEG_PATH}")
        return False

    total_duration_seconds = max(total_duration_seconds, 0.1)

    inputs = [
        '-f', 'lavfi', '-i',
        f"color=size={canvas_width}x{canvas_height}:rate={OUTPUT_FPS}:color=black:duration={total_duration_seconds}"
    ]
    for block in canvas_blocks:
        # itsoffset delays a block's presentation timestamps so it starts playing
        # at the right point on the shared timeline instead of at t=0.
        inputs.extend(['-itsoffset', f"{max(block['offset'], 0):.3f}", '-i', block['file']])

    audio_index = None
    if audio_path:
        audio_index = len(canvas_blocks) + 1
        inputs.extend(['-i', audio_path])

    filter_parts = ["[0:v]format=yuv420p[bg0]"]
    current_label = "bg0"
    for i in range(1, len(canvas_blocks) + 1):
        next_label = f"bg{i}"
        # Center each block on the canvas at its native size — no scaling.
        # eof_action=pass reverts to the plain background once a block's clip ends,
        # so time outside its window (or after it finishes) stays black.
        filter_parts.append(
            f"[{current_label}][{i}:v]overlay=x=(main_w-overlay_w)/2:y=(main_h-overlay_h)/2:"
            f"eof_action=pass:shortest=0[{next_label}]"
        )
        current_label = next_label

    if audio_index is not None:
        filter_parts.append(f"[{audio_index}:a]apad[aout]")

    filter_complex = ';'.join(filter_parts)

    command = [FFMPEG_PATH, *inputs, '-filter_complex', filter_complex, '-map', f"[{current_label}]"]
    if audio_index is not None:
        command.extend(['-map', '[aout]', '-c:a', 'aac', '-b:a', '192k'])
    command.extend([
        '-c:v', 'libx264', '-preset', 'fast', '-crf', '23',
        '-t', f"{total_duration_seconds:.3f}",
        output_path
    ])

    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
        print("Composite screen recording assembly successful.")
        return True
    except subprocess.CalledProcessError as e:
        print("Error during composite video assembly.")
        print(f"ffmpeg stdout: {e.stdout}")
        print(f"ffmpeg stderr: {e.stderr}")
        return False

def cleanup_temp_files(files):
    """Remove temporary segment files."""
    print("Cleaning up temporary files...")
    for f in files:
        try:
            os.remove(f)
            print(f"  Removed {f}")
        except OSError as e:
            print(f"  Error removing file {f}: {e}")

def cleanup_temp_files_dict(participant_files):
    """Remove temporary segment files organized by participant."""
    print("Cleaning up temporary files...")
    for participant, files in participant_files.items():
        for f in files:
            try:
                os.remove(f)
                print(f"  Removed {f}")
            except OSError as e:
                print(f"  Error removing file {f}: {e}")

def read_conversation_ids_from_file(filepath):
    """Read conversation IDs from a text file, one ID per line."""
    try:
        with open(filepath, 'r') as f:
            # Strip whitespace and filter out empty lines
            ids = [line.strip() for line in f if line.strip()]
        print(f"Loaded {len(ids)} conversation IDs from {filepath}")
        return ids
    except FileNotFoundError:
        print(f"Error: File {filepath} not found.")
        return []
    except Exception as e:
        print(f"Error reading file {filepath}: {e}")
        return []

def output_exists(conversation_id):
    """Check whether a final output file (audio-only or audio+screen) already exists."""
    mp3_path = os.path.join(OUTPUT_DIR, f"{conversation_id}.mp3")
    mp4_path = os.path.join(OUTPUT_DIR, f"{conversation_id}.mp4")
    return os.path.exists(mp3_path) or os.path.exists(mp4_path)

def process_single_recording(conversation_id, recording_api, skip_existing=True):
    """Process a single conversation ID: download audio + screen recordings and merge them.

    If one or more screen recordings are present, each agent's simultaneous screen
    captures are stacked vertically, composited onto a black timeline canvas at the
    correct offset (so IVR-only segments and agent-to-agent handoffs stay blank), and
    muxed with the merged call audio, saved as <conversation_id>.mp4.
    Otherwise, only the merged call audio is saved as <conversation_id>.mp3.
    """
    mp3_path = os.path.join(OUTPUT_DIR, f"{conversation_id}.mp3")
    mp4_path = os.path.join(OUTPUT_DIR, f"{conversation_id}.mp4")

    if skip_existing and output_exists(conversation_id):
        print(f"Skipping {conversation_id} - output file already exists.")
        return True

    print(f"\n--- Processing conversation: {conversation_id} ---")
    participant_files, screen_entries, timeline_start, timeline_end = download_recording_segments(
        conversation_id, recording_api
    )

    if not participant_files and not screen_entries:
        print(f"No audio or screen segments were downloaded for {conversation_id}")
        return False

    audio_temp_path = os.path.join(OUTPUT_DIR, f"temp_audio_merged_{conversation_id}.mp3")
    block_temp_paths = []
    success = True

    try:
        audio_ok = False
        if participant_files:
            audio_ok = merge_segments_stereo(participant_files, audio_temp_path)
            if not audio_ok:
                print(f"Failed to merge call audio for {conversation_id}")

        if not screen_entries:
            # No screen recordings at all — original audio-only behavior.
            if audio_ok:
                os.replace(audio_temp_path, mp3_path)
                print(f"Success! Audio-only recording saved to {mp3_path}")
            else:
                print(f"Failed to create the final merged recording for {conversation_id}")
                success = False
            return success

        # Group simultaneous screen captures by the agent (media_subject) that
        # produced them, so multi-monitor agents are stacked, not concatenated.
        groups = defaultdict(list)
        for entry in screen_entries:
            groups[entry['media_subject']].append(entry)

        canvas_blocks = []
        canvas_width = 0
        canvas_height = 0
        for subject, group in groups.items():
            group = [g for g in group if g['start_time'] and g['end_time']]
            if not group:
                continue
            block_path = os.path.join(OUTPUT_DIR, f"temp_block_{conversation_id}_{subject}.mp4")
            block_ok, block_width, block_height = build_screen_block(group, block_path)
            if not block_ok:
                print(f"Failed to build screen block for participant {subject} — skipping.")
                continue
            block_temp_paths.append(block_path)
            block_start = min(g['start_time'] for g in group)
            offset = (block_start - timeline_start).total_seconds() if timeline_start else 0
            canvas_blocks.append({'file': block_path, 'offset': offset})
            canvas_width = max(canvas_width, block_width)
            canvas_height = max(canvas_height, block_height)

        if not canvas_blocks:
            print(f"No usable screen blocks for {conversation_id}; falling back to audio-only.")
            if audio_ok:
                os.replace(audio_temp_path, mp3_path)
                print(f"Success! Audio-only recording saved to {mp3_path}")
            else:
                success = False
            return success

        total_duration = 1.0
        if timeline_start and timeline_end:
            total_duration = max(total_duration, (timeline_end - timeline_start).total_seconds())

        if assemble_final_video(
            canvas_blocks, audio_temp_path if audio_ok else None,
            total_duration, canvas_width, canvas_height, mp4_path
        ):
            print(f"Success! Combined recording saved to {mp4_path}")
        else:
            print(f"Failed to create the final merged recording for {conversation_id}")
            success = False

        return success
    finally:
        cleanup_temp_files_dict(participant_files)
        for entry in screen_entries:
            if os.path.exists(entry['file']):
                os.remove(entry['file'])
        for block_path in block_temp_paths:
            if os.path.exists(block_path):
                os.remove(block_path)
        if os.path.exists(audio_temp_path):
            os.remove(audio_temp_path)

def main():
    """Main function to orchestrate the download and merge process."""
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print(f"Usage:")
        print(f"  Single mode:  python {sys.argv[0]} <conversation_id>")
        print(f"  Batch mode:   python {sys.argv[0]} -batch [file_path]")
        print(f"                (default batch file: input/download_bulk_recordings.txt)")
        sys.exit(1)

    # Check for batch mode
    if sys.argv[1] in ("-batch", "--batch"):
        batch_file = get_default_input_file(__file__, "txt")
        if len(sys.argv) == 3:
            batch_file = sys.argv[2]

        conversation_ids = read_conversation_ids_from_file(batch_file)
        if not conversation_ids:
            print("No conversation IDs to process. Exiting.")
            sys.exit(1)

        print(f"\n=== Starting batch processing of {len(conversation_ids)} recordings (3 concurrent) ===")
        start_time = time.time()

        # Pre-filter already-completed IDs before submitting to threads.
        pending = []
        skipped_count = 0
        for cid in conversation_ids:
            if output_exists(cid):
                print(f"Skipping {cid} - output file already exists.")
                skipped_count += 1
            else:
                pending.append(cid)

        success_count = 0
        failure_count = 0
        total = len(conversation_ids)

        def process_worker(index, conversation_id):
            """Worker executed in a thread pool. Creates its own API client."""
            tprint(f"\n[{index}/{total}] Processing: {conversation_id}")
            try:
                worker_client = get_api_client()
                worker_api = PureCloudPlatformClientV2.RecordingApi(worker_client)
                return conversation_id, process_single_recording(
                    conversation_id, worker_api, skip_existing=False
                )
            except Exception as e:
                tprint(f"Error processing {conversation_id}: {e}")
                return conversation_id, False

        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {
                executor.submit(process_worker, skipped_count + i + 1, cid): cid
                for i, cid in enumerate(pending)
            }
            for future in as_completed(futures):
                _, result = future.result()
                if result:
                    success_count += 1
                else:
                    failure_count += 1

        elapsed_time = time.time() - start_time
        print(f"\n=== Batch processing complete ===")
        print(f"Successfully processed: {success_count}")
        print(f"Failed: {failure_count}")
        print(f"Skipped (already exist): {skipped_count}")
        print(f"Total: {total}")
        print(f"Time elapsed: {elapsed_time:.2f} seconds")
        
    else:
        # Single mode (original behavior)
        conversation_id = sys.argv[1]

        if output_exists(conversation_id):
            print(f"Output file for {conversation_id} already exists in {OUTPUT_DIR}. Please remove it first.")
            sys.exit(1)

        api_client = get_api_client()
        recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)

        if not process_single_recording(conversation_id, recording_api, skip_existing=False):
            print("\nFailed to process the recording.")

if __name__ == '__main__':
    main()
