import json
import subprocess
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

import pytest

query = run_path(
    str(
        Path(__file__).resolve().parents[1]
        / ".github/skills/call-analysis/scripts/call_timeline.py"
    )
)["query"]


@pytest.mark.parametrize("dimensions", [None, ""])
def test_query_accepts_spans_without_custom_dimensions(
    monkeypatch: pytest.MonkeyPatch, dimensions: str | None
) -> None:
    table = {"columns": [{"name": "customDimensions"}], "rows": [[dimensions]]}
    result = SimpleNamespace(returncode=0, stdout=json.dumps({"tables": [table]}))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)

    assert query("app", "1h", "dependencies") == [{"customDimensions": {}}]
