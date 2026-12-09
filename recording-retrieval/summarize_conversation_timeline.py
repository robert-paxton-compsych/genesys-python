"""Build a chronological timeline from an export produced by export_conversation_and_recording_data.py."""

import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)

OUTPUT_DIR = ROOT_DIR / "output" / "recording-retrieval"

JSON_BLOCK = re.compile(
    r"--- BEGIN RAW DATA \(JSON\) ---\s*(.*?)\s*--- END RAW DATA \(JSON\) ---",
    re.DOTALL,
)

MEDIA_COLLECTIONS = (
    "calls",
    "callbacks",
    "chats",
    "cobrowsesessions",
    "emails",
    "messages",
    "internal_messages",
    "screen_monitorings",
    "screenshares",
    "social_expressions",
    "videos",
)


def load_report(source):
    """Accept a report .txt path, a raw .json path, or a bare conversation id."""
    candidate = Path(source)
    if not candidate.exists():
        candidate = OUTPUT_DIR / f"{source}.txt"
    if not candidate.exists():
        raise FileNotFoundError(f"Could not locate export for: {source}")

    text = candidate.read_text(encoding="utf-8")
    match = JSON_BLOCK.search(text)
    return json.loads(match.group(1) if match else text), candidate


def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_offset(delta):
    if delta is None:
        return "        "
    total = int(delta.total_seconds())
    sign = "-" if total < 0 else "+"
    total = abs(total)
    return f"{sign}{total // 60:03d}:{total % 60:02d}"


def fmt_duration(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}m{seconds % 60:02d}s"


def actor_label(participant):
    name = participant.get("name") or "(unnamed)"
    purpose = participant.get("purpose") or participant.get("participant_type") or "?"
    return f"{purpose}:{name}"


def collect_events(conversation):
    """Flatten participants, media segments, wrap-up and transfers into one event list."""
    events = []
    holds = defaultdict(float)
    talk = defaultdict(float)

    def add(ts, category, actor, detail):
        if ts is not None:
            events.append((ts, category, actor, detail))

    add(parse_ts(conversation.get("start_time")), "CONVERSATION", "-", "conversation started")
    add(parse_ts(conversation.get("end_time")), "CONVERSATION", "-", "conversation ended")

    for participant in conversation.get("participants") or []:
        actor = actor_label(participant)
        queue = participant.get("queue_name")
        joined = f"joined ({participant.get('participant_type')})"
        if queue:
            joined += f" queue={queue}"
        if participant.get("address"):
            joined += f" address={participant['address'].split(';')[0]}"
        add(parse_ts(participant.get("start_time")), "PARTICIPANT", actor, joined)
        add(parse_ts(participant.get("end_time")), "PARTICIPANT", actor, "left")

        routing = participant.get("conversation_routing_data") or {}
        if routing:
            skills = [s.get("id") for s in routing.get("skills") or []]
            add(
                parse_ts(participant.get("start_time")),
                "ROUTING",
                actor,
                f"priority={routing.get('priority')} skills={','.join(filter(None, skills)) or 'none'}",
            )

        for collection in MEDIA_COLLECTIONS:
            for media in participant.get(collection) or []:
                media_kind = collection.rstrip("s")
                for segment in media.get("segments") or []:
                    start = parse_ts(segment.get("start_time"))
                    end = parse_ts(segment.get("end_time"))
                    seg_type = segment.get("type")
                    duration = (end - start).total_seconds() if start and end else 0.0
                    if seg_type == "Hold":
                        holds[actor] += duration
                    elif seg_type == "Interact":
                        talk[actor] += duration

                    detail = f"{seg_type} for {fmt_duration(duration)}"
                    if segment.get("how_ended"):
                        detail += f" -> {segment['how_ended']}"
                    if segment.get("disconnect_type"):
                        detail += f" ({segment['disconnect_type']})"
                    add(start, media_kind.upper(), actor, detail)

                error = media.get("error_info")
                if error:
                    add(
                        parse_ts(media.get("disconnected_time")),
                        "ERROR",
                        actor,
                        f"{error.get('code')}: {error.get('message')}",
                    )

                if media.get("recording_id"):
                    add(
                        parse_ts(media.get("connected_time")),
                        "RECORDING",
                        actor,
                        f"recording_id={media['recording_id']} state={media.get('recording_state')}",
                    )

        wrapup = participant.get("wrapup") or {}
        if wrapup.get("end_time"):
            add(
                parse_ts(wrapup.get("end_time")),
                "WRAPUP",
                actor,
                f"{wrapup.get('name')} ({wrapup.get('duration_seconds')}s)",
            )

    for transfer in conversation.get("recent_transfers") or []:
        destination = transfer.get("destination") or {}
        target = destination.get("user_id") or destination.get("address") or "?"
        add(
            parse_ts(transfer.get("date_issued")),
            "TRANSFER",
            (transfer.get("initiator") or {}).get("user_id") or "system",
            f"{transfer.get('transfer_type')} -> {target} [{transfer.get('state')}]",
        )

    events.sort(key=lambda item: item[0])
    return events, holds, talk


def collect_recording_events(sections):
    events = []
    summary = (sections.get("recordings_summary") or {}).get("data") or []
    for item in summary:
        if not isinstance(item, dict):
            continue
        events.append(
            (
                parse_ts(item.get("start_time")),
                "RECORDING",
                "-",
                f"id={item.get('id')} media={item.get('media')} state={item.get('file_state')}",
            )
        )
    return [event for event in events if event[0] is not None]


def render(report, source_path):
    sections = report.get("sections") or {}
    conversation_section = sections.get("conversation") or {}
    conversation = conversation_section.get("data") or {}
    if not conversation:
        raise ValueError("Export contains no conversation data")

    events, holds, talk = collect_events(conversation)
    events.extend(collect_recording_events(sections))
    events.sort(key=lambda item: item[0])

    origin = parse_ts(conversation.get("start_time")) or events[0][0]
    lines = [
        "Genesys Conversation Timeline",
        f"Source: {source_path}",
        f"Conversation ID: {report.get('conversation_id')}",
        f"Window: {conversation.get('start_time')} -> {conversation.get('end_time')} (UTC)",
        f"Recording state: {conversation.get('recording_state')}",
        "",
        f"{'offset':>8}  {'utc time':<12}  {'category':<12}  {'actor':<34}  detail",
        f"{'-' * 8}  {'-' * 12}  {'-' * 12}  {'-' * 34}  {'-' * 40}",
    ]

    for ts, category, actor, detail in events:
        lines.append(
            f"{fmt_offset(ts - origin):>8}  {ts.strftime('%H:%M:%S.%f')[:-3]:<12}  "
            f"{category:<12}  {str(actor)[:34]:<34}  {detail}"
        )

    lines.append("")
    lines.append("Handling summary (talk / hold per participant)")
    for actor in sorted(set(talk) | set(holds)):
        lines.append(
            f"  {actor:<40} talk={fmt_duration(talk.get(actor, 0)):>8}  hold={fmt_duration(holds.get(actor, 0)):>8}"
        )

    recordings = (sections.get("recordings_summary") or {}).get("data")
    lines.append("")
    if recordings:
        lines.append(f"Recordings returned: {len(recordings)}")
    else:
        lines.append(
            "Recordings returned: 0 — recording_state=NONE on every call leg, so no media was captured "
            "(check the queue/user recording policy rather than the retrieval script)."
        )

    return "\n".join(lines) + "\n"


def main():
    if len(sys.argv) != 2:
        print(f"Usage: python {sys.argv[0]} <conversation_id | path-to-export>")
        sys.exit(1)

    report, source_path = load_report(sys.argv[1].strip())
    rendered = render(report, source_path)
    print(rendered)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUT_DIR / f"{report.get('conversation_id')}_timeline.txt"
    out_path.write_text(rendered, encoding="utf-8")
    print(f"Timeline written to: {out_path}")


if __name__ == "__main__":
    main()
