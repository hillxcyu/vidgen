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
"""Unit tests for Pre-Production & Production filmmaking upgrades:
1. Script Supervisor Blocking & Lighting/Lens Notes
2. Canonical Location Plates
3. Per-Shot Take Bin ("Dailies")
4. Offline -> Online Conform Helper
"""

import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import cv2
import numpy as np
import pytest

from app.agents.pipeline import (
    _execute_single_shot,
    conform_edl_shots_to_hd_async,
    optimize_prompt,
    run_pre_production_async,
)
from app.state import (
    EditDecisionItem,
    PipelineState,
    ShotTake,
    StoryboardEntry,
    VideoShot,
)
from app.tools.reference_prep import plan_and_generate_shot_assets_async


def _make_dummy_mp4_bytes(tmp_path, name: str = "clip.mp4", seconds: float = 2.0, color=(40, 120, 220)) -> bytes:
    """Generates a valid small MP4 file and returns its raw bytes."""
    path = str(tmp_path / name)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(path, fourcc, 12, (160, 96))
    frame = np.full((96, 160, 3), color, dtype=np.uint8)
    for _ in range(int(seconds * 12)):
        writer.write(frame)
    writer.release()
    with open(path, "rb") as fp:
        return fp.read()


@pytest.mark.asyncio
async def test_script_supervisor_blocking_and_lighting_lens_notes(tmp_path):
    """Storyboarder parses screen_direction/lighting_lens_note/location_id onto StoryboardEntry & VideoShot,
    and optimize_prompt / _execute_single_shot inject them into the prompt optimizer context."""
    sb_payload = json.dumps({
        "style_bible": "35mm anamorphic cinema with warm amber tungsten key light",
        "scenes": [
            {
                "scene_number": 1,
                "duration_sec": 6,
                "description": "Courier walks across neon rooftop",
                "camera_angle": "wide",
                "screen_direction": "moving left-to-right, facing camera-right",
                "lighting_lens_note": "warm golden backlight from frame-left, 35mm shallow DOF",
                "location_id": "Rainy Rooftop",
                "mode_override": "reference",
            },
            {
                "scene_number": 2,
                "duration_sec": 6,
                "description": "Courier opens titanium briefcase",
                "camera_angle": "close-up",
                "screen_direction": "angled camera-right matching eyeline",
                "lighting_lens_note": "warm golden backlight from frame-left, 50mm f/1.8",
                "location_id": "rainy_rooftop",
                "mode_override": "reference",
            },
        ],
    })
    captured_sb_prompts = []

    async def _fake_adk(agent, prompt, **kwargs):
        if "StoryboarderAgent" in prompt:
            captured_sb_prompts.append(prompt)
            return sb_payload
        return "Screenplay draft"

    state = PipelineState(original_intent="Rooftop briefcase delivery", mode="reference", num_shots=2)
    with patch("app.agents.pipeline.run_adk_agent", side_effect=_fake_adk):
        out = await run_pre_production_async(state=state, output_dir=str(tmp_path), client=MagicMock())

    assert captured_sb_prompts
    assert "screen_direction" in captured_sb_prompts[0]
    assert "lighting_lens_note" in captured_sb_prompts[0]
    assert "location_id" in captured_sb_prompts[0]

    assert out.storyboard[0].screen_direction == "moving left-to-right, facing camera-right"
    assert out.storyboard[0].lighting_lens_note == "warm golden backlight from frame-left, 35mm shallow DOF"
    assert out.storyboard[0].location_id == "rainy_rooftop"
    assert out.storyboard[1].location_id == "rainy_rooftop"

    assert out.shots[0].screen_direction == "moving left-to-right, facing camera-right"
    assert out.shots[0].lighting_lens_note == "warm golden backlight from frame-left, 35mm shallow DOF"
    assert out.shots[0].location_id == "rainy_rooftop"

    # Verify optimize_prompt injects both blocking & lighting/lens context
    opt_prompts = []

    async def _fake_opt_adk(agent, prompt, **kwargs):
        opt_prompts.append(prompt)
        return "35mm anamorphic cinema continuous single take."

    with patch("app.agents.pipeline.run_adk_agent", side_effect=_fake_opt_adk):
        await optimize_prompt(
            raw_prompt="Courier walks across rooftop",
            style_bible=out.style_bible,
            screen_direction=out.shots[0].screen_direction,
            lighting_lens_note=out.shots[0].lighting_lens_note,
            client=MagicMock(),
        )
    assert opt_prompts
    assert "moving left-to-right, facing camera-right" in opt_prompts[0]
    assert "warm golden backlight from frame-left, 35mm shallow DOF" in opt_prompts[0]
    assert "180-degree" in opt_prompts[0]

    # Verify _execute_single_shot forwards shot.screen_direction & shot.lighting_lens_note to optimize_prompt
    clip_bytes = _make_dummy_mp4_bytes(tmp_path, "src_blocking.mp4", seconds=1.0)
    with patch("app.agents.pipeline.optimize_prompt", new=AsyncMock(return_value="optimized")) as mock_opt, \
         patch("app.agents.pipeline.audit_prompt_health", new=AsyncMock(return_value=True)), \
         patch("app.agents.pipeline.generate_omni_clip", return_value=clip_bytes), \
         patch("app.agents.pipeline.evaluate_clip_quality", new=AsyncMock(return_value={"score": 0.92, "verdict": "PASSED"})):
        out.max_attempts = 1
        await _execute_single_shot(
            idx=0,
            shot=out.shots[0],
            effective_mode="reference",
            state=out,
            output_dir=str(tmp_path),
            prev_frame_b64=None,
            prev_last_frame_b64=None,
            prev_clip_path=None,
            prev_video_tail_b64=None,
            prev_video_tail_sec=0.0,
            client=MagicMock(),
            rater_client=MagicMock(),
        )
    mock_opt.assert_awaited_once()
    kwargs = mock_opt.call_args.kwargs
    assert kwargs["screen_direction"] == "moving left-to-right, facing camera-right"
    assert kwargs["lighting_lens_note"] == "warm golden backlight from frame-left, 35mm shallow DOF"


@pytest.mark.asyncio
async def test_canonical_location_plates_and_deterministic_postcheck(tmp_path):
    """Asset Planner generates 1 canonical environment plate in style_bible per recurring location_id
    and deterministic post-check ensures every scene sharing that location_id receives it."""
    style_bible = "1980s cel-shaded anime with hand-painted watercolor backgrounds"
    state = PipelineState(
        original_intent="Rooftop & cafe detective story",
        mode="auto",
        style_bible=style_bible,
        storyboard=[
            StoryboardEntry(scene_number=1, description="Detective on wet roof", location_id="rainy_rooftop"),
            StoryboardEntry(scene_number=2, description="Detective orders espresso", location_id="corner_cafe"),
            StoryboardEntry(scene_number=3, description="Detective finds clue on roof", location_id="rainy_rooftop"),
        ],
    )

    mock_client = MagicMock()
    plan_resp = MagicMock()
    # Deliberately omit loc_rainy_rooftop from Scene 3 in shot_assignments to exercise deterministic post-check
    plan_resp.text = json.dumps({
        "assets": [
            {"asset_id": "detective", "label": "Detective", "category": "character", "description": "Trench-coat detective"},
            {
                "asset_id": "loc_rainy_rooftop",
                "label": "Rainy Rooftop",
                "category": "environment",
                "description": "Neon-lit wet concrete rooftop with vents and rain puddles",
            },
        ],
        "shot_assignments": [
            {"scene_number": 1, "asset_ids": ["detective", "loc_rainy_rooftop"]},
            {"scene_number": 2, "asset_ids": ["detective"]},
            {"scene_number": 3, "asset_ids": ["detective"]},
        ],
    })
    mock_client.models.generate_content.return_value = plan_resp

    fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xdc\xccY\xe7\x00\x00\x00\x00IEND\xaeB`\x82"
    nb_calls = []

    def _fake_nb(label, desc, category="character", base_anchor_b64=None, aspect_ratio="1:1", client=None, style_bible=None):
        nb_calls.append((label, category, aspect_ratio, style_bible))
        return fake_png

    with patch("app.tools.reference_prep.generate_anchor_with_nanobanana", side_effect=_fake_nb):
        lib = await plan_and_generate_shot_assets_async(state=state, output_dir=str(tmp_path), client=mock_client)

    # Prompt sent to Asset Planner includes recurring location info
    planner_prompt = mock_client.models.generate_content.call_args.kwargs["contents"][0]
    assert "rainy_rooftop" in planner_prompt
    assert "category='environment'" in planner_prompt

    # Only 1 environment plate generated, rendered with state.style_bible and 16:9
    env_calls = [c for c in nb_calls if c[1] == "environment"]
    assert len(env_calls) == 1
    assert env_calls[0][2] == "16:9"
    assert env_calls[0][3] == style_bible

    assert any(a.asset_id == "loc_rainy_rooftop" and a.category == "environment" for a in lib)
    # Deterministic post-check assigned loc_rainy_rooftop to BOTH Scene 1 and Scene 3, not Scene 2
    assert "loc_rainy_rooftop" in state.storyboard[0].asset_ids
    assert "loc_rainy_rooftop" not in state.storyboard[1].asset_ids
    assert "loc_rainy_rooftop" in state.storyboard[2].asset_ids


@pytest.mark.asyncio
async def test_per_shot_take_bin_dailies_and_best_of_k_remake(tmp_path):
    """_execute_single_shot writes non-destructive versioned takes on every initial & remake attempt,
    sets active_take_id to Best-of-K winner, copies winning bytes to shot_N.mp4, and emits takes in EVALUATE_QUALITY."""
    take1_bytes = b"MP4_TAKE_1_BYTES_LOW"
    take2_bytes = b"MP4_TAKE_2_BYTES_WINNER"
    take3_bytes = b"MP4_TAKE_3_REMAKE_WINNER"
    take4_bytes = b"MP4_TAKE_4_REMAKE_WORSE"

    state = PipelineState(
        original_intent="Product hero shot",
        mode="reference",
        resolution="720p",
        max_attempts=2,
        shots=[VideoShot(shot_index=1, prompt="Bottle on marble counter")],
    )
    events = []

    # Initial production: attempt 1 scores 0.62, attempt 2 scores 0.91 -> take_2 wins
    with patch("app.agents.pipeline.optimize_prompt", new=AsyncMock(side_effect=["prompt v1", "prompt v2"])), \
         patch("app.agents.pipeline.audit_prompt_health", new=AsyncMock(return_value=True)), \
         patch("app.agents.pipeline.generate_omni_clip", side_effect=[take1_bytes, take2_bytes]), \
         patch(
             "app.agents.pipeline.evaluate_clip_quality",
             new=AsyncMock(side_effect=[
                 {"score": 0.62, "verdict": "REATTEMPT_REQUIRED", "feedback": "Improve lighting"},
                 {"score": 0.91, "verdict": "PASSED", "feedback": "Crisp"},
             ]),
         ):
        out_path = await _execute_single_shot(
            idx=0,
            shot=state.shots[0],
            effective_mode="reference",
            state=state,
            output_dir=str(tmp_path),
            prev_frame_b64=None,
            prev_last_frame_b64=None,
            prev_clip_path=None,
            prev_video_tail_b64=None,
            prev_video_tail_sec=0.0,
            client=MagicMock(),
            rater_client=MagicMock(),
            event_callback=events.append,
        )

    shot = state.shots[0]
    assert out_path == str(tmp_path / "shot_1.mp4")
    assert len(shot.takes) == 2
    assert [t.take_id for t in shot.takes] == ["take_1", "take_2"]
    assert [t.source for t in shot.takes] == ["auto", "auto"]
    assert shot.takes[0].quality_score == 0.62
    assert shot.takes[1].quality_score == 0.91
    assert shot.takes[0].video_url == "/output/shot_1_take_1.mp4"
    assert shot.takes[1].video_url == "/output/shot_1_take_2.mp4"
    assert (tmp_path / "shot_1_take_1.mp4").read_bytes() == take1_bytes
    assert (tmp_path / "shot_1_take_2.mp4").read_bytes() == take2_bytes
    assert (tmp_path / "shot_1.mp4").read_bytes() == take2_bytes
    assert shot.active_take_id == "take_2"

    eval_events = [e for e in events if e.get("action") == "EVALUATE_QUALITY"]
    assert len(eval_events) == 2
    assert len(eval_events[1]["details"]["takes"]) == 2
    assert eval_events[1]["details"]["active_take_id"] == "take_2"

    # Remake with edit_goal: attempt 1 scores 0.74, attempt 2 scores 0.60 -> Best-of-K winner is take_3!
    shot.edit_goal = "Add subtle mist"
    with patch("app.agents.pipeline.optimize_prompt", new=AsyncMock(side_effect=["remake v1", "remake v2"])), \
         patch("app.agents.pipeline.audit_prompt_health", new=AsyncMock(return_value=True)), \
         patch("app.agents.pipeline.generate_omni_clip", side_effect=[take3_bytes, take4_bytes]), \
         patch(
             "app.agents.pipeline.evaluate_clip_quality",
             new=AsyncMock(side_effect=[
                 {"score": 0.74, "verdict": "REATTEMPT_REQUIRED", "feedback": "Close"},
                 {"score": 0.60, "verdict": "REATTEMPT_REQUIRED", "feedback": "Worse"},
             ]),
         ):
        await _execute_single_shot(
            idx=0,
            shot=shot,
            effective_mode="reference",
            state=state,
            output_dir=str(tmp_path),
            prev_frame_b64=None,
            prev_last_frame_b64=None,
            prev_clip_path=None,
            prev_video_tail_b64=None,
            prev_video_tail_sec=0.0,
            client=MagicMock(),
            rater_client=MagicMock(),
        )

    assert len(shot.takes) == 4
    assert [t.take_id for t in shot.takes] == ["take_1", "take_2", "take_3", "take_4"]
    assert [t.source for t in shot.takes[2:]] == ["remake", "remake"]
    assert shot.active_take_id == "take_3"
    assert (tmp_path / "shot_1.mp4").read_bytes() == take3_bytes
    # Non-destructive: earlier takes remain intact on disk
    assert (tmp_path / "shot_1_take_1.mp4").read_bytes() == take1_bytes
    assert (tmp_path / "shot_1_take_2.mp4").read_bytes() == take2_bytes


@pytest.mark.asyncio
async def test_conform_edl_shots_to_hd_upscales_kept_shots_and_restitches(tmp_path):
    """conform_edl_shots_to_hd_async upscales kept EDL shots to 1080p, records conform takes, and re-stitches."""
    s1_draft = _make_dummy_mp4_bytes(tmp_path, "shot_1_take_1.mp4", seconds=2.0, color=(10, 40, 200))
    s2_draft = _make_dummy_mp4_bytes(tmp_path, "shot_2_take_1.mp4", seconds=2.0, color=(10, 200, 40))
    s3_draft = _make_dummy_mp4_bytes(tmp_path, "shot_3_take_1.mp4", seconds=2.0, color=(200, 40, 10))
    hd_clip_bytes = _make_dummy_mp4_bytes(tmp_path, "hd_template.mp4", seconds=2.0, color=(240, 240, 240))

    p1 = str(tmp_path / "shot_1_take_1.mp4")
    p2 = str(tmp_path / "shot_2_take_1.mp4")
    p3 = str(tmp_path / "shot_3_take_1.mp4")
    assert len(s1_draft) > 0 and len(s2_draft) > 0 and len(s3_draft) > 0

    state = PipelineState(
        original_intent="Offline to Online conform test",
        resolution="360p",
        draft_mode=True,
        draft_resolution="360p",
        shots=[
            VideoShot(
                shot_index=1,
                prompt="Shot 1",
                video_path=p1,
                quality_score=0.9,
                status="completed",
                active_take_id="take_1",
                takes=[ShotTake(take_id="take_1", attempt=1, video_path=p1, video_url="/output/shot_1_take_1.mp4", resolution="360p")],
            ),
            VideoShot(
                shot_index=2,
                prompt="Shot 2",
                video_path=p2,
                quality_score=0.88,
                status="completed",
                active_take_id="take_1",
                takes=[ShotTake(take_id="take_1", attempt=1, video_path=p2, video_url="/output/shot_2_take_1.mp4", resolution="360p")],
            ),
            VideoShot(
                shot_index=3,
                prompt="Shot 3 dropped",
                video_path=p3,
                quality_score=0.5,
                status="completed",
                active_take_id="take_1",
                takes=[ShotTake(take_id="take_1", attempt=1, video_path=p3, video_url="/output/shot_3_take_1.mp4", resolution="360p")],
            ),
        ],
        edl=[
            EditDecisionItem(shot_index=1, order=1, trim_start_sec=0.0, trim_end_sec=2.0, raw_duration_sec=2.0, transition_out="hard_cut", action="KEEP"),
            EditDecisionItem(shot_index=2, order=2, trim_start_sec=0.0, trim_end_sec=2.0, raw_duration_sec=2.0, transition_out="none", action="KEEP"),
            EditDecisionItem(shot_index=3, order=3, trim_start_sec=0.0, trim_end_sec=2.0, raw_duration_sec=2.0, transition_out="none", action="DROP"),
        ],
    )

    upscale_calls = []

    def _fake_upscale(video_bytes_or_b64, target_resolution="720p", source_resolution="360p", **kwargs):
        upscale_calls.append((source_resolution, target_resolution))
        return hd_clip_bytes

    events = []
    with patch("app.agents.pipeline.upscale_omni_clip", side_effect=_fake_upscale):
        res_state = await conform_edl_shots_to_hd_async(
            state=state,
            output_dir=str(tmp_path),
            target_resolution="1080p",
            client=MagicMock(),
            event_callback=events.append,
        )

    # Only the 2 kept shots (1 and 2) are upscaled, not dropped shot 3
    assert upscale_calls == [("360p", "1080p"), ("360p", "1080p")]
    for idx in (0, 1):
        sh = res_state.shots[idx]
        assert len(sh.takes) == 2
        assert sh.takes[-1].source == "conform"
        assert sh.takes[-1].resolution == "1080p"
        assert sh.active_take_id == "take_2"
        assert sh.video_path == str(tmp_path / f"shot_{sh.shot_index}_take_2.mp4")
        assert os.path.exists(sh.video_path)

    # Dropped shot 3 stays untouched
    assert len(res_state.shots[2].takes) == 1
    assert res_state.shots[2].active_take_id == "take_1"

    assert res_state.resolution == "1080p"
    assert res_state.stitched_video_path is not None
    assert os.path.exists(res_state.stitched_video_path)
    assert any(e.get("action") == "CONFORM_SHOT_HD" for e in events)
    assert any(e.get("action") == "CONCATENATE_CLIPS" for e in events)

    # Also verify fallback when state.edl is empty: conforms all completed shots & stitches via stitch_videos
    state_no_edl = PipelineState(
        original_intent="No EDL conform",
        resolution="720p",
        shots=[
            VideoShot(shot_index=1, prompt="S1", video_path=p1, status="completed"),
        ],
    )
    with patch("app.agents.pipeline.upscale_omni_clip", return_value=hd_clip_bytes) as mock_up:
        res2 = await conform_edl_shots_to_hd_async(
            state=state_no_edl,
            output_dir=str(tmp_path / "no_edl"),
            target_resolution="1080p",
            client=MagicMock(),
        )
    mock_up.assert_called_once()
    assert res2.shots[0].takes[0].source == "conform"
    assert res2.shots[0].active_take_id == "take_1"
    assert res2.stitched_video_path is not None and os.path.exists(res2.stitched_video_path)
