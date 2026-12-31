import json
import shutil
import struct
import wave
from pathlib import Path
from runpy import run_path

import pytest

publish_call = run_path(
    str(Path(__file__).resolve().parents[1] / ".github/skills/publish-call/scripts/publish_call.py")
)["publish_call"]


def write_evidence(folder: Path) -> None:
    (folder / "artifacts").mkdir(parents=True)
    with wave.open(str(folder / "artifacts" / "recording.wav"), "wb") as recording:
        recording.setnchannels(2)
        recording.setsampwidth(2)
        recording.setframerate(24000)
        frames = bytearray()
        for index in range(24000):
            bucket = index * 1400 // 24000
            agent = 500 if bucket == 0 else 1000
            caller = 1500 if bucket == 0 else 2000
            frames.extend(struct.pack("<hh", agent, caller))
        recording.writeframes(frames)
    (folder / "transcript.json").write_text(
        json.dumps(
            [
                {"speaker": "caller", "text": "Test caller.", "run_id": "private-run"},
                {"speaker": "agent", "text": "Test response.", "turn_id": "private-turn"},
            ]
        ),
        encoding="utf-8",
    )
    (folder / "recording_references.json").write_text(
        json.dumps(
            [
                {
                    "channel_speakers": ["agent", "caller"],
                    "server_call_id": "private-call-id",
                }
            ]
        ),
        encoding="utf-8",
    )
    (folder / "call-timeline.json").write_text(
        json.dumps(
            {
                "trace_id": "private-trace-id",
                "events": [
                    {
                        "kind": "delegation",
                        "start_ms": 1000,
                        "duration_ms": 250,
                        "status": "accepted",
                    },
                    {"kind": "private-event", "start_ms": 1100, "detail": "omit this"},
                ],
            }
        ),
        encoding="utf-8",
    )


def test_publish_call_copies_only_public_call_fields(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    write_evidence(source)
    web_root = tmp_path / "web"

    call_dir = publish_call(source, "demo-call", "Demo call", "Synthetic test", web_root)

    assert (call_dir / "recording.wav").read_bytes() == (
        source / "artifacts" / "recording.wav"
    ).read_bytes()
    assert json.loads((call_dir / "transcript.json").read_text(encoding="utf-8")) == [
        {"speaker": "caller", "text": "Test caller."},
        {"speaker": "agent", "text": "Test response."},
    ]
    assert json.loads((call_dir / "recording_references.json").read_text(encoding="utf-8")) == [
        {"channel_speakers": ["agent", "caller"]}
    ]
    assert json.loads((call_dir / "call-timeline.json").read_text(encoding="utf-8")) == {
        "events": [
            {"kind": "delegation", "start_ms": 1000, "duration_ms": 250, "status": "accepted"}
        ]
    }
    waveform = json.loads((call_dir / "waveform.json").read_text(encoding="utf-8"))
    assert waveform["duration"] == 1
    assert [len(channel) for channel in waveform["waveforms"]] == [1400, 1400]
    assert waveform["waveforms"][0][0] == pytest.approx(0.5)
    assert waveform["waveforms"][1][0] == pytest.approx(0.75)
    catalog = json.loads((web_root / "calls" / "index.json").read_text(encoding="utf-8"))
    assert catalog["calls"][0]["id"] == "demo-call"
    assert catalog["calls"][0]["waveform"] == "calls/demo-call/waveform.json"
    assert catalog["calls"][0]["recording"] == "calls/demo-call/recording.wav"
    assert "private-trace-id" not in json.dumps(catalog)


def test_publish_call_rejects_duplicate_ids(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    write_evidence(source)
    web_root = tmp_path / "web"
    publish_call(source, "demo-call", "Demo call", "", web_root)
    publish_call(source, "another-call", "Another call", "", web_root)

    catalog = json.loads((web_root / "calls" / "index.json").read_text(encoding="utf-8"))
    assert [call["id"] for call in catalog["calls"]] == ["demo-call", "another-call"]

    with pytest.raises(FileExistsError, match="already exists"):
        publish_call(source, "demo-call", "Another call", "", web_root)


def test_publish_call_can_publish_mp3_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    write_evidence(source)
    web_root = tmp_path / "web"

    def fake_encode_mp3(recording: Path, destination: Path) -> None:
        assert recording == source / "artifacts" / "recording.wav"
        destination.write_bytes(b"synthetic MP3 recording")

    monkeypatch.setitem(publish_call.__globals__, "_encode_mp3", fake_encode_mp3)
    call_dir = publish_call(
        source,
        "compressed-call",
        "Compressed call",
        "",
        web_root,
        compress_mp3=True,
    )

    assert (call_dir / "recording.mp3").read_bytes() == b"synthetic MP3 recording"
    assert not (call_dir / "recording.ogg").exists()
    assert not (call_dir / "recording.wav").exists()
    catalog = json.loads((web_root / "calls" / "index.json").read_text(encoding="utf-8"))
    assert catalog["calls"][0]["recording"] == "calls/compressed-call/recording.mp3"


def test_publish_call_encodes_mp3_when_ffmpeg_is_available(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is optional for the publisher")
    source = tmp_path / "source"
    source.mkdir()
    write_evidence(source)

    call_dir = publish_call(
        source,
        "mp3-call",
        "MP3 call",
        "",
        tmp_path / "web",
        compress_mp3=True,
    )

    assert (call_dir / "recording.mp3").is_file()
    assert not (call_dir / "recording.ogg").exists()
    assert not (call_dir / "recording.wav").exists()


def test_publish_call_projects_only_delegation_fields_from_trace_json(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    write_evidence(source)
    references = source / "recording_references.json"
    rows = json.loads(references.read_text(encoding="utf-8"))
    rows[0]["recording_started_at_utc"] = "2026-01-01T00:00:00.500000Z"
    references.write_text(json.dumps(rows), encoding="utf-8")
    trace_json = tmp_path / "trace.json"
    trace_json.write_text(
        json.dumps(
            [
                {"customDimensions": None},
                {
                    "name": "gateway.delegation",
                    "timestamp": "2026-01-01T00:00:01.5000000Z",
                    "duration": 250,
                    "customDimensions": {
                        "app.outcome": "success",
                        "app.delegation.id": "private trace text",
                    },
                },
                {
                    # The voice agent's media offset is on a different clock.
                    "name": "delegation",
                    "timestamp": "2026-01-01T00:00:02Z",
                    "duration": 100,
                    "customDimensions": {
                        "gen_ai.operation.name": "delegation",
                        "microsoft.foundry.voice.delegation.native_offset_ms": "9000",
                        "microsoft.foundry.voice.delegation.output": "private transcript text",
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    web_root = tmp_path / "web"

    call_dir = publish_call(
        source,
        "trace-call",
        "Trace call",
        "",
        web_root,
        trace_json=trace_json,
    )

    public_timeline = (call_dir / "call-timeline.json").read_text(encoding="utf-8")
    assert json.loads(public_timeline) == {
        "events": [
            {"kind": "delegation", "start_ms": 1000, "duration_ms": 250, "status": "success"}
        ]
    }
    assert "private" not in public_timeline
