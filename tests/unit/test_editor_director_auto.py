# Copyright 2026 Google LLC. Author:Hill YU(xcyu@)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for Auto-Director, EditorAgent EDL, Director Final Review, and NLE UI."""

import json
import os
from unittest.mock import MagicMock, patch

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.agents.editor import (
    _clamp_edl_item,
    build_default_edl,
    run_director_final_review_async,
    run_editor_agent_async,
)
from app.agents.pipeline import _resolve_effective_shot_mode
from app.state import EditDecisionItem, PipelineState, VideoShot
from app.tools.stitcher import _video_stream_duration, stitch_videos_with_edl


def _make_dummy_mp4(path: str, seconds: float = 3.0, fps: int = 12, color=(40, 120, 220)) -> str:
    """Creates a small valid MP4 clip for deterministic FFMPEG EDL tests."""
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(path, fourcc, fps, (160, 96))
    frame = np.full((96, 160, 3), color, dtype=np.uint8)
    for _ in range(int(seconds * fps)):
        writer.write(frame)
    writer.release()
    return path


def test_auto_director_mode_default_and_per_shot_switching():
    """PipelineState defaults to 'auto' and resolves per-shot mode overrides freely."""
    state = PipelineState(
        original_intent="Luxury serum commercial",
        reference_assets_b64=["data:image/png;base64,AAAA"],
        shots=[
            VideoShot(shot_index=1, prompt="Hook", mode_override="tpvg_tts"),
            VideoShot(shot_index=2, prompt="Macro", mode_override="reference"),
            VideoShot(shot_index=3, prompt="Close", mode_override="video_extend"),
            VideoShot(shot_index=4, prompt="Pose", mode_override="i2v_chaining"),
        ],
    )
    assert state.mode == "auto"
    assert _resolve_effective_shot_mode(state, state.shots[0], 0) == "reference"
    assert _resolve_effective_shot_mode(state, state.shots[1], 1) == "reference"
    assert _resolve_effective_shot_mode(state, state.shots[2], 2) == "video_extend"
    assert _resolve_effective_shot_mode(state, state.shots[3], 3) == "i2v_chaining"


def test_clamp_edl_item_bounds():
    """EDL clamping prevents invalid trim ranges or negative durations."""
    item = EditDecisionItem(shot_index=1, order=1, trim_start_sec=-2.0, trim_end_sec=99.0, raw_duration_sec=10.0)
    clamped = _clamp_edl_item(item, raw_dur=10.0)
    assert clamped.trim_start_sec == 0.0
    assert clamped.trim_end_sec == 10.0


def test_stitch_videos_with_edl_trims_and_swaps(tmp_path):
    """stitch_videos_with_edl trims In/Out and reorders clips via pure FFMPEG."""
    c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=4.0, color=(20, 40, 200))
    c2 = _make_dummy_mp4(str(tmp_path / "shot_2.mp4"), seconds=4.0, color=(20, 200, 40))
    out = str(tmp_path / "master_edl.mp4")

    edl = [
        {"shot_index": 2, "order": 1, "trim_start_sec": 0.5, "trim_end_sec": 2.5, "transition_out": "hard_cut"},
        {"shot_index": 1, "order": 2, "trim_start_sec": 1.0, "trim_end_sec": 3.0, "transition_out": "none"},
    ]
    res_path = stitch_videos_with_edl({1: c1, 2: c2}, edl, out)
    assert os.path.exists(res_path)
    dur = _video_stream_duration(res_path)
    # 2.0s + 2.0s = ~4.0s (down from 8.0s raw)
    assert 3.4 <= dur <= 4.6


@pytest.mark.asyncio
async def test_editor_agent_parses_edl_trims_and_swaps(tmp_path):
    """EditorAgent returns structured trimmed EDL from mocked Gemini 3.8 AVU response."""
    c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=10.0)
    c2 = _make_dummy_mp4(str(tmp_path / "shot_2.mp4"), seconds=10.0)
    state = PipelineState(
        original_intent="Botanical serum ad",
        shots=[
            VideoShot(shot_index=1, prompt="Shot 1", video_path=c1, status="completed"),
            VideoShot(shot_index=2, prompt="Shot 2", video_path=c2, status="completed"),
        ],
    )
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps({
        "summary": "Trimmed tail artifact on Shot 2",
        "edl": [
            {
                "shot_index": 1,
                "order": 1,
                "trim_start_sec": 0.6,
                "trim_end_sec": 9.5,
                "transition_out": "hard_cut",
                "action": "TRIM_IN",
                "editor_note": "Tightened intro pause.",
            },
            {
                "shot_index": 2,
                "order": 2,
                "trim_start_sec": 0.0,
                "trim_end_sec": 8.4,
                "transition_out": "none",
                "action": "TRIM_OUT",
                "editor_note": "Removed 1.6s tail shimmer without remake.",
            },
        ],
    })
    mock_client.models.generate_content.return_value = mock_resp

    edl, summary = await run_editor_agent_async(state=state, client=mock_client)
    assert "Trimmed tail artifact" in summary
    assert len(edl) == 2
    assert edl[0].trim_start_sec == 0.6
    assert edl[1].trim_end_sec == 8.4
    assert edl[1].action == "TRIM_OUT"


@pytest.mark.asyncio
async def test_director_final_review_returns_three_action_types(tmp_path):
    """DirectorFinalReviewer parses editor_cut, remake_segment, and extend_shot suggestions."""
    master = _make_dummy_mp4(str(tmp_path / "master.mp4"), seconds=4.0)
    state = PipelineState(
        original_intent="Botanical serum ad",
        stitched_video_path=master,
        shots=[
            VideoShot(shot_index=1, prompt="Shot 1", video_path=master, status="completed"),
            VideoShot(shot_index=2, prompt="Shot 2", video_path=master, status="completed"),
        ],
    )
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps({
        "verdict": "NEEDS_POLISH",
        "overall_score": 0.84,
        "summary": "Strong visuals; trim Shot 1 intro and extend Shot 2 ending.",
        "suggestions": [
            {
                "suggestion_id": "rev-1",
                "action_type": "editor_cut",
                "shot_index": 1,
                "timecode": "00:00.0 - 00:00.8",
                "title": "Tighten intro",
                "reason": "Ask editor to trim 0.8s pause.",
                "trim_start_sec": 0.8,
            },
            {
                "suggestion_id": "rev-2",
                "action_type": "remake_segment",
                "shot_index": 2,
                "timecode": "00:02.0 - 00:03.0",
                "title": "Fix label shimmer",
                "reason": "Cut & remake Shot 2.",
                "suggested_goal": "Keep crisp bottle typography.",
            },
            {
                "suggestion_id": "rev-3",
                "action_type": "extend_shot",
                "shot_index": 2,
                "timecode": "00:03.5 - 00:04.0",
                "title": "Extend closing beat",
                "reason": "Ends too abruptly.",
                "extend_seconds": 4.0,
            },
        ],
    })
    mock_client.models.generate_content.return_value = mock_resp

    report = await run_director_final_review_async(state=state, stitched_video_path=master, client=mock_client)
    assert report.verdict == "NEEDS_POLISH"
    assert len(report.suggestions) == 3
    assert [s.action_type for s in report.suggestions] == ["editor_cut", "remake_segment", "extend_shot"]


def test_nle_ui_and_edl_endpoints(tmp_path):
    """FastAPI serves Creative Brief landing + Exclusive Left Chat + Right Assets tab and EDL endpoints."""
    from app.fast_api_app import app

    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert 'id="landingView"' in html
    assert 'id="studioView"' in html
    assert 'id="agentChatFeed"' in html
    assert 'id="rpanel-assets"' in html
    assert 'id="directorReviewFeed"' in html
    assert 'id="timelineTrack"' in html

    c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=3.0)
    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)):
        edl_resp = client.post(
            "/api/pipeline/edl/apply",
            json={
                "edl": [{"shot_index": 1, "order": 1, "trim_start_sec": 0.5, "trim_end_sec": 2.5, "transition_out": "none"}],
                "shots": [{"shot_index": 1, "video_path": c1}],
            },
        )
        assert edl_resp.status_code == 200
        body = edl_resp.json()
        assert body["status"] == "ok"
        assert body["stitched_video"].startswith("/output/output_stitched_edl_")
