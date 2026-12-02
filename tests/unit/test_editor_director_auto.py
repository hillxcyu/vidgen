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
from app.agents.pipeline import _resolve_effective_shot_mode, _resolve_shot_reference_images
from app.state import EditDecisionItem, PipelineState, ReferenceAsset, StoryboardEntry, VideoShot
from app.tools.reference_prep import plan_and_generate_shot_assets_async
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
    assert 'id="assetsFilterBar"' in html
    assert "aspect-video" in html
    assert "h-36 rounded-lg bg-black border border-[var(--card-border)] object-cover" not in html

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


@pytest.mark.asyncio
async def test_asset_planner_reuses_and_generates_identity_locked_anchors(tmp_path):
    """Asset planner generates canonical anchors, derives variants from base anchor, and filters per-shot refs."""
    state = PipelineState(
        original_intent="Barnaby terrier and Mia girl cottage story",
        mode="auto",
        storyboard=[
            StoryboardEntry(scene_number=1, description="Barnaby trots down dirt road", mode_override="reference"),
            StoryboardEntry(scene_number=2, description="Barnaby soaked in rain meets Mia at porch", mode_override="reference"),
        ],
    )
    mock_client = MagicMock()
    plan_resp = MagicMock()
    plan_resp.text = json.dumps({
        "assets": [
            {"asset_id": "barnaby", "label": "Barnaby", "category": "animal", "description": "Scruffy golden terrier with red bandana"},
            {"asset_id": "mia", "label": "Mia", "category": "character", "description": "Six-year-old girl in mustard knit cardigan"},
            {
                "asset_id": "barnaby_wet",
                "label": "Barnaby (Wet)",
                "category": "animal",
                "description": "Same scruffy golden terrier wet from rain",
                "derived_from_asset_id": "barnaby",
            },
        ],
        "shot_assignments": [
            {"scene_number": 1, "asset_ids": ["barnaby"]},
            {"scene_number": 2, "asset_ids": ["barnaby_wet", "mia"]},
        ],
    })
    mock_client.models.generate_content.return_value = plan_resp

    # Fake 1x1 PNG bytes returned by Nano Banana
    fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xdc\xccY\xe7\x00\x00\x00\x00IEND\xaeB`\x82"
    base_calls = []

    def _fake_nb(label, desc, category="character", base_anchor_b64=None, aspect_ratio="1:1", client=None, style_bible=None):
        base_calls.append((label, base_anchor_b64 is not None))
        return fake_png

    with patch("app.tools.reference_prep.generate_anchor_with_nanobanana", side_effect=_fake_nb):
        lib = await plan_and_generate_shot_assets_async(state=state, output_dir=str(tmp_path), client=mock_client)

    ids = {a.asset_id for a in lib}
    assert ids == {"barnaby", "mia", "barnaby_wet"}
    # Variant 'Barnaby (Wet)' MUST have received Barnaby's base anchor for identity lock
    assert ("Barnaby (Wet)", True) in base_calls
    assert state.storyboard[0].asset_ids == ["barnaby"]
    assert state.storyboard[1].asset_ids == ["barnaby_wet", "mia"]

    # Verify per-shot reference filtering returns ONLY that shot's assigned anchors
    shot1 = VideoShot(shot_index=1, prompt="s1", asset_ids=["barnaby"])
    shot2 = VideoShot(shot_index=2, prompt="s2", asset_ids=["barnaby_wet", "mia"])
    assert len(_resolve_shot_reference_images(state, shot1)) == 1
    assert len(_resolve_shot_reference_images(state, shot2)) == 2
    assert _resolve_effective_shot_mode(state, shot1, 0) == "reference"
    assert _resolve_effective_shot_mode(state, shot2, 1) == "reference"


def test_autosave_checkpoint_and_resume_ui_and_benchmark_parser(tmp_path):
    """Verifies GCS autosave checkpoint metadata, Resume button in UI, and benchmark case normalization."""
    from app.fast_api_app import app
    from app.tools.gcs_storage import save_run, gcs_proxy_url
    from scripts.run_benchmark import normalize_benchmark_case

    assert gcs_proxy_url("my-bucket", "showcase/r1/shot_1.mp4") == "/api/gcs/my-bucket/showcase/r1/shot_1.mp4"

    c1 = _make_dummy_mp4(str(tmp_path / "shot_1.mp4"), seconds=2.0)
    with patch("app.tools.gcs_storage.get_storage_client", return_value=None):
        entry = save_run(
            run_id="run_autosave_1",
            original_intent="Long 4-shot commercial",
            num_shots=4,
            mode="auto",
            shots=[
                {"shot_index": 1, "prompt": "Shot 1", "status": "completed", "video_url": "/output/shot_1.mp4"},
                {"shot_index": 2, "prompt": "Shot 2", "status": "pending"},
            ],
            output_dir=str(tmp_path),
            status="in_progress",
            asset_library=[{"asset_id": "hero", "label": "Hero", "preview_url": "/output/anchor_hero.png"}],
        )
    assert entry["status"] == "in_progress"
    assert entry["completed_shots"] == 1
    assert len(entry["asset_library"]) == 1

    client = TestClient(app)
    html = client.get("/").text
    assert 'id="btnResumeRun"' in html
    assert "resumeAutosavedRun" in html
    assert 'id="benchmarkLoadoutSection"' in html
    assert 'id="benchmarkLoadoutGrid"' in html

    b_resp = client.get("/api/benchmarks")
    assert b_resp.status_code == 200
    assert "cases" in b_resp.json()

    case = normalize_benchmark_case({
        "编号": "S002",
        "场景类别": "短剧",
        "prompt": "30s Parisian night scene",
        "素材文件": "ref_1.jpg; ref_2.jpg",
        "要求时长（秒）": "30",
        "要求画幅": "16:9",
        "分辨率": "720p",
    })
    assert case["case_id"] == "S002"
    assert case["num_shots"] == 3
    assert case["asset_files"] == ["ref_1.jpg", "ref_2.jpg"]


def test_edl_apply_recovers_missing_local_shot_from_gcs_by_run_id(tmp_path):
    """When Cloud Run recycles ephemeral disk, /api/pipeline/edl/apply downloads showcase/{run_id}/shot_1.mp4 from GCS."""
    from app.fast_api_app import app

    gcs_src = _make_dummy_mp4(str(tmp_path / "gcs_blob_shot_1.mp4"), seconds=3.0)
    with open(gcs_src, "rb") as fp:
        blob_bytes = fp.read()

    empty_output_dir = tmp_path / "empty_output"
    empty_output_dir.mkdir()

    mock_blob = MagicMock()
    mock_blob.exists.return_value = True
    mock_blob.download_as_bytes.return_value = blob_bytes
    mock_bucket = MagicMock()
    mock_bucket.blob.return_value = mock_blob
    mock_sc = MagicMock()
    mock_sc.bucket.return_value = mock_bucket

    client = TestClient(app)
    with patch("app.fast_api_app.OUTPUT_DIR", str(empty_output_dir)), \
         patch("app.fast_api_app.get_storage_client", return_value=mock_sc):
        resp = client.post(
            "/api/pipeline/edl/apply",
            json={
                "run_id": "recycled_run_123",
                "edl": [{"shot_index": 1, "order": 1, "trim_start_sec": 0.2, "trim_end_sec": 2.2, "transition_out": "none"}],
                "shots": [{"shot_index": 1, "video_url": "/output/shot_1.mp4?v=old"}],
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok"
    assert (empty_output_dir / "shot_1.mp4").exists()


@pytest.mark.asyncio
async def test_director_decides_shot_count_and_per_shot_durations(tmp_path):
    """When target_total_duration is provided, Director decides shot count and variable per-shot durations."""
    from app.agents.pipeline import run_pre_production_async
    from app.fast_api_app import app

    html = TestClient(app).get("/").text
    assert 'id="targetDurationSelect"' in html
    assert 'id="numShotsSelect"' not in html

    state = PipelineState(
        original_intent="30s luxury serum commercial",
        target_total_duration=30,
        mode="auto",
    )
    sb_json = json.dumps([
        {"scene_number": 1, "duration_sec": 6, "description": "Hook", "camera_angle": "wide", "mode_override": "reference"},
        {"scene_number": 2, "duration_sec": 8, "description": "Macro drop", "camera_angle": "macro", "mode_override": "reference"},
        {"scene_number": 3, "duration_sec": 10, "description": "Spokesperson beat", "camera_angle": "medium", "mode_override": "reference"},
        {"scene_number": 4, "duration_sec": 6, "description": "Hero close", "camera_angle": "close-up", "mode_override": "reference"},
    ])

    async def _fake_adk(agent, prompt, **kwargs):
        if "StoryboarderAgent" in prompt:
            return f"Here is your structured storyboard:\n```json\n{sb_json}\n```\nReady for production!"
        return "Screenplay draft"

    with patch("app.agents.pipeline.run_adk_agent", side_effect=_fake_adk), \
         patch("app.agents.pipeline.plan_and_generate_shot_assets_async", return_value=[]):
        out = await run_pre_production_async(state=state, output_dir=str(tmp_path), client=MagicMock())

    assert out.num_shots == 4
    assert [s.duration_sec for s in out.shots] == [6, 8, 10, 6]
    assert sum(s.duration_sec for s in out.shots) == 30
    assert out.shots[0].screenwriting == "wide shot: Hook"
    assert out.shots[1].screenwriting == "macro shot: Macro drop"
    assert out.shots[0].screenwriting != out.shots[1].screenwriting


def _make_dummy_wav(path: str, seconds: float = 2.0, rate: int = 24000, channels: int = 1) -> str:
    """Creates a small valid RIFF WAV file for FFMPEG mixing tests."""
    import wave

    n_frames = int(seconds * rate)
    samples = np.zeros(n_frames * channels, dtype=np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return path


def test_tts_lyria_audio_studio_and_ffmpeg_mix(tmp_path):
    """Tests Lyria client, FFMPEG voiceover+music sidechain mix, Audio endpoints, and UI controls."""
    import base64
    from app.fast_api_app import app
    from app.tools.audio_studio import detect_language_code, generate_lyria_music_wav, mix_soundtrack_into_video
    from app.tools.stitcher import _has_audio_stream

    assert detect_language_code("Hello world") == "en-US"
    assert detect_language_code("你好世界") == "cmn-CN"

    vid = _make_dummy_mp4(str(tmp_path / "base.mp4"), seconds=3.0)
    vo = _make_dummy_wav(str(tmp_path / "vo.wav"), seconds=2.0, rate=24000, channels=1)
    bgm = _make_dummy_wav(str(tmp_path / "bgm.wav"), seconds=2.5, rate=48000, channels=2)
    out_mp4 = str(tmp_path / "mastered.mp4")

    res_p = mix_soundtrack_into_video(vid, out_mp4, voiceover_wav_path=vo, music_wav_path=bgm, duck_music_under_vo=True)
    assert os.path.exists(res_p)
    assert _has_audio_stream(res_p)

    with open(bgm, "rb") as fp:
        bgm_bytes = fp.read()

    mock_creds = MagicMock()
    mock_creds.token = "fake-token"
    mock_http_resp = MagicMock()
    mock_http_resp.read.return_value = json.dumps({
        "predictions": [{"bytesBase64Encoded": base64.b64encode(bgm_bytes).decode("ascii")}]
    }).encode("utf-8")
    mock_http_resp.__enter__.return_value = mock_http_resp

    with patch("app.tools.audio_studio.google.auth.default", return_value=(mock_creds, "proj")), \
         patch("app.tools.audio_studio.urllib.request.urlopen", return_value=mock_http_resp):
        wav_out, meta = generate_lyria_music_wav("warm cinematic piano", project_id="proj")
    assert wav_out.startswith(b"RIFF")
    assert meta["model"] == "lyria-002"

    html = TestClient(app).get("/").text
    for elem in ("enableTtsSoundtrackCheckbox", "enableLyriaMusicCheckbox", "btnGenTts", "btnGenLyria", "btnMixSoundtrack"):
        assert elem in html


@pytest.mark.asyncio
async def test_project_style_bible_propagates_across_all_shots_and_anchors():
    """Verifies style_bible is extracted once and enforced across every shot prompt and Nano Banana anchor."""
    from unittest.mock import AsyncMock
    from app.agents.pipeline import _ensure_style_bible_in_prompt, optimize_prompt, run_pre_production_async
    from app.tools.reference_prep import generate_anchor_with_nanobanana

    style_bible = "1980s Japanese cel sakuga hand-drawn 2D anime with bold ink outlines, painted gouache backgrounds, and 35mm cel grain"

    # 1. Deterministic guarantee prepends style when omitted on Shot 2, avoids duplicate when already present
    shot2_raw = "Medium tracking shot of the hero sprinting across neon rooftops in heavy rain."
    guaranteed = _ensure_style_bible_in_prompt(shot2_raw, style_bible)
    assert "1980s Japanese cel sakuga" in guaranteed
    assert shot2_raw in guaranteed
    assert _ensure_style_bible_in_prompt(guaranteed, style_bible) == guaranteed

    # 2. Storyboarder dict output populates state.style_bible
    sb_payload = json.dumps({
        "style_bible": style_bible,
        "scenes": [
            {"scene_number": 1, "duration_sec": 6, "description": "Hero stands on rooftop", "camera_angle": "wide", "mode_override": "reference"},
            {"scene_number": 2, "duration_sec": 8, "description": "Hero leaps across alley", "camera_angle": "tracking", "mode_override": "reference"},
        ],
    })
    state = PipelineState(original_intent="1980s cel sakuga anime rooftop chase", mode="reference", num_shots=2)
    with patch("app.agents.pipeline.run_adk_agent", new=AsyncMock(side_effect=["Screenplay draft", sb_payload])):
        res = await run_pre_production_async(state, client=MagicMock())
    assert res.style_bible == style_bible
    assert len(res.storyboard) == 2

    # 3. optimize_prompt enforces style_bible even if the LLM drops it on Shot 2
    with patch("app.agents.pipeline.run_adk_agent", new=AsyncMock(return_value="Smooth tracking shot of hero leaping across rain-slicked alley.")):
        opt = await optimize_prompt(raw_prompt="Hero leaps across alley", style_bible=style_bible, client=MagicMock())
    assert "1980s Japanese cel sakuga" in opt

    # 4. Nano Banana anchor generation respects style_bible instead of hardcoding photorealistic
    captured_prompts = []
    def _fake_nb(contents, aspect_ratio="1:1", client=None):
        captured_prompts.append(" ".join(str(c) for c in contents))
        return b"fake_png_bytes"

    with patch("app.tools.reference_prep._call_nanobanana_image", side_effect=_fake_nb):
        generate_anchor_with_nanobanana("Hero Pilot", "red flight jacket", category="character", style_bible=style_bible)
    assert captured_prompts
    assert "1980s Japanese cel sakuga" in captured_prompts[0]
    assert "photorealistic canonical" not in captured_prompts[0]
