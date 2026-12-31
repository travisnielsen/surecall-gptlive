---
name: publish-call
description: >-
  Prepare and add a reviewed synthetic call recording and transcript to the public static call
  catalog. Use when asked to publish a test call, add a call to the static site, or update the
  public replay catalog. Call recordings and transcripts published through this workflow are
  accessible to anyone.
---

# Publish a test call

Only publish synthetic test evidence that has been reviewed and is intended for public access.
The static site serves the recording and transcript to anyone. Do not use this workflow for
real callers or production call evidence.

## Prepare the evidence

Extract the evidence ZIP into a local-only folder, such as `.private/call-data/<call-folder>/`.
The folder must contain `transcript.json`, `recording_references.json`, and exactly one WAV file
under `artifacts/`. The publisher keeps only caller/agent transcript text, the audio channel
mapping, delegation timing/status, and a 1,400-point-per-channel waveform summary. It omits
internal call/session IDs and raw trace content.

To show gateway delegation processing time, fetch the call's trace spans into a private file:

```bash
uv run --no-project .github/skills/call-analysis/scripts/call_timeline.py <trace-id> --json --no-logs > .private/call-data/trace-spans.json
```

The raw trace JSON can contain transcript and other call content. Keep it under `.private/`; the
publisher extracts only the start, duration and outcome of `gateway.delegation` spans. It places
them using `recording_started_at_utc` from `recording_references.json`; voice agent media offsets
drift from the recording and are not used. A call without gateway spans gets no markers.

## Publish

Inspect the recording and transcript and confirm they contain only synthetic demo data. Then run
from the repository root with a unique lowercase call ID:

```bash
uv run --no-project .github/skills/publish-call/scripts/publish_call.py \
  .private/call-data/<call-folder> \
  --id <call-id> \
  --title "Call title" \
  --description "Short public summary" \
  --trace-json .private/call-data/trace-spans.json \
  --compress-mp3 \
  --confirm-public
```

Omit `--trace-json` when the evidence folder already has a sanitized `call-timeline.json` or when
no gateway markers are available. `--compress-mp3` is optional; when provided, the publisher uses
FFmpeg with the `libmp3lame` encoder (must be on `PATH`) to publish a 96 kbps MP3 instead of the
source WAV, preserving its channel count. Without the flag, the WAV is published unchanged. FFmpeg
is an optional system dependency, not a Python package dependency.
`--confirm-public` is required because the output is public.

The script adds minimized assets, including `waveform.json`, under `docs/web/calls/<call-id>/` and
registers the call in `docs/web/calls/index.json`. The page uses this summary to render the waveform
without downloading audio until playback. Review the generated files, then push the changes to `main`; the
GitHub Pages workflow publishes `docs/web/`. To remove a call, remove its catalog entry and
matching call directory in the same change.
