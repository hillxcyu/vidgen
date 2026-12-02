# Copyright 2026 Google LLC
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
"""Unit tests for filmmaking backend API endpoints and GCS Take Bin persistence."""

import json
import os
import time
import wave
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.state import EditDecisionItem, PipelineState, ReferenceAsset, ShotTake, StoryboardEntry, VideoShot
from app.tools.gcs_storage import get_saved_runs, save_run


def _make_dummy_mp4(path: str, seconds: float = 2.0, fps: int = 12, color=(40, 120, 220)) -> str:
    """Creates a small deterministic MP4 clip for API and stitcher tests."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(path, fourcc, fps, (160, 96))
    frame = np.full((96, 160, 3), color, dtype=np.uint8)
    for _ in range(int(seconds * fps)):
        writer.write(frame)
    writer.release()
    return path


def _make_dummy_wav(path: str, seconds: float = 1.5, rate: int = 24000, channels: int = 1) -> str:
    """Creates a small valid RIFF WAV file for audio mixer API tests."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    n_frames = int(seconds * rate)
    samples = np.zeros(n_frames * channels, dtype=np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return path


def _fake_png_bytes() -> bytes:
    """Returns minimal valid 1x1 PNG bytes."""
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?"
        b"\x00\x05\xfe\x02\xfe\xdc\xccY\xe7\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _poll_session_until_done(client: TestClient, session_id: str, timeout_sec: float = 5.0) -> Dict[str, Any]:
    """Polls /api/pipeline/session/{session_id} inside an active TestClient portal until no longer running."""
    deadline = time.monotonic() + timeout_sec
    last_data: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/api/pipeline/session/{session_id}")
        assert resp.status_code == 200, resp.text
        last_data = resp.json()
        if last_data.get("status") != "running":
            return last_data
        time.sleep(0.03)
    return last_data


def test_pause_after_preprod_gate_and_greenlight_endpoint(tmp_path):
    """pause_after_preprod=True pauses after pre-prod without rolling Omni; /api/pipeline/greenlight resumes."""
    from app.fast_api_app import app

    async def _fake_preprod(state: PipelineState, **kwargs: Any) -> PipelineState:
        state.style_bible = "35mm Kodak Vision3 anamorphic cinema"
        state.storyboard = [
            StoryboardEntry(
                scene_number=1,
                description="Hero enters rainy rooftop",
                camera_angle="wide",
                duration_sec=6,
                screen_direction="L->R",
                lighting_lens_note="35mm cool rain backlight",
                location_id="rainy_rooftop",
                asset_ids=["hero"],
            ),
            StoryboardEntry(
                scene_number=2,
                description="Hero holds glowing serum",
                camera_angle="close-up",
                duration_sec=8,
                screen_direction="L->R",
                lighting_lens_note="50mm warm rim light",
                location_id="rainy_rooftop",
                asset_ids=["hero"],
            ),
        ]
        state.asset_library = [
            ReferenceAsset(
                asset_id="hero",
                label="Hero",
                category="character",
                description="Detective in trenchcoat",
                preview_url="/output/anchor_hero.png",
            )
        ]
        # Intentionally leave state.shots empty to test fallback initialization from storyboard
        state.shots = []
        return state

    prod_mock = AsyncMock()

    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)), \
         patch("app.fast_api_app.get_genai_client", return_value=MagicMock()), \
         patch("app.fast_api_app.run_pre_production_async", side_effect=_fake_preprod), \
         patch("app.fast_api_app.run_pipeline_async", new=prod_mock), \
         patch("app.tools.gcs_storage.get_storage_client", return_value=None), \
         patch("app.fast_api_app.get_storage_client", return_value=None), \
         TestClient(app) as client:
        resp = client.post(
            "/api/pipeline/generate",
            json={
                "prompt": "Rainy rooftop noir commercial",
                "num_shots": 2,
                "pause_after_preprod": True,
                "enable_color_match": True,
                "film_grain": 2.5,
            },
        )
        assert resp.status_code == 200, resp.text
        sess_id = resp.json()["session_id"]

        sess_data = _poll_session_until_done(client, sess_id)

        assert prod_mock.await_count == 0
        assert sess_data["status"] == "awaiting_approval"
        actions = [ev.get("action") for ev in sess_data["trajectory_logs"]]
        assert "AWAITING_GREENLIGHT" in actions

        greenlight_ev = next(ev for ev in sess_data["trajectory_logs"] if ev.get("action") == "AWAITING_GREENLIGHT")
        assert greenlight_ev["step"] == 2
        assert greenlight_ev["agent"] == "DirectorAgent"
        assert greenlight_ev["details"]["style_bible"] == "35mm Kodak Vision3 anamorphic cinema"
        assert len(greenlight_ev["details"]["shots"]) == 2
        assert all(s["status"] == "awaiting_approval" for s in greenlight_ev["details"]["shots"])

        runs = get_saved_runs(str(tmp_path))
        assert len(runs) == 1
        assert runs[0]["status"] == "awaiting_approval"

        # Verify SSE stream emits AWAITING_GREENLIGHT and closes cleanly
        stream_resp = client.get(f"/api/pipeline/stream/{sess_id}")
        assert stream_resp.status_code == 200
        assert "AWAITING_GREENLIGHT" in stream_resp.text

        # Now approve via /api/pipeline/greenlight with user edits
        captured_states: List[PipelineState] = []
        c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=2.0)
        c2 = _make_dummy_mp4(str(tmp_path / "shot_2.mp4"), seconds=2.0)
        stitched = _make_dummy_mp4(str(tmp_path / "output_stitched_14s.mp4"), seconds=4.0)

        async def _fake_prod_loop(state: PipelineState, **kwargs: Any) -> PipelineState:
            captured_states.append(state)
            state.shots[0].video_path = c1
            state.shots[0].status = "completed"
            state.shots[1].video_path = c2
            state.shots[1].status = "completed"
            state.stitched_video_path = stitched
            state.edl = [
                EditDecisionItem(shot_index=1, order=1, trim_end_sec=6.0),
                EditDecisionItem(shot_index=2, order=2, trim_end_sec=8.0),
            ]
            return state

        with patch("app.agents.pipeline.run_production_loop_async", side_effect=_fake_prod_loop):
            gl_resp = client.post(
                "/api/pipeline/greenlight",
                json={
                    "run_id": sess_id,
                    "style_bible": "1980s cel sakuga anime, bold ink outlines",
                    "shots": [
                        {
                            "shot_index": 1,
                            "prompt": "Edited prompt shot 1",
                            "duration_sec": 7,
                            "screen_direction": "R->L",
                            "lighting_lens_note": "24mm neon magenta key",
                        },
                        {
                            "shot_index": 2,
                            "screenwriting": "Edited screenwriting shot 2",
                            "duration_sec": 9,
                        },
                    ],
                    "enable_color_match": False,
                    "film_grain": 4.0,
                    "draft_mode": True,
                    "resolution": "720p",
                    "aspect_ratio": "16:9",
                },
            )
            assert gl_resp.status_code == 200, gl_resp.text
            gl_data = gl_resp.json()
            assert gl_data["status"] == "running"
            gl_sess_id = gl_data["session_id"]

            gl_status = _poll_session_until_done(client, gl_sess_id)

        assert len(captured_states) == 1
        hydrated = captured_states[0]
        assert hydrated.style_bible == "1980s cel sakuga anime, bold ink outlines"
        assert hydrated.enable_color_match is False
        assert hydrated.film_grain == 4.0
        assert hydrated.draft_mode is True
        assert hydrated.shots[0].prompt == "Edited prompt shot 1"
        assert hydrated.shots[0].duration_sec == 7
        assert hydrated.shots[0].screen_direction == "R->L"
        assert hydrated.shots[0].lighting_lens_note == "24mm neon magenta key"
        assert hydrated.shots[0].location_id == "rainy_rooftop"
        assert hydrated.shots[1].prompt == "Edited screenwriting shot 2"
        assert hydrated.shots[1].duration_sec == 9

        assert gl_status["status"] == "completed"
        updated_runs = get_saved_runs(str(tmp_path))
        assert updated_runs[0]["status"] == "completed"


def test_regenerate_single_anchor_endpoint(tmp_path):
    """POST /api/assets/regenerate generates PNG, uploads to GCS, and updates saved run asset_library."""
    from app.fast_api_app import app

    with patch("app.tools.gcs_storage.get_storage_client", return_value=None):
        save_run(
            run_id="run_anchor_1",
            original_intent="Botanical serum ad",
            num_shots=2,
            mode="auto",
            output_dir=str(tmp_path),
            status="awaiting_approval",
            style_bible="Warm editorial 35mm film",
            asset_library=[
                {
                    "asset_id": "serum_bottle",
                    "label": "Serum Bottle",
                    "category": "product",
                    "description": "Old description",
                    "preview_url": "/output/anchor_serum_bottle.png",
                }
            ],
        )

    mock_blob = MagicMock()
    mock_bucket = MagicMock()
    mock_bucket.name = "test-bucket"
    mock_bucket.blob.return_value = mock_blob
    mock_sc = MagicMock()
    mock_sc.bucket.return_value = mock_bucket

    client = TestClient(app)
    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)), \
         patch("app.tools.reference_prep.generate_anchor_with_nanobanana", return_value=_fake_png_bytes()) as mock_nb, \
         patch("app.fast_api_app.get_storage_client", return_value=mock_sc), \
         patch("app.tools.gcs_storage.get_storage_client", return_value=mock_sc), \
         patch("app.tools.gcs_storage.ensure_gcs_bucket", return_value=mock_bucket):
        resp = client.post(
            "/api/assets/regenerate",
            json={
                "run_id": "run_anchor_1",
                "asset_id": "serum_bottle",
                "label": "Serum Bottle",
                "description": "Amber glass dropper bottle with gold cap",
                "category": "product",
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["asset"]["asset_id"] == "serum_bottle"
    assert body["asset"]["description"] == "Amber glass dropper bottle with gold cap"
    assert body["asset"]["preview_url"].startswith("/api/gcs/test-bucket/showcase/run_anchor_1/anchors/anchor_serum_bottle.png")
    assert (tmp_path / "anchor_serum_bottle.png").exists()
    mock_nb.assert_called_once()
    assert mock_nb.call_args.kwargs["style_bible"] == "Warm editorial 35mm film"

    with patch("app.tools.gcs_storage.get_storage_client", return_value=None):
        runs = get_saved_runs(str(tmp_path))
    assert runs[0]["asset_library"][0]["description"] == "Amber glass dropper bottle with gold cap"


def test_select_shot_take_endpoint_switches_take_and_restitches(tmp_path):
    """POST /api/pipeline/shot/select_take activates take_1, copies clip, and re-stitches with color match."""
    from app.fast_api_app import app

    t1 = _make_dummy_mp4(str(tmp_path / "shot_1_take_1.mp4"), seconds=2.0, color=(20, 40, 220))
    t2 = _make_dummy_mp4(str(tmp_path / "shot_1_take_2.mp4"), seconds=2.0, color=(220, 40, 20))
    s2 = _make_dummy_mp4(str(tmp_path / "shot_2.mp4"), seconds=2.0, color=(40, 220, 40))
    # Active shot_1 initially holds take_2 bytes
    with open(t2, "rb") as src, open(tmp_path / "shot_1.mp4", "wb") as dst:
        dst.write(src.read())

    with patch("app.tools.gcs_storage.get_storage_client", return_value=None):
        save_run(
            run_id="run_takes_1",
            original_intent="Take bin test",
            num_shots=2,
            mode="auto",
            output_dir=str(tmp_path),
            shots=[
                {
                    "shot_index": 1,
                    "prompt": "Shot 1",
                    "status": "completed",
                    "active_take_id": "take_2",
                    "takes": [
                        {
                            "take_id": "take_1",
                            "attempt": 1,
                            "video_path": t1,
                            "video_url": "/output/shot_1_take_1.mp4",
                            "quality_score": 0.78,
                            "prompt": "Take 1 prompt",
                        },
                        {
                            "take_id": "take_2",
                            "attempt": 2,
                            "video_path": t2,
                            "video_url": "/output/shot_1_take_2.mp4",
                            "quality_score": 0.89,
                            "prompt": "Take 2 prompt",
                        },
                    ],
                },
                {
                    "shot_index": 2,
                    "prompt": "Shot 2",
                    "status": "completed",
                    "video_url": "/output/shot_2.mp4",
                },
            ],
            edl=[
                {"shot_index": 1, "order": 1, "trim_start_sec": 0.0, "trim_end_sec": 1.5, "transition_out": "hard_cut"},
                {"shot_index": 2, "order": 2, "trim_start_sec": 0.0, "trim_end_sec": 1.5, "transition_out": "none"},
            ],
        )

    client = TestClient(app)
    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)), \
         patch("app.tools.gcs_storage.get_storage_client", return_value=None), \
         patch("app.fast_api_app.get_storage_client", return_value=None):
        resp = client.post(
            "/api/pipeline/shot/select_take",
            json={
                "run_id": "run_takes_1",
                "shot_index": 1,
                "take_id": "take_1",
                "enable_color_match": True,
                "film_grain": 2.0,
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["active_take_id"] == "take_1"
    assert body["stitched_video_url"].startswith("/output/output_stitched_edl_")
    assert body["shots"][0]["active_take_id"] == "take_1"
    assert body["shots"][0]["quality_score"] == 0.78
    assert (tmp_path / "shot_1.mp4").read_bytes() == (tmp_path / "shot_1_take_1.mp4").read_bytes()
    assert os.path.exists(s2)


def test_conform_endpoint_launches_background_hd_conform(tmp_path):
    """POST /api/pipeline/conform triggers conform_edl_shots_to_hd_async via SSE background worker."""
    from app.fast_api_app import app

    c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=2.0)
    hd_stitched = _make_dummy_mp4(str(tmp_path / "output_stitched_1080p.mp4"), seconds=2.0)

    with patch("app.tools.gcs_storage.get_storage_client", return_value=None):
        save_run(
            run_id="run_conform_1",
            original_intent="Draft to 1080p conform",
            num_shots=1,
            mode="auto",
            resolution="360p",
            output_dir=str(tmp_path),
            shots=[{"shot_index": 1, "prompt": "Shot 1", "status": "completed", "video_url": "/output/shot_1.mp4"}],
            edl=[{"shot_index": 1, "order": 1, "trim_start_sec": 0.0, "trim_end_sec": 2.0, "transition_out": "none"}],
        )

    conform_calls: List[Dict[str, Any]] = []

    async def _fake_conform(
        state: PipelineState,
        output_dir: str,
        target_resolution: str = "1080p",
        **kwargs: Any,
    ) -> PipelineState:
        conform_calls.append({
            "target_resolution": target_resolution,
            "enable_color_match": state.enable_color_match,
            "film_grain": state.film_grain,
        })
        state.shots[0].video_path = c1
        state.shots[0].takes.append(
            ShotTake(take_id="take_2", attempt=1, video_path=c1, video_url="/output/shot_1.mp4", resolution=target_resolution, source="conform")
        )
        state.shots[0].active_take_id = "take_2"
        state.stitched_video_path = hd_stitched
        return state

    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)), \
         patch("app.fast_api_app.get_genai_client", return_value=MagicMock()), \
         patch("app.agents.pipeline.conform_edl_shots_to_hd_async", side_effect=_fake_conform, create=True), \
         patch("app.tools.gcs_storage.get_storage_client", return_value=None), \
         patch("app.fast_api_app.get_storage_client", return_value=None), \
         TestClient(app) as client:
        resp = client.post(
            "/api/pipeline/conform",
            json={
                "run_id": "run_conform_1",
                "target_resolution": "1080p",
                "enable_color_match": True,
                "film_grain": 1.5,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "running"
        sess_id = data["session_id"]

        sess_status = _poll_session_until_done(client, sess_id)

    assert len(conform_calls) == 1
    assert conform_calls[0]["target_resolution"] == "1080p"
    assert conform_calls[0]["enable_color_match"] is True
    assert conform_calls[0]["film_grain"] == 1.5
    assert sess_status["status"] == "completed"
    assert sess_status["result"]["resolution"] == "1080p"


def test_audio_mix_three_stem_and_edl_apply_color_match(tmp_path):
    """POST /api/audio/mix forwards 3-stem gains + normalize_lufs; POST /api/pipeline/edl/apply forwards color_match + grain."""
    from app.fast_api_app import app

    vid = _make_dummy_mp4(str(tmp_path / "output_stitched_20s.mp4"), seconds=2.0)
    c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=2.0)
    vo = _make_dummy_wav(str(tmp_path / "vo.wav"), seconds=1.5)
    bgm = _make_dummy_wav(str(tmp_path / "bgm.wav"), seconds=1.5, rate=48000, channels=2)

    client = TestClient(app)

    # 1. Verify /api/audio/mix passes 3-stem gains + normalize_lufs when supported by mix_soundtrack_into_video
    def _fake_mix(
        video_path: str,
        output_path: str,
        voiceover_wav_path=None,
        music_wav_path=None,
        video_audio_volume=0.35,
        voiceover_volume=1.0,
        music_volume=0.28,
        duck_music_under_vo=True,
        dialogue_gain=1.0,
        ambience_gain=0.85,
        music_gain=0.35,
        normalize_lufs=True,
    ) -> str:
        _make_dummy_mp4(output_path, seconds=2.0)
        return output_path

    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)), \
         patch("app.tools.audio_studio.mix_soundtrack_into_video", side_effect=_fake_mix) as mock_mix:
        mix_resp = client.post(
            "/api/audio/mix",
            json={
                "stitched_video": vid,
                "voiceover_audio_url": vo,
                "music_audio_url": bgm,
                "dialogue_gain": 1.25,
                "ambience_gain": 0.65,
                "music_gain": 0.4,
                "normalize_lufs": False,
            },
        )
    assert mix_resp.status_code == 200, mix_resp.text
    mix_body = mix_resp.json()
    assert mix_body["status"] == "ok"
    assert mix_body["dialogue_gain"] == 1.25
    assert mix_body["ambience_gain"] == 0.65
    assert mix_body["music_gain"] == 0.4
    assert mix_body["normalize_lufs"] is False
    assert mock_mix.call_args.kwargs["dialogue_gain"] == 1.25
    assert mock_mix.call_args.kwargs["ambience_gain"] == 0.65
    assert mock_mix.call_args.kwargs["music_gain"] == 0.4
    assert mock_mix.call_args.kwargs["normalize_lufs"] is False

    # 2. Verify /api/pipeline/edl/apply forwards enable_color_match and film_grain when supported
    def _fake_edl_stitch(clip_map, edl_items, output_path, enable_color_match=True, film_grain=0.0):
        _make_dummy_mp4(output_path, seconds=1.5)
        return output_path

    with patch("app.fast_api_app.OUTPUT_DIR", str(tmp_path)), \
         patch("app.fast_api_app.stitch_videos_with_edl", side_effect=_fake_edl_stitch) as mock_stitch:
        edl_resp = client.post(
            "/api/pipeline/edl/apply",
            json={
                "edl": [{"shot_index": 1, "order": 1, "trim_start_sec": 0.0, "trim_end_sec": 1.5, "audio_offset_sec": -0.4, "transition_out": "none"}],
                "shots": [{"shot_index": 1, "video_path": c1}],
                "enable_color_match": True,
                "film_grain": 5.0,
            },
        )
    assert edl_resp.status_code == 200, edl_resp.text
    edl_body = edl_resp.json()
    assert edl_body["enable_color_match"] is True
    assert edl_body["film_grain"] == 5.0
    assert mock_stitch.call_args.kwargs["enable_color_match"] is True
    assert mock_stitch.call_args.kwargs["film_grain"] == 5.0


def test_gcs_save_run_persists_takes_and_blocking_metadata(tmp_path):
    """save_run uploads shot takes to showcase/{run_id}/ and preserves blocking/lighting/location metadata."""
    _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=2.0)
    _make_dummy_mp4(str(tmp_path / "shot_1_take_1.mp4"), seconds=2.0)
    _make_dummy_mp4(str(tmp_path / "shot_1_take_2.mp4"), seconds=2.0)

    uploaded_blobs: List[str] = []
    mock_blob = MagicMock()
    mock_bucket = MagicMock()
    mock_bucket.name = "showcase-bucket"

    def _blob_factory(name: str) -> MagicMock:
        uploaded_blobs.append(name)
        return mock_blob

    mock_bucket.blob.side_effect = _blob_factory
    mock_sc = MagicMock()
    mock_sc.bucket.return_value = mock_bucket

    with patch("app.tools.gcs_storage.get_storage_client", return_value=mock_sc), \
         patch("app.tools.gcs_storage.ensure_gcs_bucket", return_value=mock_bucket):
        entry = save_run(
            run_id="run_gcs_takes",
            original_intent="Persist takes test",
            num_shots=1,
            mode="auto",
            output_dir=str(tmp_path),
            shots=[
                {
                    "shot_index": 1,
                    "prompt": "Shot 1",
                    "status": "completed",
                    "screen_direction": "moving L->R",
                    "lighting_lens_note": "35mm warm backlight",
                    "location_id": "sunlit_cafe",
                    "active_take_id": "take_2",
                    "takes": [
                        {
                            "take_id": "take_1",
                            "attempt": 1,
                            "video_url": "/output/shot_1_take_1.mp4",
                            "quality_score": 0.72,
                        },
                        {
                            "take_id": "take_2",
                            "attempt": 2,
                            "video_url": "/output/shot_1_take_2.mp4",
                            "quality_score": 0.91,
                        },
                    ],
                }
            ],
        )

    assert "showcase/run_gcs_takes/shot_1_take_1.mp4" in uploaded_blobs
    assert "showcase/run_gcs_takes/shot_1_take_2.mp4" in uploaded_blobs
    saved_shot = entry["shots"][0]
    assert saved_shot["active_take_id"] == "take_2"
    assert saved_shot["screen_direction"] == "moving L->R"
    assert saved_shot["lighting_lens_note"] == "35mm warm backlight"
    assert saved_shot["location_id"] == "sunlit_cafe"
    assert saved_shot["takes"][0]["video_url"] == "/api/gcs/showcase-bucket/showcase/run_gcs_takes/shot_1_take_1.mp4"
    assert saved_shot["takes"][1]["video_url"] == "/api/gcs/showcase-bucket/showcase/run_gcs_takes/shot_1_take_2.mp4"
