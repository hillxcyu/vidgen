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
"""Gemini 3.8 TTS voiceover soundtrack, Vertex AI Lyria music generation, and FFMPEG mastering."""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import urllib.request
import wave
from typing import Any, Dict, List, Optional, Tuple

import google.auth
import google.auth.transport.requests

from app.config import Config
from app.tools.stitcher import _has_audio_stream, _video_stream_duration
from app.tools.tts_client import ensure_riff_wav_bytes, synthesize_tts_wav


def detect_language_code(text: str, explicit_lang: Optional[str] = None) -> str:
    """Detects language code (en-US vs cmn-CN) when not explicitly provided."""
    if explicit_lang and explicit_lang.strip():
        return explicit_lang.strip()
    if re.search(r"[\u4e00-\u9fff]", text or ""):
        return "cmn-CN"
    return "en-US"


def synthesize_voiceover_soundtrack(
    text: str,
    voice_name: str = "Kore",
    language_code: Optional[str] = None,
    style: str = "",
    model_name: Optional[str] = None,
    client: Optional[Any] = None,
) -> Tuple[bytes, Dict[str, Any]]:
    """Generates a full narration/voiceover WAV soundtrack via Vertex AI `gemini-3.8-flash-tts`."""
    lang = detect_language_code(text, language_code)
    return synthesize_tts_wav(
        text=text,
        voice_name=voice_name or Config.DEFAULT_TTS_VOICE,
        language_code=lang,
        style=style,
        model_name=model_name or Config.TTS_MODEL,
        client=client,
    )


def generate_lyria_music_wav(
    prompt: str,
    negative_prompt: str = "vocals, singing, speech, distortion, harsh noise",
    seed: Optional[int] = None,
    project_id: Optional[str] = None,
    location: Optional[str] = None,
    model_name: Optional[str] = None,
) -> Tuple[bytes, Dict[str, Any]]:
    """Generates a 48 kHz stereo instrumental WAV soundtrack using Vertex AI Lyria (`lyria-002`)."""
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ValueError("Music prompt cannot be empty.")

    proj = project_id or Config.PROJECT_ID
    loc = location or Config.LYRIA_LOCATION or "us-central1"
    model = model_name or Config.LYRIA_MODEL or "lyria-002"

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    auth_req = google.auth.transport.requests.Request()
    creds.refresh(auth_req)

    endpoint = (
        f"https://{loc}-aiplatform.googleapis.com/v1/projects/{proj}"
        f"/locations/{loc}/publishers/google/models/{model}:predict"
    )
    instance: Dict[str, Any] = {"prompt": clean_prompt}
    if negative_prompt and negative_prompt.strip():
        instance["negative_prompt"] = negative_prompt.strip()
    if seed is not None:
        instance["seed"] = int(seed)

    payload = json.dumps({"instances": [instance], "parameters": {"sample_count": 1}}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Authorization": f"Bearer {creds.token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    predictions = body.get("predictions") or []
    if not predictions:
        raise RuntimeError(f"Lyria ({model}) returned no predictions.")
    pred0 = predictions[0]
    b64_audio = (
        pred0.get("bytesBase64Encoded")
        or pred0.get("audioContent")
        or pred0.get("audio")
    )
    if not b64_audio:
        raise RuntimeError(f"Lyria ({model}) prediction missing bytesBase64Encoded.")

    raw_bytes = base64.b64decode(b64_audio)
    wav_bytes = ensure_riff_wav_bytes(raw_bytes, sample_rate=48000, channels=2, sampwidth=2)
    dur_sec = 0.0
    rate = 48000
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate() or 48000
            dur_sec = round(wf.getnframes() / float(rate), 3) if rate > 0 else 0.0
    except Exception:
        pass

    return wav_bytes, {
        "model": model,
        "location": loc,
        "prompt": clean_prompt,
        "duration_sec": dur_sec,
        "sample_rate_hz": int(rate),
        "bytes": len(wav_bytes),
    }


def mix_soundtrack_into_video(
    video_path: str,
    output_path: str,
    voiceover_wav_path: Optional[str] = None,
    music_wav_path: Optional[str] = None,
    video_audio_volume: Optional[float] = None,
    voiceover_volume: Optional[float] = None,
    music_volume: Optional[float] = None,
    duck_music_under_vo: bool = True,
    dialogue_gain: float = 1.0,
    ambience_gain: float = 0.85,
    music_gain: float = 0.35,
    normalize_lufs: bool = True,
    fade_out_sec: float = 1.2,
) -> str:
    """Mixes 3-stem audio (Dialogue/VO + Ambience/Native + Music) via FFMPEG with -14 LUFS mastering.

    Supports all stem combinations: (VO + Music + Native), (VO + Native), (Music + Native),
    (Native-only loudness/gain master), and silent video inputs.
    Applies smooth fade-in/fade-out on the music bed, automatic `sidechaincompress` ducking
    when both voiceover and music are present, and EBU R128 `-14 LUFS` loudness normalization.
    """
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Video not found: {video_path}")
    has_vo = bool(voiceover_wav_path and os.path.exists(voiceover_wav_path) and os.path.getsize(voiceover_wav_path) > 0)
    has_bgm = bool(music_wav_path and os.path.exists(music_wav_path) and os.path.getsize(music_wav_path) > 0)

    eff_ambience = (
        float(video_audio_volume)
        if (video_audio_volume is not None and ambience_gain == 0.85)
        else float(ambience_gain)
    )
    eff_dialogue = (
        float(voiceover_volume)
        if (voiceover_volume is not None and dialogue_gain == 1.0)
        else float(dialogue_gain)
    )
    eff_music = (
        float(music_volume)
        if (music_volume is not None and music_gain == 0.35)
        else float(music_gain)
    )

    abs_vid = os.path.abspath(video_path)
    abs_out = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(abs_out), exist_ok=True)

    vid_dur = max(1.0, _video_stream_duration(abs_vid))
    has_native_stream = _has_audio_stream(abs_vid)
    vid_has_audio = has_native_stream and (eff_ambience > 0.01 or (not has_vo and not has_bgm))

    if not has_vo and not has_bgm and not vid_has_audio:
        if abs_vid != abs_out:
            shutil.copy2(abs_vid, abs_out)
        return abs_out

    cmd: List[str] = ["ffmpeg", "-y", "-i", abs_vid]
    next_idx = 1
    vo_idx: Optional[int] = None
    bgm_idx: Optional[int] = None

    if has_vo and voiceover_wav_path:
        cmd.extend(["-i", os.path.abspath(voiceover_wav_path)])
        vo_idx = next_idx
        next_idx += 1
    if has_bgm and music_wav_path:
        cmd.extend(["-i", os.path.abspath(music_wav_path)])
        bgm_idx = next_idx
        next_idx += 1

    fade_out_d = max(0.0, min(float(fade_out_sec or 0.0), vid_dur * 0.5))
    fade_out_start = max(0.0, round(vid_dur - fade_out_d, 3))
    filter_parts: List[str] = []
    mix_labels: List[str] = []

    if vid_has_audio:
        filter_parts.append(
            f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={max(0.0, eff_ambience):.3f},"
            f"apad=whole_dur={vid_dur:.4f},atrim=0:{vid_dur:.4f},asetpts=PTS-STARTPTS[orig_a]"
        )
        mix_labels.append("[orig_a]")

    if vo_idx is not None:
        filter_parts.append(
            f"[{vo_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={max(0.0, eff_dialogue):.3f},"
            f"apad=whole_dur={vid_dur:.4f},atrim=0:{vid_dur:.4f},asetpts=PTS-STARTPTS[vo_raw]"
        )
        if bgm_idx is not None and duck_music_under_vo:
            filter_parts.append("[vo_raw]asplit=2[vo_mix][vo_sc]")
            mix_labels.append("[vo_mix]")
        else:
            mix_labels.append("[vo_raw]")

    if bgm_idx is not None:
        fade_chain = f"afade=t=in:st=0:d=0.5"
        if fade_out_d > 0.01:
            fade_chain += f",afade=t=out:st={fade_out_start:.3f}:d={fade_out_d:.3f}"
        filter_parts.append(
            f"[{bgm_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"aloop=loop=-1:size=2000000000,atrim=0:{vid_dur:.4f},asetpts=PTS-STARTPTS,"
            f"volume={max(0.0, eff_music):.3f},"
            f"{fade_chain}[bgm_raw]"
        )
        if vo_idx is not None and duck_music_under_vo:
            filter_parts.append(
                "[bgm_raw][vo_sc]sidechaincompress=threshold=0.02:ratio=5:attack=40:release=350[bgm_duck]"
            )
            mix_labels.append("[bgm_duck]")
        else:
            mix_labels.append("[bgm_raw]")

    loudnorm_chain = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000," if normalize_lufs else ""
    if len(mix_labels) == 1:
        filter_parts.append(f"{mix_labels[0]}{loudnorm_chain}alimiter=limit=0.95[outa]")
    else:
        filter_parts.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=2:normalize=0,"
            f"{loudnorm_chain}alimiter=limit=0.95[outa]"
        )

    cmd.extend([
        "-filter_complex", ";".join(filter_parts),
        "-map", "0:v:0",
        "-map", "[outa]",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart",
        abs_out,
    ])
    try:
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError as err:
        raise RuntimeError(
            f"FFMPEG soundtrack mixing failed: {err.stderr.decode('utf-8', errors='ignore')}"
        ) from err
    return abs_out
