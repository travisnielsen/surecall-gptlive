import argparse
import json
import math
import re
import shutil
import subprocess
import tempfile
import wave
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_CALL_ID = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
_WAVEFORM_POINTS = 1400
_REPO_ROOT = Path(__file__).resolve().parents[4]
_WEB_ROOT = _REPO_ROOT / "docs" / "web"
# Observer output fields that may be published; event and turn IDs are never copied.
_OBSERVER_FIELDS = (
    "checkpoint",
    "intent",
    "street_number",
    "street_name",
    "city",
    "issue_description",
    "safety",
    "safety_recheck_required",
    "review_decision",
    "sms_decision",
    "order_selection",
    "close_decision",
    "topic",
)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Unable to read {path.name}: {error}") from error


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _nonnegative_ms(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative number")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field} must be a non-negative number") from error
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field} must be a non-negative number")
    return round(number)


def _timestamp(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid timestamp: {value!r}") from error
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp has no time zone: {value!r}")
    return parsed


def _recording_start(source: Path) -> datetime:
    rows = _read_json(source / "recording_references.json")
    first = rows[0] if isinstance(rows, list) and rows else None
    if not isinstance(first, dict) or "recording_started_at_utc" not in first:
        raise ValueError("recording_references.json has no recording_started_at_utc")
    return _timestamp(first["recording_started_at_utc"])


def _public_transcript(source: Path) -> list[dict[str, str]]:
    rows = _read_json(source / "transcript.json")
    if not isinstance(rows, list):
        raise ValueError("transcript.json must contain a list")
    transcript = []
    for row in rows:
        if not isinstance(row, dict) or row.get("speaker") not in {"caller", "agent"}:
            raise ValueError("transcript rows must identify the caller or agent")
        text = row.get("text")
        if not isinstance(text, str):
            raise ValueError("transcript row text must be a string")
        if text.strip():
            transcript.append({"speaker": row["speaker"], "text": text.strip()})
    if not transcript:
        raise ValueError("transcript.json contains no readable turns")
    return transcript


def _public_channels(source: Path) -> list[dict[str, list[str]]]:
    rows = _read_json(source / "recording_references.json")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        raise ValueError("recording_references.json has no channel mapping")
    speakers = rows[0].get("channel_speakers")
    if (
        not isinstance(speakers, list)
        or not all(isinstance(speaker, str) for speaker in speakers)
        or len(set(speakers)) != len(speakers)
        or not {"caller", "agent"}.issubset(speakers)
    ):
        raise ValueError("recording channel mapping must include caller and agent")
    return [{"channel_speakers": speakers}]


def _public_waveform(recording_path: Path, channel_speakers: list[str]) -> dict[str, Any]:
    try:
        with wave.open(str(recording_path), "rb") as recording:
            if recording.getcomptype() != "NONE":
                raise ValueError("recording WAV must use uncompressed PCM")
            channel_count = recording.getnchannels()
            sample_width = recording.getsampwidth()
            frame_rate = recording.getframerate()
            frame_count = recording.getnframes()
            frame_data = recording.readframes(frame_count)
    except (OSError, wave.Error) as error:
        raise ValueError(f"unable to read recording WAV: {error}") from error

    if sample_width not in {1, 2, 3, 4} or frame_rate <= 0 or frame_count <= 0:
        raise ValueError("recording WAV has an unsupported format or no audio frames")
    if len(channel_speakers) > channel_count:
        raise ValueError("recording channel mapping exceeds the WAV channel count")
    frame_width = channel_count * sample_width
    if len(frame_data) != frame_count * frame_width:
        raise ValueError("recording WAV ended before all audio frames could be read")

    peaks = [[0] * _WAVEFORM_POINTS for _ in channel_speakers]
    for frame_index in range(frame_count):
        bucket = min(_WAVEFORM_POINTS - 1, frame_index * _WAVEFORM_POINTS // frame_count)
        frame_offset = frame_index * frame_width
        for channel_index in range(len(channel_speakers)):
            sample_offset = frame_offset + channel_index * sample_width
            sample_bytes = frame_data[sample_offset : sample_offset + sample_width]
            sample = sample_bytes[0] - 128 if sample_width == 1 else int.from_bytes(
                sample_bytes, byteorder="little", signed=True
            )
            peaks[channel_index][bucket] = max(peaks[channel_index][bucket], abs(sample))

    waveforms = []
    for channel_peaks in peaks:
        ordered_peaks = sorted(channel_peaks)
        scale = ordered_peaks[int((len(ordered_peaks) - 1) * 0.99)] or 1
        waveforms.append([min(1.0, peak / scale) for peak in channel_peaks])
    return {"duration": frame_count / frame_rate, "waveforms": waveforms}


def _trim_wav(source: Path, destination: Path, seconds: float) -> None:
    try:
        with wave.open(str(source), "rb") as recording:
            skip = round(seconds * recording.getframerate())
            if skip >= recording.getnframes():
                raise ValueError("trim start must be shorter than the recording")
            params = recording.getparams()
            recording.setpos(skip)
            frames = recording.readframes(recording.getnframes() - skip)
        with wave.open(str(destination), "wb") as trimmed:
            trimmed.setparams(params)
            trimmed.writeframes(frames)
    except (OSError, wave.Error) as error:
        raise ValueError(f"unable to trim recording WAV: {error}") from error


def _encode_mp3(source: Path, destination: Path) -> None:
    command = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "96k",
    ]
    command.append(str(destination))
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as error:
        message = "ffmpeg is required for MP3 compression and must be available on PATH"
        raise ValueError(message) from error
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or f"exit code {error.returncode}"
        raise ValueError(f"ffmpeg failed to encode MP3 audio: {detail}") from error


def _observer_summary(checkpoint: Any, output: Any) -> dict[str, Any]:
    """Reduce one call observer reply to its publishable findings."""
    try:
        reply = json.loads(json.loads(output)[0]["parts"][0]["content"])
        observation = reply["observations"][0]
        facts = {
            "checkpoint": checkpoint,
            **{key: observation.get(key) for key in _OBSERVER_FIELDS[1:]},
        }
        for key in ("street_number", "street_name", "city"):
            facts[key] = ", ".join(str(item["value"]) for item in facts[key] or []) or None
    except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError) as error:
        raise ValueError("call observer reply is not in the expected format") from error
    return {
        key: value for key, value in facts.items()
        if value not in (None, "", "unknown") and not (key == "topic" and value == "relevant")
    }


def _sanitize_timeline(
    events: list[Any], include_delegation_details: bool = False
) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(events, list):
        raise ValueError("timeline must contain an events list")
    public_events = []
    for event in events:
        if not isinstance(event, dict) or event.get("kind") != "delegation":
            continue
        status = event.get("status", "unknown")
        if not isinstance(status, str):
            raise ValueError("delegation status must be a string")
        public_events.append(
            {
                "kind": "delegation",
                "start_ms": _nonnegative_ms(event.get("start_ms"), "delegation start_ms"),
                "duration_ms": _nonnegative_ms(
                    event.get("duration_ms", 0), "delegation duration_ms"
                ),
                "status": status,
            }
        )
        if include_delegation_details:
            if "decisions" in event:
                decisions = event["decisions"]
                if not isinstance(decisions, list) or not all(
                    isinstance(value, str) for value in decisions
                ):
                    raise ValueError("delegation decisions must be a list of strings")
                public_events[-1]["decisions"] = decisions
            if "observer" in event:
                observer = event["observer"]
                if not isinstance(observer, list) or not all(
                    isinstance(item, dict) for item in observer
                ):
                    raise ValueError("delegation observer findings must be a list of objects")
                public_events[-1]["observer"] = [
                    {
                        key: item[key] for key in _OBSERVER_FIELDS
                        if isinstance(item.get(key), str | bool)
                    }
                    for item in observer
                ]
            if "response" in event:
                response = event["response"]
                if not isinstance(response, list) or not all(
                    isinstance(item, dict)
                    and item.get("type") in {"thinking", "commentary"}
                    and isinstance(item.get("content"), str)
                    for item in response
                ):
                    raise ValueError("delegation response must contain thinking/commentary content")
                public_events[-1]["response"] = [
                    {"type": item["type"], "content": item["content"]} for item in response
                ]
    return {"events": public_events}


def _public_timeline(
    source: Path, trace_json: Path | None, include_delegation_details: bool = False
) -> dict[str, list[dict[str, Any]]]:
    if trace_json:
        rows = _read_json(trace_json)
        if not isinstance(rows, list):
            raise ValueError("trace JSON must contain a list of spans")
        # Gateway span times share the recording's wall clock. Voice agent media offsets drift.
        started = _recording_start(source)
        decisions: dict[str, list[str]] = {}
        responses: dict[str, Any] = {}
        if include_delegation_details:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                dimensions = row.get("customDimensions") or {}
                identifier = dimensions.get("app.delegation.id")
                directive = dimensions.get("app.directive")
                if (
                    row.get("name") == "gateway.directive"
                    and identifier
                    and directive
                    and dimensions.get("app.outcome") == "success"
                ):
                    decisions.setdefault(identifier, []).append(directive)
                identifier = dimensions.get("microsoft.foundry.voice.delegation.id")
                output = dimensions.get("microsoft.foundry.voice.delegation.output")
                if identifier and output is not None:
                    try:
                        responses[identifier] = json.loads(output)
                    except (TypeError, json.JSONDecodeError) as error:
                        raise ValueError("delegation response is not valid JSON") from error
        events = []
        replies: dict[str, Any] = {}
        observations: list[tuple[datetime, str, Any]] = []
        if include_delegation_details:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                dimensions = row.get("customDimensions") or {}
                identifier = dimensions.get("gen_ai.response.id")
                if not identifier:
                    continue
                if str(row.get("name", "")).startswith("invoke_agent call-observer"):
                    replies[identifier] = dimensions.get("gen_ai.output.messages")
                elif row.get("name") == "gateway.call_observer.observe":
                    observations.append((
                        _timestamp(row.get("timestamp")), identifier,
                        dimensions.get("app.checkpoint"),
                    ))
        for row in rows:
            if not isinstance(row, dict) or row.get("name") != "gateway.delegation":
                continue
            dimensions = row.get("customDimensions") or {}
            events.append(
                {
                    "kind": "delegation",
                    "start_ms": (_timestamp(row.get("timestamp")) - started).total_seconds()
                    * 1000,
                    "duration_ms": row.get("duration", 0),
                    "status": dimensions.get("app.outcome", "unknown"),
                }
            )
            identifier = dimensions.get("app.delegation.id")
            if identifier in decisions:
                events[-1]["decisions"] = list(dict.fromkeys(decisions[identifier]))
            if identifier in responses:
                events[-1]["response"] = responses[identifier]
            begin = _timestamp(row.get("timestamp"))
            end = begin + timedelta(milliseconds=float(row.get("duration") or 0))
            findings = [
                _observer_summary(checkpoint, replies[reply])
                for observed, reply, checkpoint in sorted(observations, key=lambda item: item[0])
                if begin <= observed <= end and reply in replies
            ]
            if findings:
                events[-1]["observer"] = findings
        return _sanitize_timeline(events, include_delegation_details)
    path = source / "call-timeline.json"
    if not path.exists():
        return {"events": []}
    payload = _read_json(path)
    if not isinstance(payload, dict) or not isinstance(payload.get("events", []), list):
        raise ValueError("call-timeline.json must contain an events list")
    return _sanitize_timeline(payload.get("events", []), include_delegation_details)


def publish_call(
    source: Path,
    call_id: str,
    title: str,
    description: str,
    web_root: Path = _WEB_ROOT,
    trace_json: Path | None = None,
    compress_mp3: bool = False,
    trim_start: float = 0,
    include_delegation_details: bool = False,
) -> Path:
    if not _CALL_ID.fullmatch(call_id):
        raise ValueError("call id must contain lowercase letters, numbers, and hyphens")
    if not title.strip():
        raise ValueError("title cannot be empty")
    source = source.resolve()
    if not source.is_dir():
        raise ValueError(f"evidence folder does not exist: {source}")
    audio_files = sorted((source / "artifacts").glob("*.wav"))
    if len(audio_files) != 1:
        raise ValueError("evidence folder must contain exactly one WAV in artifacts/")

    transcript = _public_transcript(source)
    channels = _public_channels(source)
    timeline = _public_timeline(source, trace_json, include_delegation_details)
    if not math.isfinite(trim_start) or trim_start < 0:
        raise ValueError("trim start must be a non-negative number of seconds")
    for event in timeline["events"]:
        event["start_ms"] = max(0, event["start_ms"] - round(trim_start * 1000))
    catalog_path = web_root / "calls" / "index.json"
    if catalog_path.exists():
        catalog = _read_json(catalog_path)
        if not isinstance(catalog, dict) or not isinstance(catalog.get("calls"), list):
            raise ValueError("calls/index.json must contain a calls list")
    else:
        catalog = {"schema_version": 1, "calls": []}
    if any(call.get("id") == call_id for call in catalog["calls"] if isinstance(call, dict)):
        raise FileExistsError(f"call id already exists in the catalog: {call_id}")

    call_dir = web_root / "calls" / call_id
    if call_dir.exists():
        raise FileExistsError(f"call directory already exists: {call_dir}")
    recording_name = "recording.mp3" if compress_mp3 else "recording.wav"
    with tempfile.TemporaryDirectory() as temporary_directory:
        recording_source = audio_files[0]
        if trim_start:
            recording_source = Path(temporary_directory) / "trimmed.wav"
            _trim_wav(audio_files[0], recording_source, trim_start)
        waveform = _public_waveform(recording_source, channels[0]["channel_speakers"])
        if compress_mp3:
            encoded = Path(temporary_directory) / recording_name
            _encode_mp3(recording_source, encoded)
            recording_source = encoded
        call_dir.mkdir(parents=True)
        shutil.copyfile(recording_source, call_dir / recording_name)
    _write_json(call_dir / "transcript.json", transcript)
    _write_json(call_dir / "recording_references.json", channels)
    _write_json(call_dir / "call-timeline.json", timeline)
    _write_json(call_dir / "waveform.json", waveform)

    asset_root = f"calls/{call_id}"
    call = {
        "id": call_id,
        "title": title.strip(),
        "description": description.strip(),
        "recording": f"{asset_root}/{recording_name}",
        "transcript": f"{asset_root}/transcript.json",
        "recording_references": f"{asset_root}/recording_references.json",
        "timeline": f"{asset_root}/call-timeline.json",
        "waveform": f"{asset_root}/waveform.json",
    }
    catalog["calls"].append(call)
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(catalog_path, catalog)
    return call_dir


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Add a reviewed synthetic call to the public static-site catalog."
    )
    parser.add_argument("evidence_folder", type=Path)
    parser.add_argument("--id", required=True, dest="call_id", help="lowercase catalog slug")
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", default="")
    parser.add_argument(
        "--include-delegation-details",
        action="store_true",
        help="publish reviewed gateway actions and GPT-Live response content (synthetic data only)",
    )
    parser.add_argument(
        "--trace-json",
        type=Path,
        help=(
            "optional raw span JSON from the call-analysis script; "
            "delegation timings, plus reviewed details when explicitly enabled"
        ),
    )
    parser.add_argument(
        "--compress-mp3",
        action="store_true",
        help="publish a 96 kbps MP3 instead of WAV (requires FFmpeg with libmp3lame on PATH)",
    )
    parser.add_argument(
        "--trim-start",
        type=float,
        default=0,
        metavar="SECONDS",
        help="cut this much audio from the start, such as a ringback tone",
    )
    parser.add_argument(
        "--confirm-public",
        action="store_true",
        help="confirm that the recording and transcript are safe for public access",
    )
    args = parser.parse_args()
    if not args.confirm_public:
        parser.error(
            "call data is copied into the public site; review it and pass --confirm-public"
        )
    try:
        call_dir = publish_call(
            args.evidence_folder,
            args.call_id,
            args.title,
            args.description,
            trace_json=args.trace_json,
            compress_mp3=args.compress_mp3,
            trim_start=args.trim_start,
            include_delegation_details=args.include_delegation_details,
        )
    except (FileExistsError, ValueError) as error:
        parser.error(str(error))
    print(f"Published {args.title.strip()} to {call_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
