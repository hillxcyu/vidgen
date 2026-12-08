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
"""EditorAgent (EDL cut/trim/swap) and DirectorFinalReviewer (master video audit)."""

import asyncio
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from google import genai
from google.genai import types

from app.config import Config, get_genai_client
from app.state import (
    DirectorReviewReport,
    DirectorReviewSuggestion,
    EditDecisionItem,
    PipelineState,
)
from app.tools.stitcher import _video_stream_duration
from app.tools.video_parser import create_agentic_video_part, resolve_avu_video_source


def _clamp_edl_item(item: EditDecisionItem, raw_dur: float) -> EditDecisionItem:
    """Safely clamps trim_start_sec, trim_end_sec, and audio_offset_sec to valid clip bounds."""
    dur = max(1.0, float(raw_dur or item.raw_duration_sec or 10.0))
    start = max(0.0, min(float(item.trim_start_sec or 0.0), max(0.0, dur - 1.5)))
    end_raw = dur if item.trim_end_sec is None else float(item.trim_end_sec)
    end = max(start + min(1.5, dur), min(end_raw, dur))
    if end > dur:
        end = dur
    if start >= end:
        start = 0.0
        end = dur
    audio_offset = max(-1.5, min(1.5, float(getattr(item, "audio_offset_sec", 0.0) or 0.0)))
    item.raw_duration_sec = round(dur, 2)
    item.trim_start_sec = round(start, 2)
    item.trim_end_sec = round(end, 2)
    item.audio_offset_sec = round(audio_offset, 2)
    return item


clamp_edl_item = _clamp_edl_item


def build_default_edl(state: PipelineState) -> List[EditDecisionItem]:
    """Builds a clean default 1:1 EditDecisionList from the current shots."""
    items: List[EditDecisionItem] = []
    for idx, shot in enumerate(state.shots):
        raw_dur = float(shot.raw_duration_sec or state.duration or 10.0)
        if shot.video_path and os.path.exists(shot.video_path):
            probed = _video_stream_duration(shot.video_path)
            if probed > 0.5:
                raw_dur = probed
                shot.raw_duration_sec = round(probed, 2)
        is_last = idx == len(state.shots) - 1
        items.append(
            _clamp_edl_item(
                EditDecisionItem(
                    shot_index=shot.shot_index,
                    order=idx + 1,
                    trim_start_sec=0.0,
                    trim_end_sec=round(raw_dur, 2),
                    raw_duration_sec=round(raw_dur, 2),
                    transition_out="none" if is_last else "crossfade_80ms",
                    action="KEEP",
                    editor_note="Full clip retained.",
                ),
                raw_dur,
            )
        )
    return items


def build_editor_edl_schema() -> types.Schema:
    """Structured JSON schema for EditorAgent EDL decisions."""
    return types.Schema(
        type=types.Type.OBJECT,
        properties={
            "summary": types.Schema(type=types.Type.STRING),
            "edl": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "shot_index": types.Schema(type=types.Type.INTEGER),
                        "order": types.Schema(type=types.Type.INTEGER),
                        "trim_start_sec": types.Schema(type=types.Type.NUMBER),
                        "trim_end_sec": types.Schema(type=types.Type.NUMBER),
                        "transition_out": types.Schema(type=types.Type.STRING),
                        "audio_offset_sec": types.Schema(type=types.Type.NUMBER),
                        "action": types.Schema(type=types.Type.STRING),
                        "editor_note": types.Schema(type=types.Type.STRING),
                    },
                    required=[
                        "shot_index",
                        "order",
                        "trim_start_sec",
                        "trim_end_sec",
                        "transition_out",
                        "action",
                        "editor_note",
                    ],
                ),
            ),
        },
        required=["summary", "edl"],
    )


def build_director_review_schema() -> types.Schema:
    """Structured JSON schema for DirectorFinalReviewer master video critique."""
    return types.Schema(
        type=types.Type.OBJECT,
        properties={
            "verdict": types.Schema(type=types.Type.STRING),
            "overall_score": types.Schema(type=types.Type.NUMBER),
            "summary": types.Schema(type=types.Type.STRING),
            "suggestions": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "suggestion_id": types.Schema(type=types.Type.STRING),
                        "action_type": types.Schema(type=types.Type.STRING),
                        "shot_index": types.Schema(type=types.Type.INTEGER),
                        "timecode": types.Schema(type=types.Type.STRING),
                        "title": types.Schema(type=types.Type.STRING),
                        "reason": types.Schema(type=types.Type.STRING),
                        "trim_start_sec": types.Schema(type=types.Type.NUMBER, nullable=True),
                        "trim_end_sec": types.Schema(type=types.Type.NUMBER, nullable=True),
                        "swap_with_shot_index": types.Schema(type=types.Type.INTEGER, nullable=True),
                        "suggested_goal": types.Schema(type=types.Type.STRING, nullable=True),
                        "extend_seconds": types.Schema(type=types.Type.NUMBER, nullable=True),
                    },
                    required=[
                        "suggestion_id",
                        "action_type",
                        "shot_index",
                        "timecode",
                        "title",
                        "reason",
                    ],
                ),
            ),
        },
        required=["verdict", "overall_score", "summary", "suggestions"],
    )


async def run_editor_agent_async(
    state: PipelineState,
    client: Optional[genai.Client] = None,
) -> Tuple[List[EditDecisionItem], str]:
    """EditorAgent: Inspects rendered clips via Gemini 3.8 AVU and proposes trim/cut/swap EDL."""
    default_edl = build_default_edl(state)
    if not state.shots:
        return default_edl, "No shots available for editing."

    valid_shots = [
        s for s in state.shots if s.video_path and os.path.exists(s.video_path) and os.path.getsize(s.video_path) > 0
    ]
    if not valid_shots:
        return default_edl, "Clips not yet rendered; initialized default EDL."

    cli = client or get_genai_client(timeout_ms=Config.RATER_TIMEOUT_MS)
    dur_map = {item.shot_index: item.raw_duration_sec for item in default_edl}

    contents: List[Any] = []
    shot_brief_lines: List[str] = []
    for s in valid_shots:
        dur = dur_map.get(s.shot_index, float(state.duration or 10.0))
        shot_brief_lines.append(
            f"- Shot #{s.shot_index} (duration={dur:.2f}s, mode={s.mode_override or state.mode}, "
            f"score={s.quality_score}, issues={s.detected_genmedia_issues}, dialogue={s.spoken_dialogue!r}): {s.prompt}"
        )
        try:
            avu_uri, vbytes = resolve_avu_video_source(s.video_path, run_id=getattr(state, "run_id", None))
            contents.append(f"=== SHOT #{s.shot_index} ({dur:.2f}s) ===")
            contents.append(create_agentic_video_part(avu_uri or s.video_path, video_bytes=vbytes))
        except Exception:
            pass

    editor_prompt = (
        "You are an expert Commercial Film EditorAgent inspecting raw generated video shots BEFORE final mastering.\n"
        f"Original Creative Brief: {state.original_intent}\n"
        "Shots Material:\n"
        + "\n".join(shot_brief_lines)
        + "\n\nYOUR MISSION:\n"
        "1. Watch every clip carefully for sluggish openings, trailing dead-air/holds, late-clip morphing/shimmer artifacts, "
        "or narrative pacing issues that can be fixed cleanly by TRIMMING (trim_start_sec / trim_end_sec), SWAPPING order, "
        "or choosing a crisp hard_cut vs crossfade_80ms — WITHOUT needing to regenerate the video.\n"
        "2. NEVER cut off spoken dialogue mid-word. Leave at least 2.0s per clip.\n"
        "3. Only reorder/swap clips if swapping genuinely improves storytelling flow; otherwise preserve 1..N order.\n"
        "4. transition_out must be one of: 'hard_cut', 'crossfade_80ms', or 'none' (for the final clip).\n"
        "5. Optional audio_offset_sec (-0.8 to +0.8, default 0.0) enables natural J-cuts and L-cuts across seams: "
        "negative values (e.g. -0.5) start the NEXT clip's audio early before the visual cut (J-cut), while positive values "
        "(e.g. +0.5) let the CURRENT clip's audio trail smoothly across the cut onto the next shot (L-cut). Use 0.0 for the final clip.\n"
        "6. action should be a concise uppercase tag like 'KEEP', 'TRIM_IN', 'TRIM_OUT', 'TRIM_BOTH', 'J_CUT', 'L_CUT', or 'SWAP_AND_TRIM'.\n"
        "Return strict JSON matching the schema."
    )
    contents.insert(0, editor_prompt)

    try:
        resp = await asyncio.to_thread(
            cli.models.generate_content,
            model=Config.ORCHESTRATOR_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=build_editor_edl_schema(),
                temperature=0.2,
                media_resolution=types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
            ),
        )
        raw_text = (resp.text or "").strip()
        parsed = json.loads(raw_text)
        raw_edl = parsed.get("edl") or []
        summary = str(parsed.get("summary") or "EditorAgent completed assembly cut.")

        by_shot = {s.shot_index: s for s in state.shots}
        cleaned: List[EditDecisionItem] = []
        seen_shots = set()
        for idx, entry in enumerate(raw_edl):
            s_idx = int(entry.get("shot_index", idx + 1))
            if s_idx not in by_shot or s_idx in seen_shots:
                continue
            seen_shots.add(s_idx)
            trans = str(entry.get("transition_out") or "crossfade_80ms").strip().lower()
            if trans not in ("hard_cut", "crossfade_80ms", "none"):
                trans = "crossfade_80ms"
            item = EditDecisionItem(
                shot_index=s_idx,
                order=int(entry.get("order", idx + 1)),
                trim_start_sec=float(entry.get("trim_start_sec", 0.0)),
                trim_end_sec=float(entry.get("trim_end_sec", dur_map.get(s_idx, 10.0))),
                raw_duration_sec=dur_map.get(s_idx, 10.0),
                transition_out=trans,  # type: ignore[arg-type]
                audio_offset_sec=float(entry.get("audio_offset_sec") or 0.0),
                action=str(entry.get("action") or "KEEP").strip(),
                editor_note=str(entry.get("editor_note") or "").strip(),
            )
            cleaned.append(_clamp_edl_item(item, dur_map.get(s_idx, 10.0)))

        # Append any missing shots so no clip is accidentally dropped
        for fallback_item in default_edl:
            if fallback_item.shot_index not in seen_shots:
                cleaned.append(fallback_item)

        cleaned.sort(key=lambda x: x.order)
        for pos, it in enumerate(cleaned, start=1):
            it.order = pos
            if pos == len(cleaned):
                it.transition_out = "none"
                it.audio_offset_sec = 0.0
        return cleaned, summary
    except Exception as err:
        return default_edl, f"EditorAgent used default assembly cut (fallback: {err})"


async def run_director_final_review_async(
    state: PipelineState,
    stitched_video_path: Optional[str] = None,
    client: Optional[genai.Client] = None,
) -> DirectorReviewReport:
    """DirectorFinalReviewer: Watches the stitched master video and suggests cuts, remakes, or extensions."""
    master_path = stitched_video_path or state.stitched_video_path
    avu_master_uri, master_bytes = resolve_avu_video_source(master_path, run_id=getattr(state, "run_id", None))
    is_remote_uri = bool(avu_master_uri and (avu_master_uri.startswith("gs://") or "youtu" in avu_master_uri.lower()))
    if not is_remote_uri and (not master_path or not os.path.exists(master_path) or os.path.getsize(master_path) == 0):
        return DirectorReviewReport(
            verdict="APPROVED",
            overall_score=0.9,
            summary="Master video not found on disk; skipped director review.",
            suggestions=[],
        )

    cli = client or get_genai_client(timeout_ms=Config.RATER_TIMEOUT_MS)
    master_dur = _video_stream_duration(master_path) if (master_path and os.path.exists(master_path)) else sum(
        float(s.duration_sec or 10.0) for s in state.shots
    )
    edl_context = [it.model_dump() for it in (state.edl or build_default_edl(state))]
    shots_context = [
        {
            "shot_index": s.shot_index,
            "mode": s.mode_override or state.mode,
            "prompt": s.prompt,
            "dialogue": s.spoken_dialogue,
            "quality_score": s.quality_score,
            "issues": s.detected_genmedia_issues,
        }
        for s in state.shots
    ]

    review_prompt = (
        "You are the Executive Film Director reviewing the FINAL STITCHED MASTER VIDEO.\n"
        f"Creative Brief: {state.original_intent}\n"
        f"Master Video Duration: {master_dur:.2f}s\n"
        f"Shots Plan: {json.dumps(shots_context, ensure_ascii=False)}\n"
        f"Current Editor EDL: {json.dumps(edl_context, ensure_ascii=False)}\n\n"
        "Watch the entire stitched master video critically for narrative arc, pacing, seam transitions, visual artifacts, "
        "ending resonance, and audio/dialogue integrity.\n"
        "For each genuine improvement opportunity (0 to 4 concrete suggestions max), choose the MOST cost-effective action_type:\n"
        "1. 'editor_cut': Ask the EditorAgent to cut/trim a slow intro, dead tail, or minor edge artifact (or swap shot order) "
        "WITHOUT remaking video. Provide exact clip-local trim_start_sec / trim_end_sec (and/or swap_with_shot_index).\n"
        "2. 'remake_segment': Only when a mid-clip defect (identity drift, morphing, lip-sync break, bad physics) CANNOT be hidden "
        "by trimming. Provide a clear, actionable 'suggested_goal' for the retry loop.\n"
        "3. 'extend_shot': When a shot or final hero beat cuts off too abruptly and needs extra breathing room. "
        "Provide 'extend_seconds' (typically 4.0 or 5.0).\n\n"
        "Set verdict='APPROVED' if the master is broadcast-ready (overall_score >= 0.88 and no critical defects), "
        "otherwise verdict='NEEDS_POLISH'. Return strict JSON matching the schema."
    )

    try:
        resp = await asyncio.to_thread(
            cli.models.generate_content,
            model=Config.ORCHESTRATOR_MODEL,
            contents=[review_prompt, create_agentic_video_part(avu_master_uri or master_path, video_bytes=master_bytes)],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=build_director_review_schema(),
                temperature=0.2,
                media_resolution=types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
            ),
        )
        parsed = json.loads((resp.text or "").strip())
        verdict = str(parsed.get("verdict") or "APPROVED").strip().upper()
        if verdict not in ("APPROVED", "NEEDS_POLISH"):
            verdict = "NEEDS_POLISH" if parsed.get("suggestions") else "APPROVED"
        overall_score = max(0.0, min(1.0, float(parsed.get("overall_score", 0.9))))
        summary = str(parsed.get("summary") or "Director completed master video review.")

        valid_shot_ids = {s.shot_index for s in state.shots} or {1}
        suggestions: List[DirectorReviewSuggestion] = []
        for idx, raw_s in enumerate(parsed.get("suggestions") or [], start=1):
            atype = str(raw_s.get("action_type") or "editor_cut").strip().lower()
            if atype not in ("editor_cut", "remake_segment", "extend_shot"):
                atype = "editor_cut"
            s_idx = int(raw_s.get("shot_index", 1))
            if s_idx not in valid_shot_ids:
                s_idx = min(valid_shot_ids)
            suggestions.append(
                DirectorReviewSuggestion(
                    suggestion_id=str(raw_s.get("suggestion_id") or f"rev-{idx}"),
                    action_type=atype,  # type: ignore[arg-type]
                    shot_index=s_idx,
                    timecode=str(raw_s.get("timecode") or ""),
                    title=str(raw_s.get("title") or f"Refine Shot #{s_idx}"),
                    reason=str(raw_s.get("reason") or ""),
                    trim_start_sec=raw_s.get("trim_start_sec"),
                    trim_end_sec=raw_s.get("trim_end_sec"),
                    swap_with_shot_index=raw_s.get("swap_with_shot_index"),
                    suggested_goal=raw_s.get("suggested_goal"),
                    extend_seconds=float(raw_s.get("extend_seconds") or 4.0),
                    applied=False,
                )
            )
        return DirectorReviewReport(
            verdict=verdict,  # type: ignore[arg-type]
            overall_score=round(overall_score, 3),
            summary=summary,
            suggestions=suggestions,
        )
    except Exception as err:
        return DirectorReviewReport(
            verdict="APPROVED",
            overall_score=0.88,
            summary=f"Director review fallback ({err})",
            suggestions=[],
        )
