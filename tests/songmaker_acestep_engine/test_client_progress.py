from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from support.acestep_http import mock_http_response as _mock_response
from support.log_fields import logged_events

from songmaker_acestep_engine.client import AceStepClient
from songmaker_acestep_engine.progress import AceStepPhase, AceStepProgress

pytestmark = pytest.mark.integration


def _running_entry(progress_text: str, **item: object) -> dict[str, object]:
    """A running ``/query_result`` entry shaped like the fork's local cache."""
    return {
        "task_id": "abc",
        "status": 0,
        "progress_text": progress_text,
        "result": json.dumps([{"file": "", "status": 0, **item}]),
    }


def _poll_reporting_progress(*running_entries: dict[str, object]) -> list[AceStepProgress]:
    reported: list[AceStepProgress] = []
    success_resp = json.dumps({
        "data": [{
            "task_id": "abc",
            "status": 1,
            "result": json.dumps([{"file": "/v1/audio?path=test.wav", "seed_value": "1"}]),
        }],
    }).encode()
    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.sleep"),
    ):
        mock_open_http.side_effect = [
            *(_mock_response(json.dumps({"data": [entry]}).encode()) for entry in running_entries),
            _mock_response(success_resp),
        ]
        client = AceStepClient(host="localhost", port=8001)
        result = client._poll_result("abc", on_progress=reported.append)
    assert result.audio_path == "/v1/audio?path=test.wav"
    return reported


def test_poll_reports_the_structured_progress_and_ignores_the_log_text() -> None:
    reported = _poll_reporting_progress(
        _running_entry("Loading checkpoint shards 4/4 [00:03<00:00]", progress=0.1, stage="LM"),
        _running_entry("0/1 [00:00<?, ?it/s]", progress=0.75, stage="Generating music"),
    )

    assert [(p.phase, p.fraction) for p in reported] == [
        (AceStepPhase.WRITING, 0.0),
        (AceStepPhase.RENDERING, pytest.approx(0.5)),
    ]


def test_poll_reports_a_cold_task_as_loading_its_model_until_acestep_starts_it() -> None:
    reported = _poll_reporting_progress(
        _running_entry("Loading checkpoint shards 1/4", progress=0.0, stage="queued"),
        _running_entry("Loading checkpoint shards 4/4", progress=0.0, stage="queued"),
        _running_entry("running", progress=0.01, stage="running"),
        _running_entry("Phase 1: Generating CoT metadata", progress=0.1, stage="LM"),
    )

    assert [p.phase for p in reported] == [
        AceStepPhase.LOADING_MODEL,
        AceStepPhase.LOADING_MODEL,
        AceStepPhase.WRITING,
        AceStepPhase.WRITING,
    ]


def test_poll_skips_an_entry_without_a_progress_value(caplog: pytest.LogCaptureFixture) -> None:
    reported = _poll_reporting_progress(_running_entry("8/50 [00:02<00:13]"))

    assert reported == []
    assert sum(record.levelname == "WARNING" for record in caplog.records) == 1


def test_poll_writes_no_log_record_per_progress_poll(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("DEBUG"):
        reported = _poll_reporting_progress(
            _running_entry("a", progress=0.1, stage="LM"),
            _running_entry("b", progress=0.5, stage="Generating music"),
            _running_entry("c", progress=0.75, stage="Generating music"),
        )

    assert len(reported) == 3
    assert [line["event"] for line in logged_events(caplog, "songmaker_acestep_engine.client")] == [
        "acestep_generation.completed"
    ]
