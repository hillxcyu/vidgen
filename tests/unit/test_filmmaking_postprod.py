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
"""Unit tests for filmmaking post-production upgrades: DI color-match, grain, J/L cuts, 3-stem mixer."""

import json
import os
import subprocess
import wave
from typing import Tuple
from unittest.mock import MagicMock

import cv2
import numpy as np
import pytest

from app.agents.editor import clamp_edl_item, run_editor_agent_async
from app.state import EditDecisionItem, PipelineState, VideoShot
from app.tools.audio_studio import mix_soundtrack_into_video
from app.tools.stitcher import (
    _has_audio_stream,
    _video_stream_duration,
    color_match_clip_to_reference,
    compute_clip_lab_stats,
    stitch_videos_with_edl,
)


def _make_dummy_mp4(
    path: str,
    seconds: float = 2.0,
    fps: int = 12,
    color: Tuple[int, int, int] = (40, 120, 220),
    with_audio: bool = False,
    tone_hz: float = 440.0,
    audio_amp: float = 0.25,
    silence_first_sec: float = 0.0,
    silence_last_sec: float = 0.0,
) -> str:
    """Creates a small valid MP4 clip (optionally with an AAC tone track) for FFMPEG tests."""
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    raw_video = path if not with_audio else f"{path}.silent.mp4"
    writer = cv2.VideoWriter(raw_video, fourcc, fps, (160, 96))
    rng = np.random.default_rng(42)
    base = np.full((96, 160, 3), color, dtype=np.int16)
    jitter = rng.integers(-12, 13, size=(96, 160, 3), dtype=np.int16)
    frame = np.clip(base + jitter, 0, 255).astype(np.uint8)
    for _ in range(int(round(seconds * fps))):
        writer.write(frame)
    writer.release()

    if not with_audio:
        return path

    rate = 48000
    n_samples = int(round(seconds * rate))
    t = np.arange(n_samples, dtype=np.float32) / float(rate)
    signal = audio_amp * np.sin(2.0 * np.pi * tone_hz * t)
    if silence_first_sec > 0.0:
        signal[: min(n_samples, int(silence_first_sec * rate))] = 0.0
    if silence_last_sec > 0.0:
        signal[max(0, n_samples - int(silence_last_sec * rate)) :] = 0.0
    pcm = np.clip(signal * 32767.0, -32767, 32767).astype(np.int16)

    wav_path = f"{path}.wav"
    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", raw_video,
            "-i", wav_path,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
            "-shortest",
            path,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    os.remove(raw_video)
    os.remove(wav_path)
    return path


def _make_tone_wav(
    path: str,
    seconds: float = 2.0,
    rate: int = 24000,
    channels: int = 1,
    tone_hz: float = 330.0,
    amp: float = 0.2,
) -> str:
    """Creates a small valid RIFF WAV file with a sine tone."""
    n_frames = int(round(seconds * rate))
    t = np.arange(n_frames, dtype=np.float32) / float(rate)
    mono = np.clip(amp * np.sin(2.0 * np.pi * tone_hz * t) * 32767.0, -32767, 32767).astype(np.int16)
    samples = np.repeat(mono[:, None], channels, axis=1).reshape(-1) if channels > 1 else mono
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return path


def _extract_audio_pcm(video_path: str, rate: int = 16000) -> np.ndarray:
    """Extracts mono float32 audio samples from an MP4 via ffmpeg for waveform assertions."""
    res = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", video_path,
            "-ac", "1", "-ar", str(rate), "-f", "s16le", "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def test_color_match_lab_stats_and_di_grain_stitch(tmp_path):
    """Tests compute_clip_lab_stats, color_match_clip_to_reference, and stitch_videos_with_edl DI pass."""
    assert compute_clip_lab_stats(str(tmp_path / "missing.mp4")) is None

    # Warm amber reference clip vs cool blue target clip (with audio on target)
    warm_clip = _make_dummy_mp4(str(tmp_path / "warm.mp4"), seconds=2.0, color=(40, 140, 220), with_audio=True)
    cool_clip = _make_dummy_mp4(str(tmp_path / "cool.mp4"), seconds=2.0, color=(210, 110, 40), with_audio=True)

    warm_stats = compute_clip_lab_stats(warm_clip, sample_frames=8)
    cool_stats = compute_clip_lab_stats(cool_clip, sample_frames=8)
    assert warm_stats is not None and cool_stats is not None
    assert warm_stats[0].shape == (3,)
    assert warm_stats[1].shape == (3,)

    matched_path = str(tmp_path / "cool_matched.mp4")
    out_matched = color_match_clip_to_reference(cool_clip, warm_stats, matched_path, strength=0.75)
    assert os.path.exists(out_matched)
    assert _has_audio_stream(out_matched)

    matched_stats = compute_clip_lab_stats(out_matched, sample_frames=8)
    assert matched_stats is not None
    # LAB distance to reference must decrease significantly after Reinhard transfer
    dist_before = float(np.linalg.norm(cool_stats[0] - warm_stats[0]))
    dist_after = float(np.linalg.norm(matched_stats[0] - warm_stats[0]))
    assert dist_after < dist_before * 0.5

    # Full EDL stitch with enable_color_match=True and film_grain=4.0
    stitched_out = str(tmp_path / "stitched_di.mp4")
    edl = [
        {"shot_index": 1, "order": 1, "trim_start_sec": 0.0, "trim_end_sec": 2.0, "transition_out": "crossfade_80ms"},
        {"shot_index": 2, "order": 2, "trim_start_sec": 0.0, "trim_end_sec": 2.0, "transition_out": "none"},
    ]
    res = stitch_videos_with_edl(
        {1: warm_clip, 2: cool_clip},
        edl,
        stitched_out,
        enable_color_match=True,
        film_grain=4.0,
    )
    assert os.path.exists(res)
    assert _has_audio_stream(res)
    dur = _video_stream_duration(res)
    assert 3.4 <= dur <= 4.3


def test_stitch_videos_with_edl_j_cut_and_l_cut(tmp_path):
    """Tests J-cut (audio_offset_sec=-0.5) and L-cut (audio_offset_sec=0.5) producing valid MP4 with audio."""
    # Clip 1: audible tone, silent tail or full tone; Clip 2: audible tone
    c1_silent_end = _make_dummy_mp4(
        str(tmp_path / "c1_j.mp4"),
        seconds=2.5,
        color=(60, 120, 200),
        with_audio=True,
        tone_hz=300.0,
        silence_last_sec=0.8,
    )
    c2_full = _make_dummy_mp4(
        str(tmp_path / "c2_j.mp4"),
        seconds=2.5,
        color=(180, 100, 60),
        with_audio=True,
        tone_hz=660.0,
    )

    j_out = str(tmp_path / "master_jcut.mp4")
    j_res = stitch_videos_with_edl(
        {1: c1_silent_end, 2: c2_full},
        [
            {
                "shot_index": 1,
                "order": 1,
                "trim_start_sec": 0.0,
                "trim_end_sec": 2.5,
                "transition_out": "hard_cut",
                "audio_offset_sec": -0.5,
            },
            {
                "shot_index": 2,
                "order": 2,
                "trim_start_sec": 0.0,
                "trim_end_sec": 2.5,
                "transition_out": "none",
                "audio_offset_sec": 0.0,
            },
        ],
        j_out,
    )
    assert os.path.exists(j_res)
    assert _has_audio_stream(j_res)
    assert 4.4 <= _video_stream_duration(j_res) <= 5.5

    # Verify J-cut audio leads early into the silent tail [2.05s..2.45s] before the 2.5s visual cut
    pcm_j = _extract_audio_pcm(j_res, rate=16000)
    pre_cut_slice = pcm_j[int(2.1 * 16000) : int(2.45 * 16000)]
    assert float(np.sqrt(np.mean(pre_cut_slice ** 2))) > 0.01

    # L-cut test with trimmed clip 1 (extra post-roll available) -> audio trails past cut
    c1_full = _make_dummy_mp4(
        str(tmp_path / "c1_l.mp4"),
        seconds=3.0,
        color=(80, 160, 90),
        with_audio=True,
        tone_hz=440.0,
    )
    c2_silent_head = _make_dummy_mp4(
        str(tmp_path / "c2_l.mp4"),
        seconds=2.5,
        color=(120, 80, 190),
        with_audio=True,
        tone_hz=550.0,
        silence_first_sec=1.0,
    )
    l_out = str(tmp_path / "master_lcut.mp4")
    l_res = stitch_videos_with_edl(
        {1: c1_full, 2: c2_silent_head},
        [
            {
                "shot_index": 1,
                "order": 1,
                "trim_start_sec": 0.0,
                "trim_end_sec": 2.0,
                "transition_out": "crossfade_80ms",
                "audio_offset_sec": 0.5,
            },
            {
                "shot_index": 2,
                "order": 2,
                "trim_start_sec": 0.0,
                "trim_end_sec": 2.5,
                "transition_out": "none",
                "audio_offset_sec": 0.0,
            },
        ],
        l_out,
    )
    assert os.path.exists(l_res)
    assert _has_audio_stream(l_res)
    assert 3.9 <= _video_stream_duration(l_res) <= 4.9

    # Verify L-cut audio from clip 1 trails past the ~1.92s visual cut into [2.0s..2.35s]
    pcm_l = _extract_audio_pcm(l_res, rate=16000)
    post_cut_slice = pcm_l[int(2.0 * 16000) : int(2.35 * 16000)]
    assert float(np.sqrt(np.mean(post_cut_slice ** 2))) > 0.01


def test_mix_soundtrack_into_video_3stem_and_lufs_combinations(tmp_path):
    """Tests 3-stem audio mixer + -14 LUFS loudness normalization across all stem combinations."""
    vid_audio = _make_dummy_mp4(str(tmp_path / "vid_audio.mp4"), seconds=2.5, with_audio=True)
    vid_silent = _make_dummy_mp4(str(tmp_path / "vid_silent.mp4"), seconds=2.5, with_audio=False)
    vo = _make_tone_wav(str(tmp_path / "vo.wav"), seconds=2.0, rate=24000, channels=1, tone_hz=300.0)
    bgm = _make_tone_wav(str(tmp_path / "bgm.wav"), seconds=2.5, rate=48000, channels=2, tone_hz=220.0)

    # 1. VO + Music + Native with 3-stem gains & -14 LUFS normalization
    out_3stem = str(tmp_path / "out_3stem.mp4")
    res1 = mix_soundtrack_into_video(
        vid_audio,
        out_3stem,
        voiceover_wav_path=vo,
        music_wav_path=bgm,
        dialogue_gain=1.0,
        ambience_gain=0.85,
        music_gain=0.35,
        normalize_lufs=True,
        fade_out_sec=0.8,
    )
    assert os.path.exists(res1) and _has_audio_stream(res1)

    # 2. VO + Native
    out_vo_native = str(tmp_path / "out_vo_native.mp4")
    res2 = mix_soundtrack_into_video(
        vid_audio,
        out_vo_native,
        voiceover_wav_path=vo,
        dialogue_gain=1.1,
        ambience_gain=0.6,
        normalize_lufs=True,
    )
    assert os.path.exists(res2) and _has_audio_stream(res2)

    # 3. Music + Native
    out_bgm_native = str(tmp_path / "out_bgm_native.mp4")
    res3 = mix_soundtrack_into_video(
        vid_audio,
        out_bgm_native,
        music_wav_path=bgm,
        ambience_gain=0.7,
        music_gain=0.4,
        normalize_lufs=True,
    )
    assert os.path.exists(res3) and _has_audio_stream(res3)

    # 4. Native-only loudness/gain master
    out_native_only = str(tmp_path / "out_native_only.mp4")
    res4 = mix_soundtrack_into_video(
        vid_audio,
        out_native_only,
        ambience_gain=0.9,
        normalize_lufs=True,
    )
    assert os.path.exists(res4) and _has_audio_stream(res4)

    # 5a. Silent video + VO + Music
    out_silent_mix = str(tmp_path / "out_silent_mix.mp4")
    res5a = mix_soundtrack_into_video(
        vid_silent,
        out_silent_mix,
        voiceover_wav_path=vo,
        music_wav_path=bgm,
        dialogue_gain=1.0,
        music_gain=0.35,
        normalize_lufs=True,
    )
    assert os.path.exists(res5a) and _has_audio_stream(res5a)

    # 5b. Silent video + no stems (graceful copy without error)
    out_silent_noop = str(tmp_path / "out_silent_noop.mp4")
    res5b = mix_soundtrack_into_video(vid_silent, out_silent_noop, normalize_lufs=True)
    assert os.path.exists(res5b)


@pytest.mark.asyncio
async def test_clamp_edl_item_and_editor_agent_audio_offset(tmp_path):
    """Tests clamp_edl_item clamping audio_offset_sec to [-1.5, 1.5] and EditorAgent parsing."""
    low = EditDecisionItem(shot_index=1, order=1, trim_start_sec=0.0, trim_end_sec=8.0, audio_offset_sec=-2.0)
    high = EditDecisionItem(shot_index=2, order=2, trim_start_sec=0.0, trim_end_sec=8.0, audio_offset_sec=1.9)
    mid = EditDecisionItem(shot_index=3, order=3, trim_start_sec=0.0, trim_end_sec=8.0, audio_offset_sec=-0.5)

    assert clamp_edl_item(low, raw_dur=8.0).audio_offset_sec == -1.5
    assert clamp_edl_item(high, raw_dur=8.0).audio_offset_sec == 1.5
    assert clamp_edl_item(mid, raw_dur=8.0).audio_offset_sec == -0.5

    c1 = _make_dummy_mp4(str(tmp_path / "s1.mp4"), seconds=4.0)
    c2 = _make_dummy_mp4(str(tmp_path / "s2.mp4"), seconds=4.0)
    state = PipelineState(
        original_intent="Dialogue commercial",
        shots=[
            VideoShot(shot_index=1, prompt="Shot 1", video_path=c1, status="completed"),
            VideoShot(shot_index=2, prompt="Shot 2", video_path=c2, status="completed"),
        ],
    )
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps({
        "summary": "Added J-cut across seam 1->2",
        "edl": [
            {
                "shot_index": 1,
                "order": 1,
                "trim_start_sec": 0.0,
                "trim_end_sec": 4.0,
                "transition_out": "hard_cut",
                "audio_offset_sec": -0.6,
                "action": "J_CUT",
                "editor_note": "Lead Shot 2 dialogue 0.6s early.",
            },
            {
                "shot_index": 2,
                "order": 2,
                "trim_start_sec": 0.0,
                "trim_end_sec": 4.0,
                "transition_out": "none",
                "audio_offset_sec": 0.7,
                "action": "KEEP",
                "editor_note": "Final clip.",
            },
        ],
    })
    mock_client.models.generate_content.return_value = mock_resp

    edl, _ = await run_editor_agent_async(state=state, client=mock_client)
    assert len(edl) == 2
    assert edl[0].audio_offset_sec == -0.6
    # Final clip must always force audio_offset_sec back to 0.0
    assert edl[1].audio_offset_sec == 0.0
