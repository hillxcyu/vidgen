# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for the 4 GA Agentic Video Processing (AVU) upgrades."""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.tools.avu_session import chat_about_video_stateful, extract_style_from_reference_video
from app.tools.video_parser import create_agentic_video_part, resolve_avu_video_source


def test_resolve_avu_video_source_prefers_gcs_and_youtube_uris():
    """Upgrade #1: /api/gcs/, https://storage.googleapis.com/, gs://, and YouTube resolve without inline bytes."""
    uri1, b1 = resolve_avu_video_source("/api/gcs/my-bucket/showcase/run1/master.mp4?v=123")
    assert uri1 == "gs://my-bucket/showcase/run1/master.mp4"
    assert b1 is None

    uri2, b2 = resolve_avu_video_source("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert uri2 == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert b2 is None

    part_gcs = create_agentic_video_part("/api/gcs/my-bucket/showcase/run1/shot_1.mp4")
    assert part_gcs.file_data.file_uri == "gs://my-bucket/showcase/run1/shot_1.mp4"

    part_yt = create_agentic_video_part("https://youtu.be/abc123")
    assert part_yt.file_data.file_uri == "https://youtu.be/abc123"


def test_stateful_video_chat_uses_previous_interaction_id_without_reprocessing():
    """Upgrade #2: Turn 1 attaches video with processing='agentic'; Turn 2 uses previous_interaction_id only."""
    mock_client = MagicMock()
    turn1_resp = MagicMock(id="int_avu_001", output_text="At 0:04 the jacket color shifts slightly.")
    turn2_resp = MagicMock(id="int_avu_002", output_text="Trimming 0:04-0:05 via EDL fixes it cleanly.")
    mock_client.interactions.create.side_effect = [turn1_resp, turn2_resp]

    r1 = chat_about_video_stateful(
        message="Check shot 2 continuity",
        video_uri_or_path="/api/gcs/my-bucket/showcase/run1/master.mp4",
        client=mock_client,
    )
    assert r1["interaction_id"] == "int_avu_001"
    assert r1["reprocessed_video"] is True
    t1_input = mock_client.interactions.create.call_args_list[0].kwargs["input"]
    assert t1_input[0]["type"] == "video"
    assert t1_input[0]["uri"] == "gs://my-bucket/showcase/run1/master.mp4"
    assert t1_input[0]["processing"] == "agentic"

    r2 = chat_about_video_stateful(
        message="Can we fix it with an EDL trim?",
        video_uri_or_path="/api/gcs/my-bucket/showcase/run1/master.mp4",
        previous_interaction_id="int_avu_001",
        client=mock_client,
    )
    assert r2["interaction_id"] == "int_avu_002"
    assert r2["reprocessed_video"] is False
    t2_kwargs = mock_client.interactions.create.call_args_list[1].kwargs
    assert t2_kwargs["previous_interaction_id"] == "int_avu_001"
    assert isinstance(t2_kwargs["input"], str)


@pytest.mark.asyncio
async def test_quality_rater_skips_redundant_static_keyframes_in_ga_avu_mode(tmp_path):
    """Upgrade #3: Default GA AVU mode skips redundant KEY FRAME A/M/B JPEGs while keeping anchors."""
    from app.agents.pipeline import evaluate_clip_quality

    clip = tmp_path / "shot_1.mp4"
    clip.write_bytes(b"fake_mp4_bytes" * 20)

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(
        text=json.dumps({
            "opening_environment_observed": "Sunlit loft",
            "heard_transcript": "",
            "speech_end_sec": None,
            "detected_internal_cuts": 0,
            "detected_genmedia_issues": [],
            "reason": [{"criterion_name": "Style Lock", "score": 0.92, "comments": "Solid"}],
            "score": 0.92,
            "verdict": "PASSED",
            "feedback": "Looks great.",
        })
    )

    with patch("app.agents.pipeline.analyze_clip_audio_tail", return_value={"audio_present": False}):
        res = await evaluate_clip_quality(
            shot_index=1,
            prompt="Hero walks in sunlit loft",
            video_path=str(clip),
            client=mock_client,
        )
    assert res["score"] == 0.92
    contents = mock_client.models.generate_content.call_args.kwargs["contents"]
    # Only [eval_instructions, video_part] — zero redundant static keyframe PNGs attached
    assert len(contents) == 2
    assert not any(isinstance(c, str) and c.startswith("KEY FRAME") for c in contents[1:])


def test_reference_video_style_extractor_and_endpoints():
    """Upgrade #4: Reference Video -> Style Bible extractor + /api/video/analyze-reference + /api/agent/chat."""
    from app.fast_api_app import app

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(
        text=json.dumps({
            "style_bible": "1980s Japanese cel sakuga 2D anime with bold ink outlines and 35mm cel grain.",
            "lighting_lens_note": "High-contrast neon rim lighting, 35mm dynamic pan",
            "pacing_notes": "Punchy 4-6s cuts building to a 10s climax",
            "suggested_duration_sec": 30,
            "suggested_brief_addendum": "1980s cel sakuga anime action reel with neon rain",
            "shot_rhythm": ["0-4s: Wide rooftop establish", "4-10s: Low-angle sprint"],
        })
    )
    out = extract_style_from_reference_video(
        "https://www.youtube.com/watch?v=test123",
        client=mock_client,
    )
    assert "1980s Japanese cel sakuga" in out["style_bible"]
    assert out["suggested_duration_sec"] == 30

    tc = TestClient(app)
    with patch("app.tools.avu_session.extract_style_from_reference_video", return_value=out):
        resp = tc.post("/api/video/analyze-reference", json={"video_url": "https://youtu.be/test123"})
    assert resp.status_code == 200
    assert resp.json()["style_bible"] == out["style_bible"]

    with patch(
        "app.tools.avu_session.chat_about_video_stateful",
        return_value={"reply": "Shot 2 looks sharp.", "interaction_id": "int_99", "reprocessed_video": False},
    ):
        chat_resp = tc.post(
            "/api/agent/chat",
            json={"message": "How is shot 2?", "video_url": "/api/gcs/b/showcase/r1/m.mp4", "previous_interaction_id": "int_98"},
        )
    assert chat_resp.status_code == 200
    body = chat_resp.json()
    assert body["interaction_id"] == "int_99"
    assert body["reprocessed_video"] is False

    html = tc.get("/").text
    assert "refVideoUrlInput" in html
    assert "btnExtractRefVideoStyle" in html
