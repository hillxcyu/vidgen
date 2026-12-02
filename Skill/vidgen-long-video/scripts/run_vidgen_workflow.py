# Copyright 2026 Author:Hill YU(xcyu@)
"""End-to-end standalone ADK-free multi-shot video orchestration CLI (`vidgen-long-video`).

Executes pre-production storyboarding (`gemini-4-hydrogen`), Project Style Bible & Pre-Prod
Greenlight Gate, Canonical Nano Banana 2.1 Location Plates & 180-deg Script Supervisor blocking,
multi-shot video synthesis (`gemini-omni-1.2-flash` across R2V, `<FIRST_FRAME>` I2V chaining,
`5.0s` audio-intact `video_extend`, `hybrid`, and `tpvg_tts` with allowlist auto-fallback),
non-destructive Per-Shot Take Bin ("Dailies"), Offline 360p -> Online 1080p Conform,
Auto-Rater v2 (`gemini-4-hydrogen` with `MediaProcessing.AGENTIC`), DI Color-Match & Film Grain,
J-cut / L-cut EDL stitching, 3-stem `-14 LUFS` audio mastering (TTS + Ambience + Lyria `lyria-002`),
and Post-Stitch Master Seam Critic auditing, writing all artifacts and `run_manifest.json`
strictly to a local output directory.
"""
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai>=2.21.0",
#   "opencv-python-headless>=4.8.0",
#   "numpy>=1.24.0",
#   "pydantic>=2.6.0",
# ]
# ///

import argparse
import asyncio
import base64
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Dict, List, Optional

from google import genai
from pydantic import BaseModel, Field, model_validator

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import media_ops  # noqa: E402
import omni_direct  # noqa: E402
from media_ops import (  # noqa: E402
    build_contact_sheet,
    detect_r2v_first_frame_lock,
    detect_seam_jump_cut,
    encode_image_file_b64,
    extract_first_frame,
    extract_last_frame,
    extract_video_tail,
    get_video_duration,
    get_video_height,
    mix_voiceover_onto_video,
    split_wav_reference_chunks,
    stitch_videos,
    trim_video_prefix,
)
from omni_direct import (  # noqa: E402
    DirectConfig,
    DirectorPlanSpec,
    StoryboardEntrySpec,
    VisionProfileSpec,
    evaluate_clip_quality_direct,
    evaluate_stitched_master_direct,
    format_director_plan_markdown,
    generate_omni_clip_direct,
    generate_reference_image_direct,
    generate_storyboard_direct,
    generate_vision_and_plan_direct,
    get_direct_genai_client,
    normalize_tts_model_name,
    optimize_shot_prompt_direct,
    resolve_omni_shot_duration,
    synthesize_tts_track_direct,
    upscale_omni_clip_direct,
    validate_upscale_transition,
)


class ShotSpec(StoryboardEntrySpec):
    """Extended storyboard shot specification with Script Supervisor & J/L-cut continuity metadata."""

    screen_direction: Optional[str] = Field(
        default=None,
        description="180-degree rule / eyeline & movement blocking (e.g. 'moving left-to-right, facing camera-right').",
    )
    lighting_lens_note: Optional[str] = Field(
        default=None,
        description="Lighting direction, color temperature, and lens continuity note (e.g. 'warm golden key frame-left, 35mm shallow DOF').",
    )
    location_id: Optional[str] = Field(
        default=None,
        description="Snake_case recurring location slug for canonical Nano Banana environment plate reuse.",
    )
    audio_offset_sec: float = Field(
        default=0.0,
        description="J-cut (< 0) / L-cut (> 0) EDL audio offset in seconds (-1.5 to +1.5).",
    )
    asset_ids: List[str] = Field(default_factory=list, description="Optional assigned canonical asset/plate IDs.")

    @model_validator(mode="before")
    @classmethod
    def _coerce_storyboard_entry(cls, data: Any) -> Any:
        if isinstance(data, StoryboardEntrySpec) and not isinstance(data, ShotSpec):
            return data.model_dump()
        return data


class ShotRecord(BaseModel):
    shot_index: int
    effective_mode: str
    duration_sec: int = 10
    prompt: str
    evaluation_criteria: str
    spoken_dialogue: Optional[str] = None
    audio_mode: Optional[str] = None
    tts_audio_path: Optional[str] = None
    tts_duration_sec: Optional[float] = None
    screen_direction: Optional[str] = None
    lighting_lens_note: Optional[str] = None
    location_id: Optional[str] = None
    takes: List[Dict[str, Any]] = Field(default_factory=list)
    active_take_id: Optional[str] = None
    audio_offset_sec: float = 0.0
    attempts_used: int = 0
    quality_score: Optional[float] = None
    verdict: str = "PENDING"
    detected_genmedia_issues: List[str] = Field(default_factory=list)
    video_path: Optional[str] = None
    draft_video_path: Optional[str] = None
    first_frame_path: Optional[str] = None
    last_frame_path: Optional[str] = None
    render_sec: float = 0.0
    avu_sec: float = 0.0
    upscale_sec: float = 0.0
    upscale_telemetry: Optional[Dict[str, Any]] = None
    evaluation_report: Optional[Dict[str, Any]] = None


class InterpolationRepairRecord(BaseModel):
    shot_index: int
    trigger_reason: str
    original_score: float
    interpolated_score: float
    accepted: bool
    first_frame_path: str
    last_frame_path: str
    candidate_video_path: str
    original_video_path: Optional[str] = None
    evaluation_report: Optional[Dict[str, Any]] = None


class SceneSpec(BaseModel):
    scene_id: str = Field(description="Short slug such as 'scene_1'.")
    title: str = Field(default="", description="Human-readable scene chapter title.")
    mode: str = Field(default="video_extend", description="Scene continuity mode ('video_extend', 'i2v_chaining', 'reference', 'hybrid').")
    duration_sec: Optional[int] = Field(
        default=None,
        description="Optional default per-shot duration in seconds for shots in this scene (overrides CLI --duration when shot.duration_sec is unset).",
    )
    style_bible: Optional[str] = Field(default=None, description="Optional scene/project locked visual style directive.")
    location_id: Optional[str] = Field(default=None, description="Optional canonical location_id for this scene.")
    reference_paths: List[str] = Field(default_factory=list, description="Per-scene reference images (e.g., [hero_anchor.png, scene_plate.png]).")
    scene_plate_prompt: Optional[str] = Field(
        default=None,
        description="Optional prompt for `--stage plates` to synthesize a missing architectural scene plate via Nano Banana 2.1.",
    )
    opening_keyframe_prompt: Optional[str] = Field(
        default=None,
        description="Optional prompt to synthesize a grounded 16:9 opening keyframe if Shot 1 requires <FIRST_FRAME>+<LAST_FRAME> interpolation.",
    )
    closing_keyframe_prompt: Optional[str] = Field(
        default=None,
        description="Optional prompt to synthesize a grounded 16:9 closing keyframe if the final shot requires <FIRST_FRAME>+<LAST_FRAME> interpolation.",
    )
    shots: List[ShotSpec] = Field(default_factory=list)


class WorkflowManifest(BaseModel):
    created_at_utc: str
    original_intent: str
    mode: str
    num_shots: int
    status: str = "completed"
    style_bible: Optional[str] = None
    duration_per_shot_sec: int = 10
    aspect_ratio: str = "16:9"
    resolution: str = "720p"
    draft_mode: bool = False
    draft_resolution: Optional[str] = None
    orchestrator_model: str = DirectConfig.ORCHESTRATOR_MODEL
    video_gen_model: str = DirectConfig.VIDEO_GEN_MODEL
    media_processing: str = DirectConfig.MEDIA_PROCESSING
    elapsed_sec: float = 0.0
    draft_and_avu_sec: float = 0.0
    interpolation_repair_sec: float = 0.0
    upscale_sec: float = 0.0
    stitch_and_seam_audit_sec: float = 0.0
    output_dir: str
    reference_anchor_path: Optional[str] = None
    location_plates: Dict[str, str] = Field(default_factory=dict)
    storyboard_specs: List[Dict[str, Any]] = Field(default_factory=list)
    edl: List[Dict[str, Any]] = Field(default_factory=list)
    enable_color_match: bool = True
    film_grain: float = 0.0
    enable_lyria_music: bool = False
    music_prompt: Optional[str] = None
    music_wav_path: Optional[str] = None
    voiceover_wav_path: Optional[str] = None
    dialogue_gain: float = 1.0
    ambience_gain: float = 0.85
    music_gain: float = 0.35
    normalize_lufs: bool = True
    tts_model: Optional[str] = None
    tts_voice: Optional[str] = None
    qa_contact_sheet_path: Optional[str] = None
    escalation_report_path: Optional[str] = None
    human_review_required: bool = False
    stitched_video_path: Optional[str] = None
    stitched_duration_sec: float = 0.0
    shots: List[ShotRecord] = Field(default_factory=list)
    interpolation_repairs: List[InterpolationRepairRecord] = Field(default_factory=list)
    master_seam_report: Optional[Dict[str, Any]] = None


ProjectManifest = WorkflowManifest


class SceneManifestRecord(BaseModel):
    scene_id: str
    title: str
    output_dir: str
    scene_video_path: Optional[str] = None
    scene_duration_sec: float = 0.0
    elapsed_sec: float = 0.0
    draft_and_avu_sec: float = 0.0
    interpolation_repair_sec: float = 0.0
    upscale_sec: float = 0.0
    stitch_and_seam_audit_sec: float = 0.0
    reference_paths: List[str] = Field(default_factory=list)
    shots: List[ShotRecord] = Field(default_factory=list)
    interpolation_repairs: List[InterpolationRepairRecord] = Field(default_factory=list)
    scene_seam_report: Optional[Dict[str, Any]] = None


class MultiSceneWorkflowManifest(BaseModel):
    created_at_utc: str
    original_intent: str
    num_scenes: int
    total_shots: int
    status: str = "completed"
    style_bible: Optional[str] = None
    duration_per_shot_sec: int = 10
    aspect_ratio: str = "16:9"
    resolution: str = "720p"
    draft_mode: bool = False
    draft_resolution: Optional[str] = None
    orchestrator_model: str = DirectConfig.ORCHESTRATOR_MODEL
    video_gen_model: str = DirectConfig.VIDEO_GEN_MODEL
    media_processing: str = DirectConfig.MEDIA_PROCESSING
    elapsed_sec: float = 0.0
    sum_scene_draft_and_avu_sec: float = 0.0
    sum_scene_repair_sec: float = 0.0
    sum_scene_upscale_sec: float = 0.0
    master_stitch_and_seam_audit_sec: float = 0.0
    output_dir: str
    location_plates: Dict[str, str] = Field(default_factory=dict)
    enable_color_match: bool = True
    film_grain: float = 0.0
    enable_lyria_music: bool = False
    music_prompt: Optional[str] = None
    music_wav_path: Optional[str] = None
    dialogue_gain: float = 1.0
    ambience_gain: float = 0.85
    music_gain: float = 0.35
    normalize_lufs: bool = True
    tts_model: Optional[str] = None
    tts_voice: Optional[str] = None
    qa_contact_sheet_path: Optional[str] = None
    escalation_report_path: Optional[str] = None
    human_review_required: bool = False
    master_video_path: Optional[str] = None
    master_duration_sec: float = 0.0
    scenes: List[SceneManifestRecord] = Field(default_factory=list)
    master_seam_report: Optional[Dict[str, Any]] = None


def _segment_voiceover(voice_transcript: Optional[str], num_shots: int) -> List[Optional[str]]:
    """Splits a multi-sentence voiceover transcript evenly across N shots when per-shot lines are unset."""
    if not voice_transcript or not voice_transcript.strip():
        return [None] * num_shots
    text = voice_transcript.strip()
    if num_shots <= 1:
        return [text]
    import re
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    if len(sentences) >= num_shots:
        buckets: List[List[str]] = [[] for _ in range(num_shots)]
        for i, sent in enumerate(sentences):
            buckets[min(num_shots - 1, int(i * num_shots / len(sentences)))].append(sent)
        return [" ".join(b) if b else None for b in buckets]
    words = text.split()
    chunk = max(1, (len(words) + num_shots - 1) // num_shots)
    out: List[Optional[str]] = []
    for i in range(num_shots):
        seg = " ".join(words[i * chunk:(i + 1) * chunk]).strip()
        out.append(seg if seg else None)
    return out


class SpecValidationResult(BaseModel):
    """Structured pre-flight validation result returned by `validate_production_spec`."""

    valid: bool
    errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    total_shots: int = 0
    total_duration_sec: int = 0

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


def validate_production_spec(
    storyboard_specs: Optional[List[StoryboardEntrySpec]] = None,
    scene_specs: Optional[List[SceneSpec]] = None,
    default_mode: str = "video_extend",
    default_duration: int = 10,
    ignore_missing_plate_paths: bool = False,
    reference_paths: Optional[List[str]] = None,
) -> SpecValidationResult:
    """Validates storyboard/scene specs before video compute (`--check-spec` pre-flight)."""
    errors: List[str] = []
    warnings: List[str] = []
    total_shots = 0
    total_duration_sec = 0

    groups: List[tuple] = []
    if scene_specs:
        for sc in scene_specs:
            groups.append((sc.scene_id, sc.mode or default_mode, sc.duration_sec or default_duration, sc.reference_paths, sc.scene_plate_prompt, sc.shots))
    elif storyboard_specs:
        groups.append(("single_scene", default_mode, default_duration, list(reference_paths or []), None, storyboard_specs))

    for sc_id, sc_mode, sc_dur, ref_paths, plate_prompt, shots in groups:
        for rp in ref_paths or []:
            if rp and not os.path.exists(rp):
                if ignore_missing_plate_paths and plate_prompt:
                    warnings.append(f"[{sc_id}] Plate '{rp}' not yet rendered; will synthesize in --stage plates.")
                else:
                    errors.append(f"[{sc_id}] Missing reference asset on disk: '{rp}'.")

        prev_angle: Optional[str] = None
        for idx, sh in enumerate(shots):
            total_shots += 1
            eff_m = _resolve_effective_shot_mode(sc_mode, sh.mode_override, idx, bool(ref_paths))
            raw_dur = sh.duration_sec if sh.duration_sec is not None else sc_dur
            if eff_m == "video_extend" and raw_dur > 10:
                warnings.append(
                    f"[{sc_id} Shot #{sh.scene_number}] Requested duration {raw_dur}s exceeds GA 10s video_extend cap; clamped to 10s."
                )
            elif raw_dur < 3 or raw_dur > 15:
                warnings.append(
                    f"[{sc_id} Shot #{sh.scene_number}] Requested duration {raw_dur}s outside GA 3-15s bounds; clamped."
                )
            eff_dur = resolve_omni_shot_duration(
                requested_sec=sh.duration_sec,
                default_sec=sc_dur,
                task_or_mode=eff_m,
            )
            total_duration_sec += eff_dur

            if not (sh.evaluation_criteria and sh.evaluation_criteria.strip()):
                errors.append(f"[{sc_id} Shot #{sh.scene_number}] Empty evaluation_criteria.")

            if sh.spoken_dialogue and sh.spoken_dialogue.strip():
                words = len(sh.spoken_dialogue.strip().split())
                speech_window = max(1.5, float(eff_dur) - 2.0)
                wps = words / speech_window
                if wps > 2.4:
                    warnings.append(
                        f"[{sc_id} Shot #{sh.scene_number}] Spoken dialogue ({words} words in {eff_dur}s, {wps:.2f} wps > 2.4 wps) risks end-of-clip cutoff."
                    )

            cur_angle = (sh.shot_size or sh.camera_angle or "").strip().lower()
            if prev_angle and cur_angle and cur_angle == prev_angle and eff_m == "reference":
                warnings.append(
                    f"[{sc_id} Shot #{sh.scene_number}] Repeats identical camera angle '{cur_angle}' across hard cut (15-degree / shot-scale change rule)."
                )
            prev_angle = cur_angle

    return SpecValidationResult(
        valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        total_shots=total_shots,
        total_duration_sec=total_duration_sec,
    )


def _resolve_effective_shot_mode(
    pipeline_mode: str,
    shot_override: Optional[str],
    idx: int,
    has_references: bool,
) -> str:
    """Determines the exact generation conditioning mode for shot `idx` (0-based)."""
    raw = (shot_override or pipeline_mode or "reference").strip().lower()
    if raw in ("hybrid", "tpvg_tts"):
        return "reference" if idx == 0 else "video_extend"
    if idx == 0 and raw in ("i2v_chaining", "video_extend"):
        return "reference" if has_references else raw
    return raw


def _ensure_style_bible_in_prompt(prompt: str, style_bible: Optional[str]) -> str:
    """Guarantees the project's locked visual style directive is present in every shot and plate prompt."""
    if not style_bible or not str(style_bible).strip():
        return prompt
    sb = str(style_bible).strip().rstrip(".")
    p = (prompt or "").strip()
    if not p:
        return sb + "."
    stop = {
        "with", "from", "that", "this", "every", "shot", "must",
        "style", "visual", "render", "look", "film", "lighting", "color", "palette",
    }
    tokens = [t for t in re.findall(r"[a-z0-9]{4,}", sb.lower()) if t not in stop]
    p_low = p.lower()
    if tokens:
        matched = sum(1 for t in set(tokens) if t in p_low)
        if matched >= max(2, int(len(set(tokens)) * 0.55)):
            return p
    elif sb.lower() in p_low:
        return p
    return f"{sb}. {p}"


def _apply_director_continuity_directives(
    prompt: str,
    style_bible: Optional[str] = None,
    screen_direction: Optional[str] = None,
    lighting_lens_note: Optional[str] = None,
) -> str:
    """Enforces Project Style Bible, 180-deg screen direction, and lighting/lens continuity on a prompt."""
    out = (prompt or "").strip()
    if screen_direction and str(screen_direction).strip():
        sd = str(screen_direction).strip()
        if sd.lower() not in out.lower():
            out = f"{out} Screen blocking (180-deg axis): {sd}."
    if lighting_lens_note and str(lighting_lens_note).strip():
        ll = str(lighting_lens_note).strip()
        if ll.lower() not in out.lower():
            out = f"{out} Lighting & lens continuity: {ll}."
    return _ensure_style_bible_in_prompt(out, style_bible)


def _tpvg_audio_allowed(explicit_tpvg_mode: bool = False) -> bool:
    """Checks TPVG audio-reference availability with automatic fallback if backend rejected audio."""
    if bool(getattr(omni_direct, "_TPVG_AUDIO_UNSUPPORTED", False)):
        return False
    if explicit_tpvg_mode:
        return True
    avail_fn = getattr(omni_direct, "is_tpvg_audio_available", None)
    if callable(avail_fn):
        return bool(avail_fn())
    return True


def _call_generate_reference_image(
    prompt: str,
    reference_images_b64: Optional[List[str]] = None,
    aspect_ratio: str = "16:9",
    style_bible: Optional[str] = None,
    client: Optional[genai.Client] = None,
) -> bytes:
    """Calls `generate_reference_image_direct`, injecting `style_bible` safely across branch versions."""
    styled_prompt = _ensure_style_bible_in_prompt(prompt, style_bible)
    kwargs: Dict[str, Any] = {
        "prompt": styled_prompt,
        "reference_images_b64": reference_images_b64,
        "aspect_ratio": aspect_ratio,
        "client": client,
    }
    try:
        sig = inspect.signature(generate_reference_image_direct)
        if "style_bible" in sig.parameters and style_bible:
            kwargs["style_bible"] = style_bible
    except (TypeError, ValueError):
        pass
    return generate_reference_image_direct(**kwargs)


async def _call_optimize_shot_prompt(
    raw_prompt: str,
    feedback: Optional[str] = None,
    voice_transcript: Optional[str] = None,
    is_extend_shot: bool = False,
    is_r2v_shot: bool = False,
    duration_sec: int = 10,
    vision_profile: Optional[VisionProfileSpec] = None,
    shot_spec: Optional[StoryboardEntrySpec] = None,
    detected_issues: Optional[List[str]] = None,
    style_bible: Optional[str] = None,
    screen_direction: Optional[str] = None,
    lighting_lens_note: Optional[str] = None,
    client: Optional[genai.Client] = None,
) -> str:
    """Calls `optimize_shot_prompt_direct` and enforces Style Bible + Script Supervisor continuity."""
    continuity_notes: List[str] = []
    if style_bible and str(style_bible).strip():
        continuity_notes.append(f"LOCKED STYLE BIBLE: {style_bible.strip()}")
    if screen_direction and str(screen_direction).strip():
        continuity_notes.append(f"180-deg screen direction: {screen_direction.strip()}")
    if lighting_lens_note and str(lighting_lens_note).strip():
        continuity_notes.append(f"Lighting/lens continuity: {lighting_lens_note.strip()}")

    merged_feedback = feedback
    if continuity_notes:
        notes_str = " | ".join(continuity_notes)
        merged_feedback = f"{notes_str}. {feedback}".strip() if feedback else notes_str

    kwargs: Dict[str, Any] = {
        "raw_prompt": raw_prompt,
        "feedback": merged_feedback,
        "voice_transcript": voice_transcript,
        "is_extend_shot": is_extend_shot,
        "is_r2v_shot": is_r2v_shot,
        "duration_sec": duration_sec,
        "vision_profile": vision_profile,
        "shot_spec": shot_spec,
        "detected_issues": detected_issues,
        "client": client,
    }
    try:
        sig = inspect.signature(optimize_shot_prompt_direct)
        if "style_bible" in sig.parameters:
            kwargs["style_bible"] = style_bible
        if "screen_direction" in sig.parameters:
            kwargs["screen_direction"] = screen_direction
        if "lighting_lens_note" in sig.parameters:
            kwargs["lighting_lens_note"] = lighting_lens_note
    except (TypeError, ValueError):
        pass

    opt_prompt = await optimize_shot_prompt_direct(**kwargs)
    return _apply_director_continuity_directives(
        opt_prompt,
        style_bible=style_bible,
        screen_direction=screen_direction,
        lighting_lens_note=lighting_lens_note,
    )


async def _prepare_location_plates_async(
    specs: List[StoryboardEntrySpec],
    output_dir: str,
    aspect_ratio: str = "16:9",
    style_bible: Optional[str] = None,
    existing_plates: Optional[Dict[str, str]] = None,
    generate_all_locations: bool = False,
    client: Optional[genai.Client] = None,
) -> Dict[str, str]:
    """Generates 1 canonical Nano Banana environment plate per recurring `location_id` (2+ shots, or all on pre-prod gate)."""
    plates: Dict[str, str] = {
        k: v for k, v in (existing_plates or {}).items() if v and os.path.exists(v)
    }
    loc_counts: Dict[str, int] = {}
    loc_descriptions: Dict[str, str] = {}
    for sp in specs:
        loc = getattr(sp, "location_id", None)
        if isinstance(loc, str) and loc.strip():
            norm_loc = re.sub(r"[^a-z0-9_]+", "_", loc.strip().lower()).strip("_")
            if norm_loc:
                loc_counts[norm_loc] = loc_counts.get(norm_loc, 0) + 1
                if norm_loc not in loc_descriptions:
                    ll = getattr(sp, "lighting_lens_note", None)
                    ll_str = f" Lighting/lens look: {ll}." if ll else ""
                    loc_descriptions[norm_loc] = (
                        f"Clean cinematic location reference plate for '{norm_loc.replace('_', ' ')}': "
                        f"{sp.description}.{ll_str} Zero people or characters in frame, zero text overlays, "
                        "cohesive architecture and lighting, full edge-to-edge composition."
                    )

    min_count = 1 if generate_all_locations else 2
    for loc_id, count in loc_counts.items():
        if count < min_count:
            continue
        if loc_id in plates and os.path.exists(plates[loc_id]):
            continue
        plate_path = os.path.join(output_dir, f"location_{loc_id}.png")
        if os.path.exists(plate_path) and os.path.getsize(plate_path) > 0:
            plates[loc_id] = os.path.abspath(plate_path)
            continue
        img_bytes = await asyncio.to_thread(
            _call_generate_reference_image,
            prompt=loc_descriptions[loc_id],
            reference_images_b64=None,
            aspect_ratio=aspect_ratio,
            style_bible=style_bible,
            client=client,
        )
        Path(plate_path).write_bytes(img_bytes)
        plates[loc_id] = os.path.abspath(plate_path)
    return plates


def _build_default_edl_from_records(
    records: List[ShotRecord],
    crossfade_seconds: float = 0.08,
) -> List[Dict[str, Any]]:
    """Builds a 1:1 EDL list preserving each shot's `audio_offset_sec` for J-cut/L-cut stitching."""
    items: List[Dict[str, Any]] = []
    for idx, rec in enumerate(records):
        is_last = idx == len(records) - 1
        raw_dur = get_video_duration(rec.video_path) if (rec.video_path and os.path.exists(rec.video_path)) else 0.0
        dur = max(0.5, raw_dur if raw_dur > 0.25 else float(rec.duration_sec or 10.0))
        items.append({
            "shot_index": rec.shot_index,
            "order": idx + 1,
            "trim_start_sec": 0.0,
            "trim_end_sec": round(dur, 3),
            "raw_duration_sec": round(dur, 3),
            "transition_out": "none" if is_last else ("crossfade_80ms" if crossfade_seconds > 0.0 else "hard_cut"),
            "audio_offset_sec": 0.0 if is_last else float(getattr(rec, "audio_offset_sec", 0.0) or 0.0),
            "action": "KEEP",
        })
    return items


async def _stitch_and_master_async(
    valid_records: List[ShotRecord],
    output_dir: str,
    target_stitched: str,
    crossfade_seconds: float = 0.08,
    enable_color_match: bool = True,
    film_grain: float = 0.0,
    edl: Optional[List[Dict[str, Any]]] = None,
    enable_lyria_music: bool = False,
    music_prompt: Optional[str] = None,
    voiceover_wav_path: Optional[str] = None,
    music_wav_path: Optional[str] = None,
    dialogue_gain: float = 1.0,
    ambience_gain: float = 0.85,
    music_gain: float = 0.35,
    normalize_lufs: bool = True,
    original_intent: str = "",
) -> tuple[str, Optional[str]]:
    """Stitches kept clips (using `stitch_videos_with_edl` when available) and applies optional Lyria + 3-stem audio mix."""
    valid_clips = [r.video_path for r in valid_records if r.video_path and os.path.exists(r.video_path)]
    if not valid_clips:
        raise ValueError("No valid shot clips to stitch.")

    edl_stitch_fn = getattr(media_ops, "stitch_videos_with_edl", None)
    has_non_trivial_edl = bool(edl) or any(abs(float(getattr(r, "audio_offset_sec", 0.0) or 0.0)) > 0.01 for r in valid_records)
    use_edl_stitch = callable(edl_stitch_fn) and (
        has_non_trivial_edl or enable_color_match or float(film_grain or 0.0) > 0.0
    )

    if use_edl_stitch and callable(edl_stitch_fn):
        clip_map = {r.shot_index: r.video_path for r in valid_records if r.video_path}
        edl_items = list(edl) if edl else _build_default_edl_from_records(valid_records, crossfade_seconds)
        edl_items = [it for it in edl_items if int(it.get("shot_index", -1)) in clip_map and str(it.get("action", "KEEP")).upper() not in ("DROP", "REMOVE", "SKIP", "OMIT")]
        if edl_items:
            stitch_kwargs: Dict[str, Any] = {}
            try:
                sig = inspect.signature(edl_stitch_fn)
                if "enable_color_match" in sig.parameters:
                    stitch_kwargs["enable_color_match"] = bool(enable_color_match)
                if "film_grain" in sig.parameters:
                    stitch_kwargs["film_grain"] = float(film_grain or 0.0)
            except (TypeError, ValueError):
                pass
            stitched_path = await asyncio.to_thread(
                edl_stitch_fn,
                clip_map,
                edl_items,
                target_stitched,
                **stitch_kwargs,
            )
        else:
            stitched_path = await asyncio.to_thread(stitch_videos, valid_clips, target_stitched, crossfade_seconds)
    else:
        stitched_path = await asyncio.to_thread(stitch_videos, valid_clips, target_stitched, crossfade_seconds)

    resolved_music_wav = music_wav_path if (music_wav_path and os.path.exists(music_wav_path)) else None
    want_lyria = bool(enable_lyria_music or (music_prompt and music_prompt.strip()))
    if want_lyria and not resolved_music_wav:
        lyria_fn = getattr(omni_direct, "generate_lyria_music_wav", None)
        if callable(lyria_fn):
            m_prompt = (music_prompt or "").strip() or (
                f"Cinematic instrumental background score matching this commercial mood: {original_intent}. "
                "Clean modern production, warm acoustic and subtle synth textures, no vocals."
            )
            try:
                bgm_bytes, _bgm_meta = await asyncio.to_thread(lyria_fn, prompt=m_prompt)
                bgm_out = os.path.join(output_dir, "lyria_music.wav")
                Path(bgm_out).write_bytes(bgm_bytes)
                resolved_music_wav = os.path.abspath(bgm_out)
            except Exception as bgm_err:
                print(f"[AudioStudio Notice] Lyria music generation skipped: {bgm_err}")

    resolved_vo_wav = voiceover_wav_path if (voiceover_wav_path and os.path.exists(voiceover_wav_path)) else None
    non_default_audio = (
        abs(float(dialogue_gain) - 1.0) > 0.01
        or abs(float(ambience_gain) - 0.85) > 0.01
        or abs(float(music_gain) - 0.35) > 0.01
        or not bool(normalize_lufs)
    )
    if resolved_vo_wav or resolved_music_wav or (non_default_audio and len(valid_clips) >= 1):
        mix_fn = getattr(media_ops, "mix_soundtrack_into_video", None)
        if callable(mix_fn):
            stem_out = Path(stitched_path).with_name(f"{Path(stitched_path).stem}_mastered.mp4")
            mix_kwargs: Dict[str, Any] = {
                "voiceover_wav_path": resolved_vo_wav,
                "music_wav_path": resolved_music_wav,
            }
            try:
                sig = inspect.signature(mix_fn)
                for k, v in (
                    ("dialogue_gain", float(dialogue_gain)),
                    ("ambience_gain", float(ambience_gain)),
                    ("music_gain", float(music_gain)),
                    ("normalize_lufs", bool(normalize_lufs)),
                ):
                    if k in sig.parameters:
                        mix_kwargs[k] = v
            except (TypeError, ValueError):
                pass
            try:
                mastered_path = await asyncio.to_thread(mix_fn, stitched_path, str(stem_out), **mix_kwargs)
                if mastered_path and os.path.exists(mastered_path) and os.path.abspath(mastered_path) != os.path.abspath(stitched_path):
                    shutil.copyfile(mastered_path, stitched_path)
            except Exception as mix_err:
                print(f"[AudioStudio Notice] 3-stem soundtrack mix skipped: {mix_err}")

    return stitched_path, resolved_music_wav


async def _execute_single_shot(
    idx: int,
    spec: StoryboardEntrySpec,
    effective_mode: str,
    reference_images_b64: Optional[List[str]],
    aspect_ratio: str,
    resolution: str,
    duration: int,
    max_attempts: int,
    output_dir: str,
    prev_frame_b64: Optional[str] = None,
    prev_last_frame_b64: Optional[str] = None,
    prev_video_tail_b64: Optional[str] = None,
    prev_video_tail_sec: float = 0.0,
    vision_profile: Optional[VisionProfileSpec] = None,
    tpvg_tts_enabled: bool = False,
    tts_model: str = DirectConfig.TTS_MODEL,
    tts_voice: str = DirectConfig.DEFAULT_TTS_VOICE,
    tts_style: str = "",
    tts_language: str = "en-US",
    style_bible: Optional[str] = None,
    take_source: str = "auto",
    existing_takes: Optional[List[Dict[str, Any]]] = None,
    gen_client: Optional[genai.Client] = None,
    rater_client: Optional[genai.Client] = None,
) -> ShotRecord:
    """Executes TTS pre-synthesis (in tpvg_tts mode), Director Prompt optimization, Omni render, OpenCV guards, Take Bin, and Auto-Rater v2."""
    shot_idx = spec.scene_number
    raw_prompt = f"{spec.camera_angle} shot: {spec.description}"
    screen_direction = getattr(spec, "screen_direction", None)
    lighting_lens_note = getattr(spec, "lighting_lens_note", None)
    location_id = getattr(spec, "location_id", None)
    audio_offset_sec = float(getattr(spec, "audio_offset_sec", 0.0) or 0.0)

    clip_path = os.path.join(output_dir, f"shot_{shot_idx}.mp4")
    ff_path = os.path.join(output_dir, f"shot_{shot_idx}_first_frame.png")
    lf_path = os.path.join(output_dir, f"shot_{shot_idx}_last_frame.png")

    is_extend_shot = effective_mode == "video_extend" and idx > 0 and prev_video_tail_b64 is not None
    is_i2v_shot = effective_mode == "i2v_chaining" and idx > 0 and prev_frame_b64 is not None
    is_r2v_shot = bool(reference_images_b64 and not is_extend_shot and not is_i2v_shot)

    resolved_mode_label = "video_extend" if is_extend_shot else ("i2v_chaining" if is_i2v_shot else "reference")
    eff_duration = resolve_omni_shot_duration(
        requested_sec=spec.duration_sec,
        default_sec=duration,
        task_or_mode=resolved_mode_label,
        is_two_frame_interp=False,
    )

    eff_audio_mode = (spec.audio_mode or ("on_camera" if (spec.spoken_dialogue and spec.spoken_dialogue.strip()) else "ambient")).strip().lower()
    tts_wav_path: Optional[str] = None
    tts_dur_sec: Optional[float] = None
    tts_chunks_b64: Optional[List[str]] = None

    should_synth_tts = (
        tpvg_tts_enabled
        and bool(spec.spoken_dialogue and spec.spoken_dialogue.strip())
        and (eff_audio_mode == "off_camera_vo" or (eff_audio_mode == "on_camera" and is_r2v_shot))
    )
    if should_synth_tts:
        shot_voice = spec.tts_voice or (vision_profile.default_tts_voice if vision_profile else tts_voice) or DirectConfig.DEFAULT_TTS_VOICE
        shot_style = spec.tts_style if spec.tts_style is not None else (vision_profile.default_tts_style if vision_profile else tts_style)
        wav_bytes, tts_meta = await asyncio.to_thread(
            synthesize_tts_track_direct,
            text=spec.spoken_dialogue.strip(),
            voice_name=shot_voice,
            language_code=tts_language,
            style=shot_style,
            model_name=tts_model,
            client=rater_client,
        )
        tts_wav_path = os.path.join(output_dir, f"shot_{shot_idx}_tts.wav")
        with open(tts_wav_path, "wb") as tfp:
            tfp.write(wav_bytes)
        tts_dur_sec = float(tts_meta.get("duration_sec") or 0.0)
        if eff_audio_mode == "on_camera" and is_r2v_shot and _tpvg_audio_allowed(explicit_tpvg_mode=tpvg_tts_enabled):
            tts_chunks_b64 = split_wav_reference_chunks(wav_bytes, chunk_sec=3.0, max_chunks=5)
        print(
            f"[Shot #{shot_idx} TTS] model={tts_meta.get('model')} voice={shot_voice} "
            f"dur={tts_dur_sec:.2f}s audio_mode={eff_audio_mode} chunks={len(tts_chunks_b64 or [])}"
        )

    record = ShotRecord(
        shot_index=shot_idx,
        effective_mode=resolved_mode_label,
        duration_sec=eff_duration,
        prompt=raw_prompt,
        evaluation_criteria=spec.evaluation_criteria,
        spoken_dialogue=spec.spoken_dialogue,
        audio_mode=eff_audio_mode,
        tts_audio_path=os.path.abspath(tts_wav_path) if tts_wav_path else None,
        tts_duration_sec=tts_dur_sec,
        screen_direction=screen_direction,
        lighting_lens_note=lighting_lens_note,
        location_id=location_id,
        takes=list(existing_takes or []),
        audio_offset_sec=audio_offset_sec,
    )

    best_score: float = -1.0
    best_bytes: Optional[bytes] = None
    best_prompt: str = raw_prompt
    best_eval: Optional[Dict[str, Any]] = None
    best_take_id: Optional[str] = None
    feedback: Optional[str] = None
    detected_issues: Optional[List[str]] = None

    omni_dialogue = None if (tpvg_tts_enabled and eff_audio_mode == "off_camera_vo") else spec.spoken_dialogue
    eff_eval_criteria = spec.evaluation_criteria
    if style_bible and str(style_bible).strip():
        eff_eval_criteria = f"LOCKED STYLE BIBLE: {style_bible.strip()}\n{eff_eval_criteria}".strip()

    def _record_take(attempt_num: int, take_bytes: bytes, take_prompt: str, take_score: float) -> str:
        next_n = len(record.takes) + 1
        t_id = f"take_{next_n}"
        t_path = os.path.join(output_dir, f"shot_{shot_idx}_take_{next_n}.mp4")
        with open(t_path, "wb") as tfp:
            tfp.write(take_bytes)
        record.takes.append({
            "take_id": t_id,
            "attempt": attempt_num,
            "video_path": os.path.abspath(t_path),
            "quality_score": round(float(take_score), 3),
            "prompt": take_prompt,
            "resolution": resolution,
            "source": take_source,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        return t_id

    for attempt in range(max(1, max_attempts)):
        record.attempts_used = attempt + 1
        opt_prompt = await _call_optimize_shot_prompt(
            raw_prompt=raw_prompt,
            feedback=feedback,
            voice_transcript=omni_dialogue,
            is_extend_shot=is_extend_shot,
            is_r2v_shot=is_r2v_shot,
            duration_sec=eff_duration,
            vision_profile=vision_profile,
            shot_spec=spec,
            detected_issues=detected_issues,
            style_bible=style_bible,
            screen_direction=screen_direction,
            lighting_lens_note=lighting_lens_note,
            client=rater_client,
        )

        shot_refs = reference_images_b64 if is_r2v_shot else None
        shot_task = (
            "extend"
            if is_extend_shot
            else ("image_to_video" if is_i2v_shot else ("reference_to_video" if shot_refs else None))
        )
        shot_in_img = prev_frame_b64 if is_i2v_shot else None
        shot_in_vid = prev_video_tail_b64 if is_extend_shot else None
        tpvg_ok_now = _tpvg_audio_allowed(explicit_tpvg_mode=tpvg_tts_enabled)
        shot_aud_refs = tts_chunks_b64 if (is_r2v_shot and tts_chunks_b64 and tpvg_ok_now) else None

        print(
            f"[Shot #{shot_idx} | Attempt {attempt + 1}/{max_attempts}] "
            f"mode={record.effective_mode} task={shot_task or 't2v'} dur={eff_duration}s res={resolution}"
            + (f" tpvg_audio_chunks={len(shot_aud_refs)}" if shot_aud_refs else "")
        )

        t_ren0 = time.monotonic()
        video_bytes = await asyncio.to_thread(
            generate_omni_clip_direct,
            prompt=opt_prompt,
            input_image_b64=shot_in_img,
            input_video_b64=shot_in_vid,
            task=shot_task,
            reference_images_b64=shot_refs,
            reference_audio_b64=shot_aud_refs,
            voice_transcript=omni_dialogue,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            duration=eff_duration,
            client=gen_client,
        )

        if is_extend_shot and prev_video_tail_sec > 0:
            video_bytes = await asyncio.to_thread(
                trim_video_prefix,
                video_bytes,
                prev_video_tail_sec,
                float(eff_duration),
                prev_last_frame_b64,
            )
        attempt_render_sec = time.monotonic() - t_ren0
        record.render_sec = round(record.render_sec + attempt_render_sec, 2)

        with open(clip_path, "wb") as fp:
            fp.write(video_bytes)

        if tpvg_tts_enabled and eff_audio_mode == "off_camera_vo" and tts_wav_path and os.path.exists(tts_wav_path):
            await asyncio.to_thread(mix_voiceover_onto_video, clip_path, tts_wav_path, clip_path)
            with open(clip_path, "rb") as fp:
                video_bytes = fp.read()

        det_signals: Dict[str, Any] = {}
        if is_r2v_shot and reference_images_b64:
            locked_to_ref, r2v_f0_mae = await asyncio.to_thread(
                detect_r2v_first_frame_lock, reference_images_b64[0], clip_path, 12.0
            )
            det_signals["r2v_f0_mae"] = r2v_f0_mae
            det_signals["locked_to_ref"] = locked_to_ref
            if locked_to_ref:
                take_id = _record_take(attempt + 1, video_bytes, opt_prompt, 0.35)
                if 0.35 > best_score:
                    best_score = 0.35
                    best_bytes = video_bytes
                    best_prompt = opt_prompt
                    best_take_id = take_id
                if attempt < max_attempts - 1:
                    detected_issues = ["r2v_white_backdrop_echo"]
                    feedback = (
                        f"Frame 0 echoed the #FFFFFF studio reference image (MAE={r2v_f0_mae:.2f}). "
                        "Open immediately inside the full target environment—never show a white backdrop."
                    )
                    continue

        boundary_ref_b64 = prev_frame_b64 if is_i2v_shot else prev_last_frame_b64
        if (is_extend_shot or is_i2v_shot) and boundary_ref_b64:
            has_jump_cut, seam_mae, peak_mae = await asyncio.to_thread(
                detect_seam_jump_cut, boundary_ref_b64, clip_path, 28.0, 5
            )
            det_signals["seam_mae"] = seam_mae
            det_signals["peak_early_mae"] = peak_mae
            det_signals["has_jump_cut"] = has_jump_cut
            if is_extend_shot and has_jump_cut:
                take_id = _record_take(attempt + 1, video_bytes, opt_prompt, 0.40)
                if 0.40 > best_score:
                    best_score = 0.40
                    best_bytes = video_bytes
                    best_prompt = opt_prompt
                    best_take_id = take_id
                if attempt < max_attempts - 1:
                    detected_issues = ["seam_jump_or_momentum_stall"]
                    feedback = (
                        f"Hard jump-cut detected at extension boundary (peak MAE={peak_mae:.1f}). "
                        "Continue seamlessly from the exact ending frame and room in one unbroken camera shot."
                    )
                    continue

        t_avu0 = time.monotonic()
        eval_res = await evaluate_clip_quality_direct(
            shot_index=shot_idx,
            prompt=opt_prompt,
            video_path=clip_path,
            evaluation_criteria=eff_eval_criteria,
            spoken_dialogue=spec.spoken_dialogue,
            reference_images_b64=reference_images_b64,
            prev_last_frame_b64=boundary_ref_b64,
            deterministic_signals=det_signals,
            is_r2v_shot=is_r2v_shot,
            is_extend_shot=is_extend_shot,
            fails_if=spec.fails_if,
            audio_mode=eff_audio_mode,
            client=rater_client,
        )
        attempt_avu_sec = time.monotonic() - t_avu0
        record.avu_sec = round(record.avu_sec + attempt_avu_sec, 2)
        score = float(eval_res.get("score", 0.0))
        take_id = _record_take(attempt + 1, video_bytes, opt_prompt, score)
        avu_toks = (eval_res.get("deterministic_telemetry") or {}).get("avu_tool_use_tokens")
        print(
            f"  -> Score={score:.2f} ({eval_res.get('verdict')}) | "
            f"WER={eval_res.get('transcript_wer')} | AVU_tokens={avu_toks} | "
            f"render={attempt_render_sec:.1f}s avu={attempt_avu_sec:.1f}s | take={take_id}"
        )

        if score > best_score:
            best_score = score
            best_bytes = video_bytes
            best_prompt = opt_prompt
            best_eval = eval_res
            best_take_id = take_id

        if score >= 0.8 or attempt == max_attempts - 1:
            break
        detected_issues = list(eval_res.get("detected_genmedia_issues") or [])
        feedback = eval_res.get("feedback", "Improve subject continuity and single-take smoothness.")

    if best_bytes is not None:
        with open(clip_path, "wb") as fp:
            fp.write(best_bytes)
        await asyncio.to_thread(extract_first_frame, clip_path, ff_path)
        await asyncio.to_thread(extract_last_frame, clip_path, lf_path)
        record.video_path = os.path.abspath(clip_path)
        record.first_frame_path = os.path.abspath(ff_path)
        record.last_frame_path = os.path.abspath(lf_path)
        record.prompt = best_prompt
        record.quality_score = round(best_score, 3)
        record.verdict = (best_eval or {}).get("verdict", "PASSED" if best_score >= 0.8 else "COMPLETED_BEST_OF_K")
        record.detected_genmedia_issues = list((best_eval or {}).get("detected_genmedia_issues") or [])
        record.evaluation_report = best_eval
        record.active_take_id = best_take_id

    return record


async def _upscale_manifest_shots_async(
    manifest: WorkflowManifest,
    source_resolution: str,
    target_resolution: str,
    max_parallel_upscales: int = 3,
    crossfade_seconds: float = 0.08,
    upscale_sem: Optional[asyncio.Semaphore] = None,
    gen_client: Optional[genai.Client] = None,
) -> WorkflowManifest:
    """Concurrently upscales winning shots in `manifest` via standalone `task='upscale'` and re-stitches the scene."""
    src_res, tgt_res = validate_upscale_transition(source_resolution, target_resolution)
    active_gen_client = gen_client or get_direct_genai_client(timeout_ms=DirectConfig.VIDEO_GEN_TIMEOUT_MS)
    sem = upscale_sem or asyncio.Semaphore(max(1, max_parallel_upscales))
    t_up0 = time.monotonic()

    _res_heights = {"360p": 360, "720p": 720, "1080p": 1080, "4k": 2160}
    target_height = _res_heights.get(tgt_res, 0)

    async def _upscale_one(rec: ShotRecord) -> None:
        if not rec.video_path or not os.path.exists(rec.video_path):
            return
        draft_archive = os.path.join(manifest.output_dir, f"shot_{rec.shot_index}_draft_{src_res}.mp4")
        if os.path.exists(draft_archive) and os.path.getsize(draft_archive) > 10_000:
            cur_height = await asyncio.to_thread(get_video_height, rec.video_path)
            if cur_height == 0 or cur_height >= target_height:
                rec.draft_video_path = os.path.abspath(draft_archive)
                print(f"[Upscale Shot #{rec.shot_index}] Reusing already-upscaled {rec.video_path} (draft={draft_archive})")
                return

        shutil.copyfile(rec.video_path, draft_archive)
        rec.draft_video_path = os.path.abspath(draft_archive)
        async with sem:
            with open(draft_archive, "rb") as fp:
                draft_bytes = fp.read()
            print(f"[Upscale Shot #{rec.shot_index}] Promoting {src_res} -> {tgt_res} via task='upscale'...")
            up_bytes, telemetry = await asyncio.to_thread(
                upscale_omni_clip_direct,
                draft_bytes,
                tgt_res,
                src_res,
                None,
                True,
                active_gen_client,
            )
            next_n = len(rec.takes) + 1
            conform_take_id = f"take_{next_n}"
            conform_take_path = os.path.join(manifest.output_dir, f"shot_{rec.shot_index}_take_{next_n}.mp4")
            with open(conform_take_path, "wb") as tfp:
                tfp.write(up_bytes)
            with open(rec.video_path, "wb") as fp:
                fp.write(up_bytes)
            rec.takes.append({
                "take_id": conform_take_id,
                "attempt": next_n,
                "video_path": os.path.abspath(conform_take_path),
                "quality_score": rec.quality_score,
                "prompt": rec.prompt,
                "resolution": tgt_res,
                "source": "conform",
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
            rec.active_take_id = conform_take_id
            if rec.first_frame_path:
                await asyncio.to_thread(extract_first_frame, rec.video_path, rec.first_frame_path)
            if rec.last_frame_path:
                await asyncio.to_thread(extract_last_frame, rec.video_path, rec.last_frame_path)
            rec.upscale_sec = float(telemetry.get("upscale_sec", 0.0))
            rec.upscale_telemetry = telemetry
            print(
                f"  -> [Upscale Shot #{rec.shot_index} Done] {src_res}->{tgt_res} in {rec.upscale_sec:.2f}s "
                f"(in_tok={telemetry.get('total_input_tokens')}, out_tok={telemetry.get('total_output_tokens')})"
            )

    await asyncio.gather(*(_upscale_one(r) for r in manifest.shots))
    manifest.upscale_sec = round(manifest.upscale_sec + (time.monotonic() - t_up0), 2)
    manifest.resolution = tgt_res
    manifest.draft_mode = True
    manifest.draft_resolution = src_res

    valid_records = [r for r in manifest.shots if r.video_path and os.path.exists(r.video_path)]
    if valid_records:
        nominal_sec = sum(int(r.duration_sec or manifest.duration_per_shot_sec) for r in valid_records)
        stitched_name = f"output_stitched_{nominal_sec}s.mp4"
        target_stitched = manifest.stitched_video_path or os.path.join(manifest.output_dir, stitched_name)
        t_st0 = time.monotonic()
        stitched_path, music_wav_p = await _stitch_and_master_async(
            valid_records=valid_records,
            output_dir=manifest.output_dir,
            target_stitched=target_stitched,
            crossfade_seconds=crossfade_seconds,
            enable_color_match=manifest.enable_color_match,
            film_grain=manifest.film_grain,
            edl=manifest.edl or None,
            enable_lyria_music=manifest.enable_lyria_music,
            music_prompt=manifest.music_prompt,
            voiceover_wav_path=manifest.voiceover_wav_path,
            music_wav_path=manifest.music_wav_path,
            dialogue_gain=manifest.dialogue_gain,
            ambience_gain=manifest.ambience_gain,
            music_gain=manifest.music_gain,
            normalize_lufs=manifest.normalize_lufs,
            original_intent=manifest.original_intent,
        )
        manifest.stitch_and_seam_audit_sec = round(
            manifest.stitch_and_seam_audit_sec + (time.monotonic() - t_st0), 2
        )
        manifest.stitched_video_path = stitched_path
        manifest.stitched_duration_sec = round(get_video_duration(stitched_path), 2)
        if music_wav_p:
            manifest.music_wav_path = music_wav_p

    manifest_path = os.path.join(manifest.output_dir, "run_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as fp:
        fp.write(manifest.model_dump_json(indent=2))
    return manifest


async def run_standalone_pipeline_async(
    prompt: str,
    output_dir: str,
    mode: str = "video_extend",
    num_shots: int = 3,
    duration: int = 10,
    aspect_ratio: str = "16:9",
    resolution: str = "720p",
    reference_paths: Optional[List[str]] = None,
    voice_transcript: Optional[str] = None,
    storyboard_specs: Optional[List[StoryboardEntrySpec]] = None,
    vision_profile: Optional[VisionProfileSpec] = None,
    tts_model: str = DirectConfig.TTS_MODEL,
    tts_voice: str = DirectConfig.DEFAULT_TTS_VOICE,
    tts_style: str = "",
    tts_language: str = "en-US",
    quality_threshold: float = 0.80,
    auto_approve: bool = True,
    max_attempts: int = 3,
    max_parallel: int = DirectConfig.MAX_PARALLEL_SHOTS,
    crossfade_seconds: Optional[float] = None,
    draft_mode: bool = False,
    draft_resolution: str = "360p",
    max_parallel_upscales: int = 3,
    resume: bool = False,
    style_bible: Optional[str] = None,
    pause_after_preprod: bool = False,
    enable_color_match: bool = True,
    film_grain: float = 0.0,
    enable_lyria_music: bool = False,
    music_prompt: Optional[str] = None,
    dialogue_gain: float = 1.0,
    ambience_gain: float = 0.85,
    music_gain: float = 0.35,
    normalize_lufs: bool = True,
    existing_location_plates: Optional[Dict[str, str]] = None,
    existing_takes_by_shot: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    gen_client: Optional[genai.Client] = None,
    rater_client: Optional[genai.Client] = None,
    _defer_upscale: bool = False,
) -> WorkflowManifest:
    """Runs the complete ADK-free multi-shot generation, rating, optional standalone upscaling, and stitching pipeline locally."""
    t0 = time.monotonic()
    abs_out_dir = os.path.abspath(output_dir)
    os.makedirs(abs_out_dir, exist_ok=True)
    tpvg_tts_enabled = str(mode or "").strip().lower() == "tpvg_tts"
    resolved_tts_model = normalize_tts_model_name(tts_model) if tpvg_tts_enabled else None

    tgt_res = str(resolution or "720p").strip().lower()
    drf_res = str(draft_resolution or "360p").strip().lower()
    active_draft = bool(draft_mode and drf_res != tgt_res)
    if active_draft:
        validate_upscale_transition(drf_res, tgt_res)
    render_res = drf_res if active_draft else tgt_res

    active_gen_client = gen_client or get_direct_genai_client(timeout_ms=DirectConfig.VIDEO_GEN_TIMEOUT_MS)
    active_rater_client = rater_client or get_direct_genai_client(timeout_ms=DirectConfig.RATER_TIMEOUT_MS)

    reference_b64s: Optional[List[str]] = None
    saved_anchor_path: Optional[str] = None
    if reference_paths:
        reference_b64s = [encode_image_file_b64(p) for p in reference_paths]
        saved_anchor_path = os.path.join(abs_out_dir, "reference_anchor.png")
        if os.path.abspath(reference_paths[0]) != os.path.abspath(saved_anchor_path):
            shutil.copyfile(reference_paths[0], saved_anchor_path)

    resolved_style_bible: Optional[str] = (
        style_bible.strip()
        if (style_bible and style_bible.strip())
        else (vision_profile.style_anchor.strip() if (vision_profile and vision_profile.style_anchor) else None)
    )

    if storyboard_specs:
        specs: List[ShotSpec] = [ShotSpec.model_validate(s) for s in storyboard_specs]
        num_shots = len(specs)
    else:
        if pause_after_preprod and not resolved_style_bible:
            try:
                plan = await generate_vision_and_plan_direct(
                    intent=prompt,
                    num_shots=num_shots,
                    mode=mode,
                    aspect_ratio=aspect_ratio,
                    voice_transcript=voice_transcript,
                    default_duration_sec=duration,
                    tts_voice=tts_voice,
                    tts_style=tts_style,
                    client=active_rater_client,
                )
                vision_profile = vision_profile or plan.vision_profile
                resolved_style_bible = resolved_style_bible or plan.vision_profile.style_anchor
                specs = [ShotSpec.model_validate(s) for s in plan.shots]
            except Exception:
                raw_specs = await generate_storyboard_direct(
                    intent=prompt,
                    num_shots=num_shots,
                    mode=mode,
                    voice_transcript=voice_transcript,
                    default_duration_sec=duration,
                    client=active_rater_client,
                )
                specs = [ShotSpec.model_validate(s) for s in raw_specs]
        else:
            raw_specs = await generate_storyboard_direct(
                intent=prompt,
                num_shots=num_shots,
                mode=mode,
                voice_transcript=voice_transcript,
                default_duration_sec=duration,
                client=active_rater_client,
            )
            specs = [ShotSpec.model_validate(s) for s in raw_specs]

    if voice_transcript and all(not s.spoken_dialogue for s in specs):
        seg_lines = _segment_voiceover(voice_transcript, len(specs))
        for s, line in zip(specs, seg_lines):
            s.spoken_dialogue = line

    location_plates = await _prepare_location_plates_async(
        specs=specs,
        output_dir=abs_out_dir,
        aspect_ratio=aspect_ratio,
        style_bible=resolved_style_bible,
        existing_plates=existing_location_plates,
        generate_all_locations=pause_after_preprod,
        client=active_rater_client,
    )

    effective_modes = [
        _resolve_effective_shot_mode(mode, s.mode_override, i, bool(reference_b64s or location_plates))
        for i, s in enumerate(specs)
    ]

    if pause_after_preprod:
        pending_records = [
            ShotRecord(
                shot_index=s.scene_number,
                effective_mode=effective_modes[i],
                duration_sec=resolve_omni_shot_duration(
                    requested_sec=s.duration_sec,
                    default_sec=duration,
                    task_or_mode=effective_modes[i],
                    is_two_frame_interp=False,
                ),
                prompt=_apply_director_continuity_directives(
                    f"{s.camera_angle} shot: {s.description}",
                    style_bible=resolved_style_bible,
                    screen_direction=s.screen_direction,
                    lighting_lens_note=s.lighting_lens_note,
                ),
                evaluation_criteria=s.evaluation_criteria,
                spoken_dialogue=s.spoken_dialogue,
                audio_mode=s.audio_mode,
                screen_direction=s.screen_direction,
                lighting_lens_note=s.lighting_lens_note,
                location_id=s.location_id,
                audio_offset_sec=s.audio_offset_sec,
                verdict="AWAITING_APPROVAL",
            )
            for i, s in enumerate(specs)
        ]
        gate_manifest = WorkflowManifest(
            created_at_utc=datetime.now(timezone.utc).isoformat(),
            original_intent=prompt,
            mode=mode,
            num_shots=len(specs),
            status="awaiting_approval",
            style_bible=resolved_style_bible,
            duration_per_shot_sec=duration,
            aspect_ratio=aspect_ratio,
            resolution=tgt_res,
            draft_mode=active_draft,
            draft_resolution=drf_res if active_draft else None,
            elapsed_sec=round(time.monotonic() - t0, 2),
            output_dir=abs_out_dir,
            reference_anchor_path=saved_anchor_path,
            location_plates=location_plates,
            storyboard_specs=[s.model_dump() for s in specs],
            enable_color_match=enable_color_match,
            film_grain=film_grain,
            enable_lyria_music=bool(enable_lyria_music or (music_prompt and music_prompt.strip())),
            music_prompt=music_prompt,
            dialogue_gain=dialogue_gain,
            ambience_gain=ambience_gain,
            music_gain=music_gain,
            normalize_lufs=normalize_lufs,
            tts_model=resolved_tts_model,
            tts_voice=tts_voice if tpvg_tts_enabled else None,
            shots=pending_records,
        )
        manifest_path = os.path.join(abs_out_dir, "run_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as fp:
            fp.write(gate_manifest.model_dump_json(indent=2))
        print(f"[Pre-Prod Greenlight Gate] status=awaiting_approval | Manifest: {manifest_path}")
        return gate_manifest

    def _shot_refs_for(sp: ShotSpec) -> Optional[List[str]]:
        refs: List[str] = list(reference_b64s or [])
        loc = getattr(sp, "location_id", None)
        if loc:
            norm_loc = re.sub(r"[^a-z0-9_]+", "_", str(loc).strip().lower()).strip("_")
            plate_p = location_plates.get(norm_loc)
            if plate_p and os.path.exists(plate_p):
                plate_b64 = encode_image_file_b64(plate_p)
                if plate_b64 not in refs:
                    refs.append(plate_b64)
        return refs[:6] if refs else None

    can_parallel = all(m == "reference" for m in effective_modes) and len(specs) > 1 and not tpvg_tts_enabled

    async def _resume_existing_shot(
        i: int,
        sp: ShotSpec,
        eff_m: str,
        existing_clip: str,
        prev_last_frame: Optional[str] = None,
    ) -> ShotRecord:
        ff_p = os.path.join(abs_out_dir, f"shot_{i + 1}_first_frame.png")
        lf_p = os.path.join(abs_out_dir, f"shot_{i + 1}_last_frame.png")
        if not os.path.exists(ff_p):
            await asyncio.to_thread(extract_first_frame, existing_clip, ff_p)
        if not os.path.exists(lf_p):
            await asyncio.to_thread(extract_last_frame, existing_clip, lf_p)
        shot_refs = _shot_refs_for(sp)
        t_av = time.monotonic()
        eval_res = await evaluate_clip_quality_direct(
            shot_index=i + 1,
            prompt=sp.description,
            video_path=existing_clip,
            evaluation_criteria=sp.evaluation_criteria,
            spoken_dialogue=sp.spoken_dialogue,
            reference_images_b64=shot_refs,
            prev_last_frame_b64=prev_last_frame if i > 0 else None,
            is_r2v_shot=(eff_m == "reference"),
            is_extend_shot=(eff_m == "video_extend"),
            fails_if=sp.fails_if,
            audio_mode=sp.audio_mode,
            client=active_rater_client,
        )
        avu_dt = round(time.monotonic() - t_av, 2)
        sc_val = round(float(eval_res.get("score", 0.0)), 3)
        resumed_dur = resolve_omni_shot_duration(
            requested_sec=sp.duration_sec,
            default_sec=duration,
            task_or_mode=eff_m,
            is_two_frame_interp=False,
        )
        print(f"[Resume Shot #{i + 1}] Reusing saved {existing_clip} -> Score={sc_val:.2f}")
        prior_takes = list((existing_takes_by_shot or {}).get(sp.scene_number) or [])
        return ShotRecord(
            shot_index=i + 1,
            effective_mode=eff_m,
            duration_sec=resumed_dur,
            prompt=sp.description,
            evaluation_criteria=sp.evaluation_criteria,
            spoken_dialogue=sp.spoken_dialogue,
            audio_mode=sp.audio_mode,
            screen_direction=sp.screen_direction,
            lighting_lens_note=sp.lighting_lens_note,
            location_id=sp.location_id,
            takes=prior_takes,
            active_take_id=prior_takes[-1]["take_id"] if prior_takes else None,
            audio_offset_sec=sp.audio_offset_sec,
            attempts_used=1,
            quality_score=sc_val,
            verdict=eval_res.get("verdict", "PASSED" if sc_val >= 0.8 else "COMPLETED_BEST_OF_K"),
            detected_genmedia_issues=list(eval_res.get("detected_genmedia_issues") or []),
            video_path=os.path.abspath(existing_clip),
            first_frame_path=os.path.abspath(ff_p),
            last_frame_path=os.path.abspath(lf_p),
            avu_sec=avu_dt,
            evaluation_report=eval_res,
        )

    t_draft0 = time.monotonic()
    shot_records: List[ShotRecord] = []
    if can_parallel:
        sem = asyncio.Semaphore(max(1, max_parallel))

        async def _worker(i: int, sp: ShotSpec) -> ShotRecord:
            async with sem:
                existing_clip = os.path.join(abs_out_dir, f"shot_{i + 1}.mp4")
                if resume and os.path.exists(existing_clip) and os.path.getsize(existing_clip) > 50_000:
                    return await _resume_existing_shot(i, sp, "reference", existing_clip)
                return await _execute_single_shot(
                    idx=i,
                    spec=sp,
                    effective_mode="reference",
                    reference_images_b64=_shot_refs_for(sp),
                    aspect_ratio=aspect_ratio,
                    resolution=render_res,
                    duration=duration,
                    max_attempts=max_attempts,
                    output_dir=abs_out_dir,
                    vision_profile=vision_profile,
                    tpvg_tts_enabled=tpvg_tts_enabled,
                    tts_model=tts_model,
                    tts_voice=tts_voice,
                    tts_style=tts_style,
                    tts_language=tts_language,
                    style_bible=resolved_style_bible,
                    existing_takes=(existing_takes_by_shot or {}).get(sp.scene_number),
                    gen_client=active_gen_client,
                    rater_client=active_rater_client,
                )

        shot_records = list(await asyncio.gather(*(_worker(i, s) for i, s in enumerate(specs))))
    else:
        prev_frame_b64: Optional[str] = None
        prev_last_frame_b64: Optional[str] = None
        prev_tail_b64: Optional[str] = None
        prev_tail_sec: float = 0.0

        for i, sp in enumerate(specs):
            eff_m = effective_modes[i]
            existing_clip = os.path.join(abs_out_dir, f"shot_{i + 1}.mp4")
            if resume and os.path.exists(existing_clip) and os.path.getsize(existing_clip) > 50_000:
                rec = await _resume_existing_shot(i, sp, eff_m, existing_clip, prev_last_frame_b64)
            else:
                rec = await _execute_single_shot(
                    idx=i,
                    spec=sp,
                    effective_mode=eff_m,
                    reference_images_b64=_shot_refs_for(sp),
                    aspect_ratio=aspect_ratio,
                    resolution=render_res,
                    duration=duration,
                    max_attempts=max_attempts,
                    output_dir=abs_out_dir,
                    prev_frame_b64=prev_frame_b64 if eff_m == "i2v_chaining" else None,
                    prev_last_frame_b64=prev_last_frame_b64,
                    prev_video_tail_b64=prev_tail_b64 if eff_m == "video_extend" else None,
                    prev_video_tail_sec=prev_tail_sec if eff_m == "video_extend" else 0.0,
                    vision_profile=vision_profile,
                    tpvg_tts_enabled=tpvg_tts_enabled,
                    tts_model=tts_model,
                    tts_voice=tts_voice,
                    tts_style=tts_style,
                    tts_language=tts_language,
                    style_bible=resolved_style_bible,
                    existing_takes=(existing_takes_by_shot or {}).get(sp.scene_number),
                    gen_client=active_gen_client,
                    rater_client=active_rater_client,
                )
            shot_records.append(rec)
            if rec.video_path and os.path.exists(rec.video_path):
                if rec.last_frame_path and os.path.exists(rec.last_frame_path):
                    prev_last_frame_b64 = encode_image_file_b64(rec.last_frame_path)
                    prev_frame_b64 = prev_last_frame_b64
                next_m = effective_modes[i + 1] if (i + 1) < len(effective_modes) else None
                if eff_m == "video_extend" or next_m == "video_extend":
                    prev_tail_b64, prev_tail_sec = await asyncio.to_thread(
                        extract_video_tail,
                        rec.video_path,
                        DirectConfig.VIDEO_EXTEND_INPUT_SECONDS,
                        False,
                    )

    draft_and_avu_sec = round(time.monotonic() - t_draft0, 2)
    resolved_xfade = (
        crossfade_seconds
        if crossfade_seconds is not None
        else (0.0 if all(m == "reference" for m in effective_modes) else 0.08)
    )
    want_lyria = bool(enable_lyria_music or (music_prompt and music_prompt.strip()))

    manifest = WorkflowManifest(
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        original_intent=prompt,
        mode=mode,
        num_shots=len(specs),
        status="completed",
        style_bible=resolved_style_bible,
        duration_per_shot_sec=duration,
        aspect_ratio=aspect_ratio,
        resolution=render_res,
        draft_mode=active_draft,
        draft_resolution=drf_res if active_draft else None,
        draft_and_avu_sec=draft_and_avu_sec,
        output_dir=abs_out_dir,
        reference_anchor_path=saved_anchor_path,
        location_plates=location_plates,
        storyboard_specs=[s.model_dump() for s in specs],
        edl=_build_default_edl_from_records(shot_records, resolved_xfade),
        enable_color_match=enable_color_match,
        film_grain=film_grain,
        enable_lyria_music=want_lyria,
        music_prompt=music_prompt,
        dialogue_gain=dialogue_gain,
        ambience_gain=ambience_gain,
        music_gain=music_gain,
        normalize_lufs=normalize_lufs,
        shots=shot_records,
    )

    if active_draft and not _defer_upscale:
        manifest = await _upscale_manifest_shots_async(
            manifest=manifest,
            source_resolution=drf_res,
            target_resolution=tgt_res,
            max_parallel_upscales=max_parallel_upscales,
            crossfade_seconds=resolved_xfade,
            gen_client=active_gen_client,
        )
        valid_records = [r for r in manifest.shots if r.video_path and os.path.exists(r.video_path)]
        valid_clips = [r.video_path for r in valid_records if r.video_path]
        if len(valid_clips) >= 2 and manifest.stitched_video_path:
            t_sm0 = time.monotonic()
            manifest.master_seam_report = await evaluate_stitched_master_direct(
                stitched_video_path=manifest.stitched_video_path,
                num_shots=len(valid_clips),
                shot_duration_sec=float(duration),
                original_intent=prompt,
                voice_transcript=voice_transcript,
                reference_images_b64=reference_b64s,
                shot_durations_sec=[float(r.duration_sec or duration) for r in valid_records],
                crossfade_sec=resolved_xfade,
                client=active_rater_client,
            )
            manifest.stitch_and_seam_audit_sec = round(
                manifest.stitch_and_seam_audit_sec + (time.monotonic() - t_sm0), 2
            )
    else:
        valid_records = [r for r in manifest.shots if r.video_path and os.path.exists(r.video_path)]
        valid_clips = [r.video_path for r in valid_records if r.video_path]
        if valid_clips:
            nominal_sec = sum(int(r.duration_sec or duration) for r in valid_records)
            stitched_name = f"output_stitched_{nominal_sec}s.mp4"
            target_stitched = os.path.join(abs_out_dir, stitched_name)
            t_st0 = time.monotonic()
            stitched_path, music_wav_p = await _stitch_and_master_async(
                valid_records=valid_records,
                output_dir=abs_out_dir,
                target_stitched=target_stitched,
                crossfade_seconds=resolved_xfade,
                enable_color_match=enable_color_match,
                film_grain=film_grain,
                edl=manifest.edl,
                enable_lyria_music=want_lyria,
                music_prompt=music_prompt,
                dialogue_gain=dialogue_gain,
                ambience_gain=ambience_gain,
                music_gain=music_gain,
                normalize_lufs=normalize_lufs,
                original_intent=prompt,
            )
            if music_wav_p:
                manifest.music_wav_path = music_wav_p
            stitched_dur = round(get_video_duration(stitched_path), 2)
            master_report: Optional[Dict[str, Any]] = None
            if len(valid_clips) >= 2:
                master_report = await evaluate_stitched_master_direct(
                    stitched_video_path=stitched_path,
                    num_shots=len(valid_clips),
                    shot_duration_sec=float(duration),
                    original_intent=prompt,
                    voice_transcript=voice_transcript,
                    reference_images_b64=reference_b64s,
                    shot_durations_sec=[float(r.duration_sec or duration) for r in valid_records],
                    crossfade_sec=resolved_xfade,
                    client=active_rater_client,
                )
            manifest.stitch_and_seam_audit_sec = round(time.monotonic() - t_st0, 2)
            manifest.stitched_video_path = stitched_path
            manifest.stitched_duration_sec = stitched_dur
            manifest.master_seam_report = master_report

    manifest.tts_model = resolved_tts_model
    manifest.tts_voice = tts_voice if tpvg_tts_enabled else None

    if valid_clips:
        qa_items = [
            {
                "path": r.video_path,
                "label": f"Shot {r.shot_index} ({r.effective_mode})",
                "score": r.quality_score,
                "status": "PASSED" if (r.quality_score or 0.0) >= quality_threshold else "ESCALATED",
            }
            for r in manifest.shots
            if r.video_path and os.path.exists(r.video_path)
        ]
        if qa_items:
            qa_sheet_path = os.path.join(abs_out_dir, "qa_contact_sheet.png")
            await asyncio.to_thread(build_contact_sheet, qa_items, qa_sheet_path, 3)
            manifest.qa_contact_sheet_path = qa_sheet_path

    if not _defer_upscale and not auto_approve:
        unresolved = [
            {
                "shot_index": r.shot_index,
                "score": r.quality_score,
                "verdict": r.verdict,
                "detected_genmedia_issues": r.detected_genmedia_issues,
                "feedback": (r.evaluation_report or {}).get("feedback", ""),
                "video_path": r.video_path,
            }
            for r in manifest.shots
            if float(r.quality_score or 0.0) < quality_threshold
        ]
        master_score = (manifest.master_seam_report or {}).get("score")
        if unresolved or (master_score is not None and float(master_score) < 0.75):
            esc_path = os.path.join(abs_out_dir, "escalation_report.json")
            esc_payload = {
                "status": "human_review_required",
                "quality_threshold": quality_threshold,
                "unresolved_shots": unresolved,
                "master_seam_score": master_score,
                "qa_contact_sheet_path": manifest.qa_contact_sheet_path,
                "stitched_video_path": manifest.stitched_video_path,
            }
            Path(esc_path).write_text(json.dumps(esc_payload, indent=2), encoding="utf-8")
            manifest.escalation_report_path = esc_path
            manifest.human_review_required = True
            manifest.status = "human_review_required"

    manifest.elapsed_sec = round(time.monotonic() - t0, 2)
    manifest_path = os.path.join(abs_out_dir, "run_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as fp:
        fp.write(manifest.model_dump_json(indent=2))

    print(
        f"[Completed] Stitched Master: {manifest.stitched_video_path} "
        f"({manifest.stitched_duration_sec}s, res={manifest.resolution}) | Manifest: {manifest_path}"
    )
    return manifest


def _select_shots_for_interpolation_repair(
    manifest: WorkflowManifest,
    quality_threshold: float = 0.80,
) -> List[tuple]:
    """Identifies 0-based shot indices requiring `<FIRST_FRAME>+<LAST_FRAME>` interpolation repair."""
    flagged: Dict[int, str] = {}
    for k, rec in enumerate(manifest.shots):
        score = float(rec.quality_score if rec.quality_score is not None else 0.0)
        if score < quality_threshold or not rec.video_path or not os.path.exists(rec.video_path):
            flagged[k] = f"shot_score={score:.2f} < {quality_threshold:.2f}"

    seam_rep = manifest.master_seam_report or {}
    for obs in seam_rep.get("seam_observations") or []:
        c_score = float(obs.get("continuity_score", 1.0))
        seam_idx = int(obs.get("seam_index", 0))  # 1-based: seam_idx=1 is Shot 1 -> Shot 2
        if c_score < 0.70 and 1 <= seam_idx < len(manifest.shots):
            target_k = seam_idx  # Prefer re-bridging the downstream shot (e.g. Shot 2 at k=1)
            cur_s = float(manifest.shots[target_k].quality_score or 0.0)
            if target_k not in flagged and cur_s < 0.86:
                flagged[target_k] = (
                    f"seam_{seam_idx}_to_{seam_idx + 1}_continuity={c_score:.2f} "
                    f"({obs.get('notes', 'rough seam')})"
                )

    return sorted(flagged.items(), key=lambda item: item[0])


def _build_default_boundary_keyframe_prompt(
    shot_spec: StoryboardEntrySpec,
    position: str = "opening",
    num_refs: int = 0,
    aspect_ratio: str = "16:9",
) -> str:
    """Builds a domain-neutral Shot-1 opening or Shot-N closing keyframe synthesis prompt."""
    pos_label = "opening film still" if position == "opening" else "closing hero film still"
    if num_refs >= 2:
        grounding = (
            "Preserve exact subject or product identity, proportions, colorway, branding, and wardrobe/materials "
            "from the first reference image, grounded naturally inside the architectural environment and lighting "
            "of the second reference image. Photorealistic natural lighting, zero text overlays, zero white studio backdrop."
        )
    elif num_refs == 1:
        grounding = (
            "Preserve exact subject or product identity, proportions, colorway, branding, and wardrobe/materials "
            "from the reference image, placed naturally inside the target scene environment. "
            "Photorealistic natural lighting, zero text overlays, zero white studio backdrop."
        )
    else:
        grounding = "Photorealistic natural lighting, coherent cinematic scene composition, zero text overlays."
    return f"Cinematic {aspect_ratio} {pos_label} for: {shot_spec.description}. {grounding}"


async def _repair_scene_shots_with_interpolation(
    scene_spec: SceneSpec,
    manifest: WorkflowManifest,
    quality_threshold: float = 0.80,
    crossfade_seconds: float = 0.08,
    gen_client: Optional[genai.Client] = None,
    rater_client: Optional[genai.Client] = None,
) -> WorkflowManifest:
    """Regenerates sub-threshold shots in a scene via `<FIRST_FRAME>+<LAST_FRAME>` interpolation (`gemini-omni-1.2-flash`)."""
    candidates = _select_shots_for_interpolation_repair(manifest, quality_threshold=quality_threshold)
    if not candidates or len(manifest.shots) < 2:
        return manifest

    active_gen_client = gen_client or get_direct_genai_client(timeout_ms=DirectConfig.VIDEO_GEN_TIMEOUT_MS)
    active_rater_client = rater_client or get_direct_genai_client(timeout_ms=DirectConfig.RATER_TIMEOUT_MS)
    scene_ref_b64s = [encode_image_file_b64(p) for p in scene_spec.reference_paths if os.path.exists(p)] or None
    num_scene_refs = len(scene_ref_b64s) if scene_ref_b64s else 0
    scene_default_dur = int(
        scene_spec.duration_sec if scene_spec.duration_sec is not None else manifest.duration_per_shot_sec
    )
    style_bible = getattr(scene_spec, "style_bible", None) or manifest.style_bible
    any_accepted = False
    n_shots = len(manifest.shots)

    for k, trigger_reason in candidates:
        rec = manifest.shots[k]
        shot_spec = scene_spec.shots[k] if k < len(scene_spec.shots) else ShotSpec(
            scene_number=rec.shot_index,
            description=rec.prompt,
            evaluation_criteria=rec.evaluation_criteria,
            spoken_dialogue=rec.spoken_dialogue,
            duration_sec=rec.duration_sec,
            screen_direction=rec.screen_direction,
            lighting_lens_note=rec.lighting_lens_note,
            location_id=rec.location_id,
        )
        orig_score = float(rec.quality_score if rec.quality_score is not None else 0.0)
        print(
            f"[{scene_spec.scene_id} | Interpolation Repair Shot #{rec.shot_index}] "
            f"Trigger: {trigger_reason}"
        )

        # Resolve <FIRST_FRAME> and <LAST_FRAME> boundary PNGs
        ff_path: Optional[str] = None
        lf_path: Optional[str] = None

        if 0 < k < n_shots - 1:
            ff_path = manifest.shots[k - 1].last_frame_path
            lf_path = manifest.shots[k + 1].first_frame_path
        elif k == 0:
            lf_path = manifest.shots[1].first_frame_path
            gen_start_path = os.path.join(manifest.output_dir, "shot_1_interp_start.png")
            start_prompt = scene_spec.opening_keyframe_prompt or _build_default_boundary_keyframe_prompt(
                shot_spec=shot_spec,
                position="opening",
                num_refs=num_scene_refs,
                aspect_ratio=manifest.aspect_ratio,
            )
            start_prompt = _ensure_style_bible_in_prompt(start_prompt, style_bible)
            start_bytes = await asyncio.to_thread(
                generate_reference_image_direct,
                prompt=start_prompt,
                reference_images_b64=scene_ref_b64s,
                aspect_ratio=manifest.aspect_ratio,
                client=active_rater_client,
            )
            with open(gen_start_path, "wb") as fp:
                fp.write(start_bytes)
            ff_path = gen_start_path
        else:
            ff_path = manifest.shots[k - 1].last_frame_path
            gen_end_path = os.path.join(manifest.output_dir, f"shot_{rec.shot_index}_interp_end.png")
            end_prompt = scene_spec.closing_keyframe_prompt or _build_default_boundary_keyframe_prompt(
                shot_spec=shot_spec,
                position="closing",
                num_refs=num_scene_refs,
                aspect_ratio=manifest.aspect_ratio,
            )
            end_prompt = _ensure_style_bible_in_prompt(end_prompt, style_bible)
            end_bytes = await asyncio.to_thread(
                generate_reference_image_direct,
                prompt=end_prompt,
                reference_images_b64=scene_ref_b64s,
                aspect_ratio=manifest.aspect_ratio,
                client=active_rater_client,
            )
            with open(gen_end_path, "wb") as fp:
                fp.write(end_bytes)
            lf_path = gen_end_path

        if not ff_path or not lf_path or not os.path.exists(ff_path) or not os.path.exists(lf_path):
            print(f"  -> Skipping Shot #{rec.shot_index} interpolation (missing boundary frames).")
            continue

        ff_b64 = encode_image_file_b64(ff_path)
        lf_b64 = encode_image_file_b64(lf_path)
        interp_dur = resolve_omni_shot_duration(
            requested_sec=shot_spec.duration_sec if shot_spec.duration_sec is not None else rec.duration_sec,
            default_sec=scene_default_dur,
            task_or_mode="first_last_interpolation",
            is_two_frame_interp=True,
        )
        prev_feedback = (rec.evaluation_report or {}).get("feedback")
        interp_prompt = await _call_optimize_shot_prompt(
            raw_prompt=f"{shot_spec.camera_angle} shot: {shot_spec.description}",
            feedback=(
                f"Bridge smoothly from starting frame to final frame in one continuous single-take shot. "
                f"{prev_feedback or ''}"
            ).strip(),
            voice_transcript=shot_spec.spoken_dialogue,
            is_extend_shot=False,
            is_r2v_shot=False,
            duration_sec=interp_dur,
            style_bible=style_bible,
            screen_direction=getattr(shot_spec, "screen_direction", None),
            lighting_lens_note=getattr(shot_spec, "lighting_lens_note", None),
            client=active_rater_client,
        )

        interp_bytes = await asyncio.to_thread(
            generate_omni_clip_direct,
            prompt=interp_prompt,
            input_image_b64=ff_b64,
            end_image_b64=lf_b64,
            task=None,
            voice_transcript=shot_spec.spoken_dialogue,
            aspect_ratio=manifest.aspect_ratio,
            resolution=manifest.resolution,
            duration=interp_dur,
            client=active_gen_client,
        )

        cand_path = os.path.join(manifest.output_dir, f"shot_{rec.shot_index}_interp.mp4")
        with open(cand_path, "wb") as fp:
            fp.write(interp_bytes)

        has_jump, seam_mae, peak_mae = await asyncio.to_thread(
            detect_seam_jump_cut, ff_b64, cand_path, 28.0, 5
        )
        eval_res = await evaluate_clip_quality_direct(
            shot_index=rec.shot_index,
            prompt=interp_prompt,
            video_path=cand_path,
            evaluation_criteria=shot_spec.evaluation_criteria,
            spoken_dialogue=shot_spec.spoken_dialogue,
            reference_images_b64=scene_ref_b64s,
            prev_last_frame_b64=ff_b64,
            deterministic_signals={
                "interpolation_mode": "first_last_frame",
                "seam_mae": seam_mae,
                "peak_early_mae": peak_mae,
                "has_jump_cut": has_jump,
            },
            is_r2v_shot=False,
            is_extend_shot=False,
            client=active_rater_client,
        )
        interp_score = round(float(eval_res.get("score", 0.0)), 3)
        accepted = bool(interp_score > orig_score)
        print(
            f"  -> Interpolation Shot #{rec.shot_index}: orig={orig_score:.2f} -> interp={interp_score:.2f} "
            f"({'ACCEPTED' if accepted else 'KEPT_ORIGINAL'})"
        )

        orig_backup_path: Optional[str] = None
        if accepted and rec.video_path and os.path.exists(rec.video_path):
            orig_backup_path = os.path.join(
                manifest.output_dir, f"shot_{rec.shot_index}_failed_before_heal.mp4"
            )
            shutil.copyfile(rec.video_path, orig_backup_path)

        manifest.interpolation_repairs.append(
            InterpolationRepairRecord(
                shot_index=rec.shot_index,
                trigger_reason=trigger_reason,
                original_score=orig_score,
                interpolated_score=interp_score,
                accepted=accepted,
                first_frame_path=os.path.abspath(ff_path),
                last_frame_path=os.path.abspath(lf_path),
                candidate_video_path=os.path.abspath(cand_path),
                original_video_path=os.path.abspath(orig_backup_path) if orig_backup_path else None,
                evaluation_report=eval_res,
            )
        )

        if accepted and rec.video_path:
            shutil.copyfile(cand_path, rec.video_path)
            tts_wav = rec.tts_audio_path or os.path.join(manifest.output_dir, f"shot_{rec.shot_index}_tts.wav")
            if rec.audio_mode == "off_camera_vo" and tts_wav and os.path.exists(tts_wav):
                await asyncio.to_thread(mix_voiceover_onto_video, rec.video_path, tts_wav, rec.video_path)
            next_n = len(rec.takes) + 1
            heal_take_id = f"take_{next_n}"
            heal_take_path = os.path.join(manifest.output_dir, f"shot_{rec.shot_index}_take_{next_n}.mp4")
            shutil.copyfile(rec.video_path, heal_take_path)
            rec.takes.append({
                "take_id": heal_take_id,
                "attempt": next_n,
                "video_path": os.path.abspath(heal_take_path),
                "quality_score": interp_score,
                "prompt": interp_prompt,
                "resolution": manifest.resolution,
                "source": "interp_heal",
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
            rec.active_take_id = heal_take_id
            if rec.first_frame_path:
                await asyncio.to_thread(extract_first_frame, rec.video_path, rec.first_frame_path)
            if rec.last_frame_path:
                await asyncio.to_thread(extract_last_frame, rec.video_path, rec.last_frame_path)
            rec.effective_mode = "first_last_interpolation"
            rec.duration_sec = interp_dur
            rec.prompt = interp_prompt
            rec.attempts_used += 1
            rec.quality_score = interp_score
            rec.verdict = eval_res.get("verdict", "PASSED" if interp_score >= 0.8 else "COMPLETED_INTERP")
            rec.evaluation_report = eval_res
            any_accepted = True

    if any_accepted:
        valid_records = [r for r in manifest.shots if r.video_path and os.path.exists(r.video_path)]
        valid_clips = [r.video_path for r in valid_records if r.video_path]
        if valid_clips and manifest.stitched_video_path:
            await asyncio.to_thread(stitch_videos, valid_clips, manifest.stitched_video_path, crossfade_seconds)
            manifest.stitched_duration_sec = round(get_video_duration(manifest.stitched_video_path), 2)
            if len(valid_clips) >= 2:
                vo_lines = " ".join(
                    s.spoken_dialogue.strip() for s in scene_spec.shots if s.spoken_dialogue and s.spoken_dialogue.strip()
                ) or None
                manifest.master_seam_report = await evaluate_stitched_master_direct(
                    stitched_video_path=manifest.stitched_video_path,
                    num_shots=len(valid_clips),
                    shot_duration_sec=float(scene_default_dur),
                    original_intent=scene_spec.title or manifest.original_intent,
                    voice_transcript=vo_lines,
                    reference_images_b64=scene_ref_b64s,
                    shot_durations_sec=[float(r.duration_sec or scene_default_dur) for r in valid_records],
                    crossfade_sec=crossfade_seconds,
                    client=active_rater_client,
                )
        manifest_path = os.path.join(manifest.output_dir, "run_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as fp:
            fp.write(manifest.model_dump_json(indent=2))

    return manifest


async def run_multi_scene_pipeline_async(
    scenes: List[SceneSpec],
    output_dir: str,
    original_intent: str = "",
    duration: int = 10,
    aspect_ratio: str = "16:9",
    resolution: str = "720p",
    max_attempts: int = 3,
    max_parallel_scenes: int = 2,
    quality_threshold: float = 0.80,
    shot_crossfade_seconds: float = 0.08,
    scene_crossfade_seconds: float = 0.0,
    draft_mode: bool = False,
    draft_resolution: str = "360p",
    max_parallel_upscales: int = 3,
    vision_profile: Optional[VisionProfileSpec] = None,
    tts_model: str = DirectConfig.TTS_MODEL,
    tts_voice: str = DirectConfig.DEFAULT_TTS_VOICE,
    tts_style: str = "",
    tts_language: str = "en-US",
    auto_approve: bool = True,
    resume: bool = False,
    style_bible: Optional[str] = None,
    enable_color_match: bool = True,
    film_grain: float = 0.0,
    enable_lyria_music: bool = False,
    music_prompt: Optional[str] = None,
    dialogue_gain: float = 1.0,
    ambience_gain: float = 0.85,
    music_gain: float = 0.35,
    normalize_lufs: bool = True,
    gen_client: Optional[genai.Client] = None,
    rater_client: Optional[genai.Client] = None,
) -> MultiSceneWorkflowManifest:
    """Executes hierarchical multi-scene generation (e.g., 3x30s -> 90s) with AVU scene rating, `<FIRST_FRAME>+<LAST_FRAME>` self-healing, and optional Draft->Upscale."""
    t0 = time.monotonic()
    abs_out_dir = os.path.abspath(output_dir)
    os.makedirs(abs_out_dir, exist_ok=True)

    tgt_res = str(resolution or "720p").strip().lower()
    drf_res = str(draft_resolution or "360p").strip().lower()
    active_draft = bool(draft_mode and drf_res != tgt_res)
    if active_draft:
        validate_upscale_transition(drf_res, tgt_res)

    resolved_style_bible = (
        style_bible.strip()
        if (style_bible and style_bible.strip())
        else (vision_profile.style_anchor.strip() if (vision_profile and vision_profile.style_anchor) else None)
    )
    want_lyria = bool(enable_lyria_music or (music_prompt and music_prompt.strip()))

    active_gen_client = gen_client or get_direct_genai_client(timeout_ms=DirectConfig.VIDEO_GEN_TIMEOUT_MS)
    active_rater_client = rater_client or get_direct_genai_client(timeout_ms=DirectConfig.RATER_TIMEOUT_MS)
    sem = asyncio.Semaphore(max(1, max_parallel_scenes))
    upscale_sem = asyncio.Semaphore(max(1, max_parallel_upscales))

    async def _run_one_scene(idx: int, sc: SceneSpec) -> SceneManifestRecord:
        async with sem:
            t_sc0 = time.monotonic()
            scene_slug = sc.scene_id or f"scene_{idx + 1}"
            scene_dir = os.path.join(abs_out_dir, scene_slug)
            saved_sc_mf = os.path.join(scene_dir, "run_manifest.json")
            scene_default_dur = int(sc.duration_sec if sc.duration_sec is not None else duration)
            has_sc_refs = bool(sc.reference_paths)
            if sc.shots:
                est_scene_sec = sum(
                    resolve_omni_shot_duration(
                        requested_sec=s.duration_sec,
                        default_sec=scene_default_dur,
                        task_or_mode=_resolve_effective_shot_mode(sc.mode, s.mode_override, j, has_sc_refs),
                        is_two_frame_interp=False,
                    )
                    for j, s in enumerate(sc.shots)
                )
            else:
                est_scene_sec = 3 * scene_default_dur
            top_scene_mp4 = os.path.join(abs_out_dir, f"{scene_slug}_{est_scene_sec}s.mp4")
            if resume and os.path.exists(saved_sc_mf):
                sc_manifest = WorkflowManifest.model_validate_json(Path(saved_sc_mf).read_text(encoding="utf-8"))
                mf_sec = sum(int(r.duration_sec or scene_default_dur) for r in sc_manifest.shots) or est_scene_sec
                alt_top_mp4 = os.path.join(abs_out_dir, f"{scene_slug}_{mf_sec}s.mp4")
                resumed_top = top_scene_mp4 if os.path.exists(top_scene_mp4) else (alt_top_mp4 if os.path.exists(alt_top_mp4) else None)
                if resumed_top:
                    print(f"\n=== [{scene_slug}] Resumed completed scene ({sc_manifest.stitched_duration_sec}s) ===")
                    return SceneManifestRecord(
                        scene_id=scene_slug,
                        title=sc.title,
                        output_dir=scene_dir,
                        scene_video_path=resumed_top,
                        scene_duration_sec=sc_manifest.stitched_duration_sec,
                        elapsed_sec=sc_manifest.elapsed_sec,
                        draft_and_avu_sec=sc_manifest.draft_and_avu_sec,
                        interpolation_repair_sec=sc_manifest.interpolation_repair_sec,
                        upscale_sec=sc_manifest.upscale_sec,
                        stitch_and_seam_audit_sec=sc_manifest.stitch_and_seam_audit_sec,
                        reference_paths=[os.path.abspath(p) for p in sc.reference_paths if os.path.exists(p)],
                        shots=sc_manifest.shots,
                        interpolation_repairs=sc_manifest.interpolation_repairs,
                        scene_seam_report=sc_manifest.master_seam_report,
                    )

            scene_vo = " ".join(
                s.spoken_dialogue.strip() for s in sc.shots if s.spoken_dialogue and s.spoken_dialogue.strip()
            ) or None
            scene_prompt = sc.title or (" / ".join(s.description for s in sc.shots))
            res_banner = f"{drf_res} draft -> {tgt_res} upscale" if active_draft else tgt_res
            print(
                f"\n=== [{scene_slug}] Starting {est_scene_sec}s Scene ({res_banner}): "
                f"{sc.title or scene_slug} ==="
            )

            sc_style_bible = getattr(sc, "style_bible", None) or resolved_style_bible
            sc_manifest = await run_standalone_pipeline_async(
                prompt=scene_prompt,
                output_dir=scene_dir,
                mode=sc.mode,
                num_shots=len(sc.shots) or 3,
                duration=scene_default_dur,
                aspect_ratio=aspect_ratio,
                resolution=tgt_res,
                reference_paths=sc.reference_paths or None,
                voice_transcript=scene_vo,
                storyboard_specs=sc.shots or None,
                vision_profile=vision_profile,
                tts_model=tts_model,
                tts_voice=tts_voice,
                tts_style=tts_style,
                tts_language=tts_language,
                quality_threshold=quality_threshold,
                auto_approve=True,
                max_attempts=max_attempts,
                crossfade_seconds=shot_crossfade_seconds,
                draft_mode=active_draft,
                draft_resolution=drf_res,
                max_parallel_upscales=max_parallel_upscales,
                resume=resume,
                style_bible=sc_style_bible,
                enable_color_match=enable_color_match,
                film_grain=film_grain,
                gen_client=active_gen_client,
                rater_client=active_rater_client,
                _defer_upscale=active_draft,
            )

            t_rep0 = time.monotonic()
            sc_manifest = await _repair_scene_shots_with_interpolation(
                scene_spec=sc,
                manifest=sc_manifest,
                quality_threshold=quality_threshold,
                crossfade_seconds=shot_crossfade_seconds,
                gen_client=active_gen_client,
                rater_client=active_rater_client,
            )
            sc_manifest.interpolation_repair_sec = round(time.monotonic() - t_rep0, 2)

            if active_draft:
                sc_manifest = await _upscale_manifest_shots_async(
                    manifest=sc_manifest,
                    source_resolution=drf_res,
                    target_resolution=tgt_res,
                    max_parallel_upscales=max_parallel_upscales,
                    crossfade_seconds=shot_crossfade_seconds,
                    upscale_sem=upscale_sem,
                    gen_client=active_gen_client,
                )

            sc_manifest.elapsed_sec = round(time.monotonic() - t_sc0, 2)
            with open(saved_sc_mf, "w", encoding="utf-8") as fp:
                fp.write(sc_manifest.model_dump_json(indent=2))

            exported_scene_video: Optional[str] = sc_manifest.stitched_video_path
            if sc_manifest.stitched_video_path and os.path.exists(sc_manifest.stitched_video_path):
                actual_nominal_sec = sum(int(r.duration_sec or scene_default_dur) for r in sc_manifest.shots) or est_scene_sec
                top_scene_mp4 = os.path.join(abs_out_dir, f"{scene_slug}_{actual_nominal_sec}s.mp4")
                shutil.copyfile(sc_manifest.stitched_video_path, top_scene_mp4)
                exported_scene_video = top_scene_mp4

            return SceneManifestRecord(
                scene_id=scene_slug,
                title=sc.title,
                output_dir=scene_dir,
                scene_video_path=exported_scene_video,
                scene_duration_sec=sc_manifest.stitched_duration_sec,
                elapsed_sec=sc_manifest.elapsed_sec,
                draft_and_avu_sec=sc_manifest.draft_and_avu_sec,
                interpolation_repair_sec=sc_manifest.interpolation_repair_sec,
                upscale_sec=sc_manifest.upscale_sec,
                stitch_and_seam_audit_sec=sc_manifest.stitch_and_seam_audit_sec,
                reference_paths=[os.path.abspath(p) for p in sc.reference_paths if os.path.exists(p)],
                shots=sc_manifest.shots,
                interpolation_repairs=sc_manifest.interpolation_repairs,
                scene_seam_report=sc_manifest.master_seam_report,
            )

    scene_records = list(await asyncio.gather(*(_run_one_scene(i, s) for i, s in enumerate(scenes))))

    valid_scene_records = [
        sr for sr in scene_records if sr.scene_video_path and os.path.exists(sr.scene_video_path)
    ]
    scene_videos = [sr.scene_video_path for sr in valid_scene_records if sr.scene_video_path]
    total_shots = sum(len(sr.shots) for sr in scene_records)
    master_video_path: Optional[str] = None
    master_dur: float = 0.0
    master_report: Optional[Dict[str, Any]] = None
    master_stitch_sec: float = 0.0
    master_music_wav: Optional[str] = None

    if scene_videos:
        t_ms0 = time.monotonic()
        nominal_total_sec = (
            sum(int(sh.duration_sec or duration) for sr in scene_records for sh in sr.shots)
            or (total_shots * duration)
        )
        target_master = os.path.join(abs_out_dir, f"output_master_{nominal_total_sec}s.mp4")
        pseudo_records = [
            ShotRecord(
                shot_index=i + 1,
                effective_mode="scene",
                duration_sec=max(1, int(round(sr.scene_duration_sec or duration))),
                prompt=sr.title or sr.scene_id,
                evaluation_criteria="Scene continuity",
                video_path=sr.scene_video_path,
            )
            for i, sr in enumerate(valid_scene_records)
        ]
        master_video_path, master_music_wav = await _stitch_and_master_async(
            valid_records=pseudo_records,
            output_dir=abs_out_dir,
            target_stitched=target_master,
            crossfade_seconds=scene_crossfade_seconds,
            enable_color_match=enable_color_match,
            film_grain=film_grain,
            edl=None,
            enable_lyria_music=want_lyria,
            music_prompt=music_prompt,
            dialogue_gain=dialogue_gain,
            ambience_gain=ambience_gain,
            music_gain=music_gain,
            normalize_lufs=normalize_lufs,
            original_intent=original_intent or " / ".join(sc.title or sc.scene_id for sc in scenes),
        )
        master_dur = round(get_video_duration(master_video_path), 2)

        if len(scene_videos) >= 2:
            hero_ref_b64s: Optional[List[str]] = None
            for sc in scenes:
                if sc.reference_paths and os.path.exists(sc.reference_paths[0]):
                    hero_ref_b64s = [encode_image_file_b64(sc.reference_paths[0])]
                    break
            full_vo = " ".join(
                s.spoken_dialogue.strip()
                for sc in scenes
                for s in sc.shots
                if s.spoken_dialogue and s.spoken_dialogue.strip()
            ) or None
            avg_scene_dur = round(master_dur / float(len(scene_videos)), 2) if master_dur > 0 else float(3 * duration)
            per_scene_durs = [
                float(sr.scene_duration_sec)
                if sr.scene_duration_sec > 0
                else float(sum(int(sh.duration_sec or duration) for sh in sr.shots) or (3 * duration))
                for sr in valid_scene_records
            ]
            master_report = await evaluate_stitched_master_direct(
                stitched_video_path=master_video_path,
                num_shots=len(scene_videos),
                shot_duration_sec=avg_scene_dur,
                original_intent=original_intent or " / ".join(sc.title or sc.scene_id for sc in scenes),
                voice_transcript=full_vo,
                reference_images_b64=hero_ref_b64s,
                shot_durations_sec=per_scene_durs,
                crossfade_sec=scene_crossfade_seconds,
                client=active_rater_client,
            )
        master_stitch_sec = round(time.monotonic() - t_ms0, 2)

    any_tpvg_tts = any(str(sc.mode or "").strip().lower() == "tpvg_tts" for sc in scenes)
    qa_items = [
        {
            "path": sh.video_path,
            "label": f"{sr.scene_id} S{sh.shot_index}",
            "score": sh.quality_score,
            "status": "PASSED" if float(sh.quality_score or 0.0) >= quality_threshold else "ESCALATED",
        }
        for sr in scene_records
        for sh in sr.shots
        if sh.video_path and os.path.exists(sh.video_path)
    ]
    qa_sheet_path: Optional[str] = None
    if qa_items:
        qa_sheet_path = os.path.join(abs_out_dir, "qa_contact_sheet.png")
        await asyncio.to_thread(build_contact_sheet, qa_items, qa_sheet_path, 3)

    esc_path: Optional[str] = None
    human_review_req = False
    if not auto_approve:
        unresolved = [
            {
                "scene_id": sr.scene_id,
                "shot_index": sh.shot_index,
                "score": sh.quality_score,
                "verdict": sh.verdict,
                "detected_genmedia_issues": sh.detected_genmedia_issues,
                "feedback": (sh.evaluation_report or {}).get("feedback", ""),
                "video_path": sh.video_path,
            }
            for sr in scene_records
            for sh in sr.shots
            if float(sh.quality_score or 0.0) < quality_threshold
        ]
        m_score = (master_report or {}).get("score")
        if unresolved or (m_score is not None and float(m_score) < 0.75):
            esc_path = os.path.join(abs_out_dir, "escalation_report.json")
            Path(esc_path).write_text(
                json.dumps(
                    {
                        "status": "human_review_required",
                        "quality_threshold": quality_threshold,
                        "unresolved_shots": unresolved,
                        "master_seam_score": m_score,
                        "qa_contact_sheet_path": qa_sheet_path,
                        "master_video_path": master_video_path,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            human_review_req = True

    multi_manifest = MultiSceneWorkflowManifest(
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        original_intent=original_intent or " / ".join(sc.title or sc.scene_id for sc in scenes),
        num_scenes=len(scenes),
        total_shots=total_shots,
        status="human_review_required" if human_review_req else "completed",
        style_bible=resolved_style_bible,
        duration_per_shot_sec=duration,
        aspect_ratio=aspect_ratio,
        resolution=tgt_res,
        draft_mode=active_draft,
        draft_resolution=drf_res if active_draft else None,
        elapsed_sec=round(time.monotonic() - t0, 2),
        sum_scene_draft_and_avu_sec=round(sum(sr.draft_and_avu_sec for sr in scene_records), 2),
        sum_scene_repair_sec=round(sum(sr.interpolation_repair_sec for sr in scene_records), 2),
        sum_scene_upscale_sec=round(sum(sr.upscale_sec for sr in scene_records), 2),
        master_stitch_and_seam_audit_sec=master_stitch_sec,
        output_dir=abs_out_dir,
        enable_color_match=enable_color_match,
        film_grain=film_grain,
        enable_lyria_music=want_lyria,
        music_prompt=music_prompt,
        music_wav_path=master_music_wav,
        dialogue_gain=dialogue_gain,
        ambience_gain=ambience_gain,
        music_gain=music_gain,
        normalize_lufs=normalize_lufs,
        tts_model=normalize_tts_model_name(tts_model) if any_tpvg_tts else None,
        tts_voice=tts_voice if any_tpvg_tts else None,
        qa_contact_sheet_path=qa_sheet_path,
        escalation_report_path=esc_path,
        human_review_required=human_review_req,
        master_video_path=master_video_path,
        master_duration_sec=master_dur,
        scenes=scene_records,
        master_seam_report=master_report,
    )
    manifest_path = os.path.join(abs_out_dir, "run_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as fp:
        fp.write(multi_manifest.model_dump_json(indent=2))

    print(
        f"\n[Multi-Scene Completed] Master Video: {master_video_path} ({master_dur}s, res={tgt_res}, "
        f"elapsed={multi_manifest.elapsed_sec}s) | Manifest: {manifest_path}"
    )
    return multi_manifest


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Standalone ADK-free Multi-Shot & Multi-Scene Video Production Pipeline (Gemini Omni 1.2 Flash + Gemini 4 Hydrogen AVU)."
    )
    parser.add_argument("--prompt", default="", help="Commercial brief or visual narrative prompt.")
    parser.add_argument("--storyboard-json", help="Optional path to single-scene pre-structured JSON storyboard list.")
    parser.add_argument(
        "--scenes-json",
        help="Optional path to hierarchical multi-scene JSON spec (e.g., 3 scenes x 3 shots = 90s with interpolation repair).",
    )
    parser.add_argument("--reference", nargs="*", help="Optional #FFFFFF reference image path(s).")
    parser.add_argument(
        "--mode",
        choices=["reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts"],
        default="video_extend",
        help="Multi-shot continuity mode (tpvg_tts = Gemini 3.8 TTS + Omni TPVG/Mux hybrid).",
    )
    parser.add_argument(
        "--stage",
        choices=["plan", "plates", "execute"],
        default="execute",
        help="Production stage: 'plan' (VisionProfile + Storyboard), 'plates' (render scene plates + contact sheet), or 'execute' (render + audit).",
    )
    parser.add_argument(
        "--check-spec",
        action="store_true",
        help="Validate storyboard/scenes spec (WPM pacing, GA duration bounds, missing assets, angle cuts) and exit without video compute.",
    )
    parser.add_argument("--vision-json", default=None, help="Optional path to director_plan.json / VisionProfileSpec JSON.")
    parser.add_argument("--style-bible", default=None, help="Project-level locked visual style directive enforced on every shot and plate.")
    parser.add_argument(
        "--pause-after-preprod",
        action="store_true",
        help="Pre-Prod Greenlight Gate: generates Style Bible, Storyboard, Anchors & Location Plates, saves status='awaiting_approval', and exits cleanly.",
    )
    parser.add_argument(
        "--greenlight",
        action="store_true",
        help="Resume from an 'awaiting_approval' run_manifest.json in --output-dir and roll Omni cameras.",
    )
    parser.add_argument(
        "--select-take",
        default=None,
        help="Switch active take from the non-destructive Take Bin (<shot_index>:<take_id>) and re-stitch.",
    )
    parser.add_argument(
        "--conform-1080p",
        action="store_true",
        help="Offline 360p/720p -> Online 1080p Conform: upscale kept shots to 1080p, record conform takes, and re-stitch.",
    )
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="Bypass Dual HITL Gate 2 pause (returns exit code 0 even if shots need human review).",
    )
    parser.add_argument("--tts-model", default=DirectConfig.TTS_MODEL, help="TTS model ID or alias (gemini-3.8-tts -> gemini-3.8-flash-tts).")
    parser.add_argument("--tts-voice", default=DirectConfig.DEFAULT_TTS_VOICE, help="Default TTS voice (Kore, Puck, Aoede, Charon, Fenrir, Leda, Zephyr).")
    parser.add_argument("--tts-style", default="", help="Optional TTS speaking style directive.")
    parser.add_argument("--tts-language", default="en-US", help="BCP-47 TTS language code (default: en-US).")
    parser.add_argument("--shots", type=int, default=3, help="Number of shots (ignored if --storyboard-json set).")
    parser.add_argument(
        "--duration",
        type=int,
        default=10,
        help="Default duration per shot in seconds (3-15s for R2V/I2V/T2V; auto-clamped to 3-10s for extend/interp).",
    )
    parser.add_argument("--aspect-ratio", default="16:9", choices=["16:9", "9:16"])
    parser.add_argument("--resolution", default="720p", choices=["360p", "720p", "1080p", "4k"])
    parser.add_argument(
        "--draft-mode",
        action="store_true",
        help="Enable Omni 1.2 Draft Mode: draft, AVU-audit, retry & self-heal at --draft-resolution (360p), then standalone task='upscale' winning clips to --resolution.",
    )
    parser.add_argument(
        "--draft-resolution",
        default="360p",
        choices=["360p", "720p"],
        help="Draft resolution used during candidate generation and AVU agentic loop when --draft-mode is active (default: 360p).",
    )
    parser.add_argument(
        "--max-parallel-upscales",
        type=int,
        default=3,
        help="Max concurrent standalone task='upscale' calls when --draft-mode promotes winning clips (default: 3).",
    )
    parser.add_argument("--voice-transcript", default=None, help="Optional full spoken voiceover script.")
    parser.add_argument("--max-attempts", type=int, default=3, help="Best-of-K retry budget per shot.")
    parser.add_argument("--max-parallel", type=int, default=3, help="Max concurrent shots in Mode A (reference).")
    parser.add_argument("--max-parallel-scenes", type=int, default=2, help="Max concurrent scenes when --scenes-json is used.")
    parser.add_argument(
        "--quality-threshold",
        type=float,
        default=0.80,
        help="Shot quality threshold below which post-scene <FIRST_FRAME>+<LAST_FRAME> interpolation repair triggers.",
    )
    parser.add_argument(
        "--crossfade",
        type=float,
        default=None,
        help="Crossfade duration in seconds within a scene (default: 0.08s for B/C/Hybrid, 0.0s hard-cut for Mode A R2V).",
    )
    parser.add_argument(
        "--scene-crossfade",
        type=float,
        default=0.0,
        help="Crossfade duration in seconds between distinct scenes in --scenes-json mode (default: 0.0s clean cut).",
    )
    parser.add_argument(
        "--enable-color-match",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable DI Reinhard LAB color matching across stitched clips (default: enabled).",
    )
    parser.add_argument(
        "--film-grain",
        type=float,
        default=0.0,
        help="Unified DI film grain strength (0.0 to 15.0, default: 0.0).",
    )
    parser.add_argument(
        "--enable-lyria-music",
        action="store_true",
        help="Generate a 48 kHz stereo instrumental underscore via Vertex AI Lyria (lyria-002).",
    )
    parser.add_argument("--music-prompt", default=None, help="Optional Lyria instrumental music prompt (implies --enable-lyria-music).")
    parser.add_argument("--dialogue-gain", type=float, default=1.0, help="3-stem mixer dialogue/VO stem gain (default: 1.0).")
    parser.add_argument("--ambience-gain", type=float, default=0.85, help="3-stem mixer ambience/native audio stem gain (default: 0.85).")
    parser.add_argument("--music-gain", type=float, default=0.35, help="3-stem mixer Lyria music stem gain (default: 0.35).")
    parser.add_argument(
        "--no-normalize-lufs",
        action="store_true",
        help="Disable EBU R128 -14 LUFS loudness normalization in the 3-stem audio mixer.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse already-completed scene manifests and saved shot_k.mp4 clips in --output-dir.",
    )
    parser.add_argument("--output-dir", required=True, help="Local directory for rendered clips and run_manifest.json.")
    return parser


def _load_optional_vision_profile(vision_json_path: Optional[str]) -> Optional[VisionProfileSpec]:
    """Loads an optional `VisionProfileSpec` from a JSON file (supporting nested `vision_profile`)."""
    if not vision_json_path or not os.path.exists(vision_json_path):
        return None
    raw = json.loads(Path(vision_json_path).read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "vision_profile" in raw:
        return VisionProfileSpec.model_validate(raw["vision_profile"])
    return VisionProfileSpec.model_validate(raw)


def _run_stage_plan(args: argparse.Namespace, parser: argparse.ArgumentParser, abs_out_dir: str) -> int:
    """Executes `--stage plan` to generate `director_plan.json`, `.md`, and `storyboard_defined.json`."""
    prompt_text = args.prompt.strip()
    if not prompt_text:
        parser.error("--stage plan requires --prompt.")
    plan = asyncio.run(
        generate_vision_and_plan_direct(
            intent=prompt_text,
            num_shots=args.shots,
            mode=args.mode,
            aspect_ratio=args.aspect_ratio,
            voice_transcript=args.voice_transcript,
            default_duration_sec=args.duration,
            tts_voice=args.tts_voice,
            tts_style=args.tts_style,
        )
    )
    plan_json_p = os.path.join(abs_out_dir, "director_plan.json")
    plan_md_p = os.path.join(abs_out_dir, "director_plan.md")
    sb_json_p = os.path.join(abs_out_dir, "storyboard_defined.json")
    Path(plan_json_p).write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    Path(plan_md_p).write_text(format_director_plan_markdown(plan), encoding="utf-8")
    Path(sb_json_p).write_text(json.dumps([s.model_dump() for s in plan.shots], indent=2), encoding="utf-8")
    spec_check = validate_production_spec(
        storyboard_specs=plan.shots,
        default_mode=args.mode,
        default_duration=args.duration,
    )
    print(json.dumps({
        "status": "plan_ready",
        "director_plan_json": plan_json_p,
        "director_plan_md": plan_md_p,
        "storyboard_defined_json": sb_json_p,
        "spec_check": spec_check.model_dump(),
    }, indent=2))
    return 0


def _run_stage_plates(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    abs_out_dir: str,
    vision_profile: Optional[VisionProfileSpec],
) -> int:
    """Executes `--stage plates` to synthesize scene plates and render a contact sheet."""
    plate_items: List[Dict[str, Any]] = []
    cli_style_bible = (args.style_bible or "").strip() or None
    if args.scenes_json:
        raw_scenes_doc = json.loads(Path(args.scenes_json).read_text(encoding="utf-8"))
        if vision_profile is None and isinstance(raw_scenes_doc, dict) and raw_scenes_doc.get("vision_profile"):
            vision_profile = VisionProfileSpec.model_validate(raw_scenes_doc["vision_profile"])
        doc_style = raw_scenes_doc.get("style_bible") if isinstance(raw_scenes_doc, dict) else None
        style_bible = cli_style_bible or doc_style or (vision_profile.style_anchor if vision_profile else None)
        raw_scenes_list = raw_scenes_doc.get("scenes", []) if isinstance(raw_scenes_doc, dict) else raw_scenes_doc
        scene_specs = [SceneSpec.model_validate(item) for item in raw_scenes_list]
        for sc in scene_specs:
            sc_dir = os.path.join(abs_out_dir, sc.scene_id)
            os.makedirs(sc_dir, exist_ok=True)
            sc_style = getattr(sc, "style_bible", None) or style_bible
            target_plate = sc.reference_paths[-1] if (sc.scene_plate_prompt and len(sc.reference_paths) >= 2) else (
                sc.reference_paths[0] if (sc.scene_plate_prompt and len(sc.reference_paths) == 1) else os.path.join(sc_dir, "scene_plate.png")
            )
            if sc.scene_plate_prompt and not os.path.exists(target_plate):
                cond_refs = [encode_image_file_b64(p) for p in sc.reference_paths if p != target_plate and os.path.exists(p)] or None
                img_bytes = _call_generate_reference_image(
                    prompt=sc.scene_plate_prompt.strip(),
                    reference_images_b64=cond_refs,
                    aspect_ratio=args.aspect_ratio,
                    style_bible=sc_style,
                )
                os.makedirs(os.path.dirname(os.path.abspath(target_plate)), exist_ok=True)
                Path(target_plate).write_bytes(img_bytes)
            for p in (sc.reference_paths or [target_plate]):
                if p and os.path.exists(p):
                    plate_items.append({"path": os.path.abspath(p), "label": f"{sc.scene_id}: {os.path.basename(p)}", "status": "PLATE"})
    else:
        for p in (args.reference or []):
            if os.path.exists(p):
                plate_items.append({"path": os.path.abspath(p), "label": os.path.basename(p), "status": "PLATE"})
    if not plate_items:
        parser.error("--stage plates found no scene_plate_prompt or existing reference images to render.")
    sheet_p = os.path.join(abs_out_dir, "plates_contact_sheet.png")
    build_contact_sheet(plate_items, sheet_p, cols=min(3, len(plate_items)))
    print(json.dumps({
        "status": "plates_ready",
        "plates_contact_sheet_path": sheet_p,
        "plates_count": len(plate_items),
    }, indent=2))
    return 0


def _run_greenlight_cli(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    abs_out_dir: str,
    vision_profile: Optional[VisionProfileSpec],
) -> int:
    """Resumes from an `awaiting_approval` `run_manifest.json` and rolls Omni cameras."""
    mf_path = os.path.join(abs_out_dir, "run_manifest.json")
    if not os.path.exists(mf_path):
        parser.error(f"--greenlight requires an existing run_manifest.json in {abs_out_dir}.")
    saved = WorkflowManifest.model_validate_json(Path(mf_path).read_text(encoding="utf-8"))

    if saved.storyboard_specs:
        specs: List[ShotSpec] = [ShotSpec.model_validate(item) for item in saved.storyboard_specs]
    else:
        specs = [
            ShotSpec(
                scene_number=s.shot_index,
                description=s.prompt,
                evaluation_criteria=s.evaluation_criteria,
                spoken_dialogue=s.spoken_dialogue,
                audio_mode=s.audio_mode,
                duration_sec=s.duration_sec,
                screen_direction=s.screen_direction,
                lighting_lens_note=s.lighting_lens_note,
                location_id=s.location_id,
                audio_offset_sec=s.audio_offset_sec,
            )
            for s in saved.shots
        ]

    # Sync any user edits made directly to `shots` in run_manifest.json back into `specs`
    shot_by_idx = {s.shot_index: s for s in saved.shots}
    for sp in specs:
        sh = shot_by_idx.get(sp.scene_number)
        if sh:
            if sh.screen_direction and not sp.screen_direction:
                sp.screen_direction = sh.screen_direction
            if sh.lighting_lens_note and not sp.lighting_lens_note:
                sp.lighting_lens_note = sh.lighting_lens_note
            if sh.location_id and not sp.location_id:
                sp.location_id = sh.location_id
            if sh.duration_sec:
                sp.duration_sec = sh.duration_sec

    ref_paths = list(args.reference or [])
    if not ref_paths and saved.reference_anchor_path and os.path.exists(saved.reference_anchor_path):
        ref_paths = [saved.reference_anchor_path]

    manifest = asyncio.run(
        run_standalone_pipeline_async(
            prompt=args.prompt.strip() or saved.original_intent,
            output_dir=abs_out_dir,
            mode=args.mode if args.mode != "video_extend" else saved.mode,
            num_shots=len(specs),
            duration=args.duration if args.duration != 10 else saved.duration_per_shot_sec,
            aspect_ratio=args.aspect_ratio if args.aspect_ratio != "16:9" else saved.aspect_ratio,
            resolution=args.resolution if args.resolution != "720p" else saved.resolution,
            reference_paths=ref_paths or None,
            voice_transcript=args.voice_transcript,
            storyboard_specs=specs,
            vision_profile=vision_profile,
            tts_model=args.tts_model,
            tts_voice=args.tts_voice,
            tts_style=args.tts_style,
            tts_language=args.tts_language,
            quality_threshold=args.quality_threshold,
            auto_approve=args.auto_approve,
            max_attempts=args.max_attempts,
            max_parallel=args.max_parallel,
            crossfade_seconds=args.crossfade,
            draft_mode=args.draft_mode or saved.draft_mode,
            draft_resolution=args.draft_resolution if args.draft_resolution != "360p" else (saved.draft_resolution or "360p"),
            max_parallel_upscales=args.max_parallel_upscales,
            resume=args.resume,
            style_bible=(args.style_bible or saved.style_bible),
            pause_after_preprod=False,
            enable_color_match=args.enable_color_match,
            film_grain=args.film_grain if args.film_grain != 0.0 else saved.film_grain,
            enable_lyria_music=bool(args.enable_lyria_music or saved.enable_lyria_music),
            music_prompt=args.music_prompt or saved.music_prompt,
            dialogue_gain=args.dialogue_gain,
            ambience_gain=args.ambience_gain,
            music_gain=args.music_gain,
            normalize_lufs=not args.no_normalize_lufs,
            existing_location_plates=saved.location_plates,
        )
    )
    print(json.dumps({
        "status": manifest.status,
        "stitched_video_path": manifest.stitched_video_path,
        "stitched_duration_sec": manifest.stitched_duration_sec,
        "resolution": manifest.resolution,
        "manifest_path": mf_path,
        "shot_scores": [s.quality_score for s in manifest.shots],
    }, indent=2))
    return 2 if manifest.human_review_required else 0


def _run_select_take_cli(args: argparse.Namespace, parser: argparse.ArgumentParser, abs_out_dir: str) -> int:
    """Switches a shot's active take from the non-destructive Take Bin (`<shot_index>:<take_id>`) and re-stitches."""
    raw_sel = str(args.select_take or "").strip()
    if ":" not in raw_sel:
        parser.error("--select-take must be formatted as '<shot_index>:<take_id>' (e.g., '1:take_2').")
    idx_str, take_id = raw_sel.split(":", 1)
    try:
        shot_idx = int(idx_str.strip())
    except ValueError:
        parser.error(f"Invalid shot index in --select-take: '{idx_str}'.")
    take_id = take_id.strip()

    mf_path = os.path.join(abs_out_dir, "run_manifest.json")
    if not os.path.exists(mf_path):
        parser.error(f"--select-take requires an existing run_manifest.json in {abs_out_dir}.")
    manifest = WorkflowManifest.model_validate_json(Path(mf_path).read_text(encoding="utf-8"))

    target_shot = next((s for s in manifest.shots if s.shot_index == shot_idx), None)
    if target_shot is None:
        parser.error(f"Shot #{shot_idx} not found in {mf_path}.")

    chosen_take = next((t for t in target_shot.takes if t.get("take_id") == take_id), None)
    take_video_path = chosen_take.get("video_path") if chosen_take else None
    if not take_video_path or not os.path.exists(take_video_path):
        fallback_p = os.path.join(abs_out_dir, f"shot_{shot_idx}_{take_id}.mp4")
        if os.path.exists(fallback_p):
            take_video_path = fallback_p
        else:
            parser.error(f"Take '{take_id}' for Shot #{shot_idx} not found in Take Bin or on disk.")

    canonical_clip = target_shot.video_path or os.path.join(abs_out_dir, f"shot_{shot_idx}.mp4")
    if os.path.abspath(take_video_path) != os.path.abspath(canonical_clip):
        shutil.copyfile(take_video_path, canonical_clip)
    target_shot.video_path = os.path.abspath(canonical_clip)
    target_shot.active_take_id = take_id
    if chosen_take and chosen_take.get("quality_score") is not None:
        target_shot.quality_score = float(chosen_take["quality_score"])
    if target_shot.first_frame_path:
        extract_first_frame(canonical_clip, target_shot.first_frame_path)
    if target_shot.last_frame_path:
        extract_last_frame(canonical_clip, target_shot.last_frame_path)

    valid_records = [r for r in manifest.shots if r.video_path and os.path.exists(r.video_path)]
    if valid_records:
        nominal_sec = sum(int(r.duration_sec or manifest.duration_per_shot_sec) for r in valid_records)
        target_stitched = manifest.stitched_video_path or os.path.join(abs_out_dir, f"output_stitched_{nominal_sec}s.mp4")
        resolved_xfade = args.crossfade if args.crossfade is not None else 0.08
        stitched_path, music_wav_p = asyncio.run(
            _stitch_and_master_async(
                valid_records=valid_records,
                output_dir=abs_out_dir,
                target_stitched=target_stitched,
                crossfade_seconds=resolved_xfade,
                enable_color_match=args.enable_color_match,
                film_grain=args.film_grain if args.film_grain != 0.0 else manifest.film_grain,
                edl=manifest.edl or None,
                enable_lyria_music=bool(args.enable_lyria_music or manifest.enable_lyria_music),
                music_prompt=args.music_prompt or manifest.music_prompt,
                voiceover_wav_path=manifest.voiceover_wav_path,
                music_wav_path=manifest.music_wav_path,
                dialogue_gain=args.dialogue_gain,
                ambience_gain=args.ambience_gain,
                music_gain=args.music_gain,
                normalize_lufs=not args.no_normalize_lufs,
                original_intent=manifest.original_intent,
            )
        )
        manifest.stitched_video_path = stitched_path
        manifest.stitched_duration_sec = round(get_video_duration(stitched_path), 2)
        if music_wav_p:
            manifest.music_wav_path = music_wav_p

    Path(mf_path).write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    print(json.dumps({
        "status": "take_selected",
        "shot_index": shot_idx,
        "active_take_id": take_id,
        "stitched_video_path": manifest.stitched_video_path,
        "stitched_duration_sec": manifest.stitched_duration_sec,
        "manifest_path": mf_path,
    }, indent=2))
    return 0


def _run_conform_1080p_cli(args: argparse.Namespace, parser: argparse.ArgumentParser, abs_out_dir: str) -> int:
    """Offline 360p/720p -> Online 1080p Conform of kept shots + re-stitch."""
    mf_path = os.path.join(abs_out_dir, "run_manifest.json")
    if not os.path.exists(mf_path):
        parser.error(f"--conform-1080p requires an existing run_manifest.json in {abs_out_dir}.")
    manifest = WorkflowManifest.model_validate_json(Path(mf_path).read_text(encoding="utf-8"))

    kept_indices = None
    if manifest.edl:
        kept_indices = {
            int(it["shot_index"])
            for it in manifest.edl
            if str(it.get("action", "KEEP")).upper() not in ("DROP", "REMOVE", "SKIP", "OMIT")
        }

    src_fallback = manifest.draft_resolution if manifest.draft_mode and manifest.draft_resolution else manifest.resolution
    if str(src_fallback).lower() in ("1080p", "4k"):
        src_fallback = "720p"

    gen_client = get_direct_genai_client(timeout_ms=DirectConfig.VIDEO_GEN_TIMEOUT_MS)
    conformed_count = 0
    for rec in manifest.shots:
        if kept_indices is not None and rec.shot_index not in kept_indices:
            continue
        active_take = next((t for t in rec.takes if t.get("take_id") == rec.active_take_id), None)
        src_path = (
            active_take.get("video_path")
            if (active_take and active_take.get("video_path") and os.path.exists(active_take["video_path"]))
            else rec.video_path
        )
        if not src_path or not os.path.exists(src_path):
            continue
        src_res = str((active_take.get("resolution") if active_take else None) or src_fallback or "360p").strip().lower()
        if src_res == "1080p":
            continue
        validate_upscale_transition(src_res, "1080p")
        up_bytes, telemetry = upscale_omni_clip_direct(
            Path(src_path).read_bytes(),
            target_resolution="1080p",
            source_resolution=src_res,
            return_telemetry=True,
            client=gen_client,
        )
        next_n = len(rec.takes) + 1
        take_id = f"take_{next_n}"
        take_path = os.path.join(abs_out_dir, f"shot_{rec.shot_index}_take_{next_n}.mp4")
        Path(take_path).write_bytes(up_bytes)
        canonical_clip = rec.video_path or os.path.join(abs_out_dir, f"shot_{rec.shot_index}.mp4")
        Path(canonical_clip).write_bytes(up_bytes)
        rec.video_path = os.path.abspath(canonical_clip)
        rec.takes.append({
            "take_id": take_id,
            "attempt": next_n,
            "video_path": os.path.abspath(take_path),
            "quality_score": rec.quality_score,
            "prompt": rec.prompt,
            "resolution": "1080p",
            "source": "conform",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        rec.active_take_id = take_id
        rec.upscale_sec = float(telemetry.get("upscale_sec", 0.0))
        rec.upscale_telemetry = telemetry
        if rec.first_frame_path:
            extract_first_frame(canonical_clip, rec.first_frame_path)
        if rec.last_frame_path:
            extract_last_frame(canonical_clip, rec.last_frame_path)
        conformed_count += 1

    manifest.resolution = "1080p"
    valid_records = [
        r for r in manifest.shots
        if r.video_path and os.path.exists(r.video_path) and (kept_indices is None or r.shot_index in kept_indices)
    ]
    if valid_records:
        target_stitched = os.path.join(abs_out_dir, "output_stitched_conform_1080p.mp4")
        resolved_xfade = args.crossfade if args.crossfade is not None else 0.08
        stitched_path, music_wav_p = asyncio.run(
            _stitch_and_master_async(
                valid_records=valid_records,
                output_dir=abs_out_dir,
                target_stitched=target_stitched,
                crossfade_seconds=resolved_xfade,
                enable_color_match=args.enable_color_match,
                film_grain=args.film_grain if args.film_grain != 0.0 else manifest.film_grain,
                edl=manifest.edl or None,
                enable_lyria_music=bool(args.enable_lyria_music or manifest.enable_lyria_music),
                music_prompt=args.music_prompt or manifest.music_prompt,
                voiceover_wav_path=manifest.voiceover_wav_path,
                music_wav_path=manifest.music_wav_path,
                dialogue_gain=args.dialogue_gain,
                ambience_gain=args.ambience_gain,
                music_gain=args.music_gain,
                normalize_lufs=not args.no_normalize_lufs,
                original_intent=manifest.original_intent,
            )
        )
        manifest.stitched_video_path = stitched_path
        manifest.stitched_duration_sec = round(get_video_duration(stitched_path), 2)
        if music_wav_p:
            manifest.music_wav_path = music_wav_p

    Path(mf_path).write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    print(json.dumps({
        "status": "conformed_1080p",
        "conformed_shots": conformed_count,
        "resolution": manifest.resolution,
        "stitched_video_path": manifest.stitched_video_path,
        "stitched_duration_sec": manifest.stitched_duration_sec,
        "manifest_path": mf_path,
    }, indent=2))
    return 0


def _run_scenes_cli(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    vision_profile: Optional[VisionProfileSpec],
) -> int:
    """Runs multi-scene `--scenes-json` validation or full production."""
    raw_scenes_doc = json.loads(Path(args.scenes_json).read_text(encoding="utf-8"))
    doc_style_bible: Optional[str] = None
    if isinstance(raw_scenes_doc, dict):
        intent_str = args.prompt.strip() or raw_scenes_doc.get("original_intent", "")
        raw_scenes_list = raw_scenes_doc.get("scenes", [])
        doc_style_bible = raw_scenes_doc.get("style_bible")
        if vision_profile is None and raw_scenes_doc.get("vision_profile"):
            vision_profile = VisionProfileSpec.model_validate(raw_scenes_doc["vision_profile"])
    else:
        intent_str = args.prompt.strip()
        raw_scenes_list = raw_scenes_doc
    scene_specs = [SceneSpec.model_validate(item) for item in raw_scenes_list]
    if not scene_specs:
        parser.error("--scenes-json contained zero scenes.")

    spec_check = validate_production_spec(
        scene_specs=scene_specs,
        default_mode=args.mode,
        default_duration=args.duration,
    )
    if args.check_spec:
        print(json.dumps(spec_check.model_dump(), indent=2))
        return 0 if spec_check.valid else 1

    multi_manifest = asyncio.run(
        run_multi_scene_pipeline_async(
            scenes=scene_specs,
            output_dir=args.output_dir,
            original_intent=intent_str,
            duration=args.duration,
            aspect_ratio=args.aspect_ratio,
            resolution=args.resolution,
            max_attempts=args.max_attempts,
            max_parallel_scenes=args.max_parallel_scenes,
            quality_threshold=args.quality_threshold,
            shot_crossfade_seconds=args.crossfade if args.crossfade is not None else 0.08,
            scene_crossfade_seconds=args.scene_crossfade,
            draft_mode=args.draft_mode,
            draft_resolution=args.draft_resolution,
            max_parallel_upscales=args.max_parallel_upscales,
            vision_profile=vision_profile,
            tts_model=args.tts_model,
            tts_voice=args.tts_voice,
            tts_style=args.tts_style,
            tts_language=args.tts_language,
            auto_approve=args.auto_approve,
            resume=args.resume,
            style_bible=args.style_bible or doc_style_bible,
            enable_color_match=args.enable_color_match,
            film_grain=args.film_grain,
            enable_lyria_music=bool(args.enable_lyria_music or (args.music_prompt and args.music_prompt.strip())),
            music_prompt=args.music_prompt,
            dialogue_gain=args.dialogue_gain,
            ambience_gain=args.ambience_gain,
            music_gain=args.music_gain,
            normalize_lufs=not args.no_normalize_lufs,
        )
    )
    print(json.dumps({
        "status": "human_review_required" if multi_manifest.human_review_required else "ok",
        "master_video_path": multi_manifest.master_video_path,
        "master_duration_sec": multi_manifest.master_duration_sec,
        "resolution": multi_manifest.resolution,
        "draft_mode": multi_manifest.draft_mode,
        "draft_resolution": multi_manifest.draft_resolution,
        "tts_model": multi_manifest.tts_model,
        "tts_voice": multi_manifest.tts_voice,
        "qa_contact_sheet_path": multi_manifest.qa_contact_sheet_path,
        "escalation_report_path": multi_manifest.escalation_report_path,
        "elapsed_sec": multi_manifest.elapsed_sec,
        "sum_scene_draft_and_avu_sec": multi_manifest.sum_scene_draft_and_avu_sec,
        "sum_scene_repair_sec": multi_manifest.sum_scene_repair_sec,
        "sum_scene_upscale_sec": multi_manifest.sum_scene_upscale_sec,
        "master_stitch_and_seam_audit_sec": multi_manifest.master_stitch_and_seam_audit_sec,
        "manifest_path": os.path.join(multi_manifest.output_dir, "run_manifest.json"),
        "scene_scores": [
            {
                "scene_id": s.scene_id,
                "elapsed_sec": s.elapsed_sec,
                "draft_and_avu_sec": s.draft_and_avu_sec,
                "interpolation_repair_sec": s.interpolation_repair_sec,
                "upscale_sec": s.upscale_sec,
                "shot_scores": [sh.quality_score for sh in s.shots],
                "repairs": len(s.interpolation_repairs),
                "scene_seam_score": (s.scene_seam_report or {}).get("score"),
            }
            for s in multi_manifest.scenes
        ],
        "master_score": (multi_manifest.master_seam_report or {}).get("score"),
    }, indent=2))
    return 2 if multi_manifest.human_review_required else 0


def _run_single_scene_cli(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    vision_profile: Optional[VisionProfileSpec],
) -> int:
    """Runs single-scene `--storyboard-json` or `--prompt` validation or production."""
    specs: Optional[List[ShotSpec]] = None
    doc_style_bible: Optional[str] = None
    if args.storyboard_json:
        raw_data = json.loads(Path(args.storyboard_json).read_text(encoding="utf-8"))
        if isinstance(raw_data, dict):
            doc_style_bible = raw_data.get("style_bible")
            raw_list = raw_data.get("shots") or raw_data.get("scenes") or []
        else:
            raw_list = raw_data
        specs = [ShotSpec.model_validate(item) for item in raw_list]

    if args.check_spec:
        if not specs:
            parser.error("--check-spec requires --storyboard-json or --scenes-json.")
        spec_check = validate_production_spec(
            storyboard_specs=specs,
            default_mode=args.mode,
            default_duration=args.duration,
            reference_paths=args.reference,
        )
        print(json.dumps(spec_check.model_dump(), indent=2))
        return 0 if spec_check.valid else 1

    prompt_text = args.prompt.strip()
    if not prompt_text and specs:
        prompt_text = " / ".join(s.description for s in specs)
    if not prompt_text:
        parser.error("Provide --prompt, --storyboard-json, or --scenes-json.")

    manifest = asyncio.run(
        run_standalone_pipeline_async(
            prompt=prompt_text,
            output_dir=args.output_dir,
            mode=args.mode,
            num_shots=args.shots,
            duration=args.duration,
            aspect_ratio=args.aspect_ratio,
            resolution=args.resolution,
            reference_paths=args.reference,
            voice_transcript=args.voice_transcript,
            storyboard_specs=specs,
            vision_profile=vision_profile,
            tts_model=args.tts_model,
            tts_voice=args.tts_voice,
            tts_style=args.tts_style,
            tts_language=args.tts_language,
            quality_threshold=args.quality_threshold,
            auto_approve=args.auto_approve,
            max_attempts=args.max_attempts,
            max_parallel=args.max_parallel,
            crossfade_seconds=args.crossfade,
            draft_mode=args.draft_mode,
            draft_resolution=args.draft_resolution,
            max_parallel_upscales=args.max_parallel_upscales,
            resume=args.resume,
            style_bible=args.style_bible or doc_style_bible,
            pause_after_preprod=args.pause_after_preprod,
            enable_color_match=args.enable_color_match,
            film_grain=args.film_grain,
            enable_lyria_music=bool(args.enable_lyria_music or (args.music_prompt and args.music_prompt.strip())),
            music_prompt=args.music_prompt,
            dialogue_gain=args.dialogue_gain,
            ambience_gain=args.ambience_gain,
            music_gain=args.music_gain,
            normalize_lufs=not args.no_normalize_lufs,
        )
    )
    if manifest.status == "awaiting_approval":
        print(json.dumps({
            "status": "awaiting_approval",
            "style_bible": manifest.style_bible,
            "location_plates": manifest.location_plates,
            "num_shots": manifest.num_shots,
            "manifest_path": os.path.join(manifest.output_dir, "run_manifest.json"),
        }, indent=2))
        return 0
    print(json.dumps({
        "status": "human_review_required" if manifest.human_review_required else "ok",
        "stitched_video_path": manifest.stitched_video_path,
        "stitched_duration_sec": manifest.stitched_duration_sec,
        "resolution": manifest.resolution,
        "draft_mode": manifest.draft_mode,
        "draft_resolution": manifest.draft_resolution,
        "tts_model": manifest.tts_model,
        "tts_voice": manifest.tts_voice,
        "qa_contact_sheet_path": manifest.qa_contact_sheet_path,
        "escalation_report_path": manifest.escalation_report_path,
        "elapsed_sec": manifest.elapsed_sec,
        "draft_and_avu_sec": manifest.draft_and_avu_sec,
        "upscale_sec": manifest.upscale_sec,
        "manifest_path": os.path.join(manifest.output_dir, "run_manifest.json"),
        "shot_scores": [s.quality_score for s in manifest.shots],
        "master_score": (manifest.master_seam_report or {}).get("score"),
    }, indent=2))
    return 2 if manifest.human_review_required else 0


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for `run_vidgen_workflow`."""
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    abs_out_dir = os.path.abspath(args.output_dir)
    os.makedirs(abs_out_dir, exist_ok=True)
    vision_profile = _load_optional_vision_profile(args.vision_json)

    if args.select_take:
        return _run_select_take_cli(args, parser, abs_out_dir)
    if args.conform_1080p:
        return _run_conform_1080p_cli(args, parser, abs_out_dir)
    if args.greenlight:
        return _run_greenlight_cli(args, parser, abs_out_dir, vision_profile)
    if args.stage == "plan":
        return _run_stage_plan(args, parser, abs_out_dir)
    if args.stage == "plates":
        return _run_stage_plates(args, parser, abs_out_dir, vision_profile)
    if args.scenes_json:
        return _run_scenes_cli(args, parser, vision_profile)
    return _run_single_scene_cli(args, parser, vision_profile)


if __name__ == "__main__":
    sys.exit(main())
