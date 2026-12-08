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
"""GA Agentic Video Processing (AVU) stateful chat and reference video style extraction."""

import base64
import json
import re
from typing import Any, Dict, List, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.config import Config, get_genai_client
from app.tools.video_parser import (
    create_agentic_video_part,
    extract_avu_usage_telemetry,
    resolve_avu_video_source,
)


class ReferenceVideoStyleReport(BaseModel):
    """Structured filmmaking style & pacing profile extracted from a reference video via GA AVU."""

    style_bible: str = Field(
        description=(
            "1-2 sentence locked visual style directive capturing exact medium/art style, "
            "color palette, lighting mood, and rendering texture."
        )
    )
    lighting_lens_note: str = Field(
        default="",
        description="Dominant lighting direction, color temperature, focal length, and camera movement feel.",
    )
    pacing_notes: str = Field(
        default="",
        description="Editing rhythm, average shot duration, cut tempo, and audio/music cadence.",
    )
    suggested_duration_sec: int = Field(
        default=30,
        ge=10,
        le=120,
        description="Recommended total video duration in seconds matching the reference rhythm.",
    )
    suggested_brief_addendum: str = Field(
        default="",
        description="Concise director cue snippet that can be appended to a Creative Brief.",
    )
    shot_rhythm: List[str] = Field(
        default_factory=list,
        description="Short beat-by-beat list of observed shot types & durations (e.g. '0-4s: Wide establishing push-in').",
    )


def _extract_interaction_text(interaction: Any) -> str:
    """Extracts assistant reply text from a GenAI Interactions API response."""
    if interaction is None:
        return ""
    for attr in ("output_text", "text"):
        val = getattr(interaction, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    outputs = getattr(interaction, "outputs", None) or getattr(interaction, "output", None)
    if isinstance(outputs, str) and outputs.strip():
        return outputs.strip()
    if isinstance(outputs, list):
        chunks: List[str] = []
        for item in outputs:
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("text"):
                    chunks.append(str(item["text"]))
            else:
                if getattr(item, "type", None) == "text" and getattr(item, "text", None):
                    chunks.append(str(item.text))
                elif getattr(item, "text", None):
                    chunks.append(str(item.text))
        if chunks:
            return "\n".join(chunks).strip()
    return ""


def chat_about_video_stateful(
    message: str,
    video_uri_or_path: Optional[str] = None,
    previous_interaction_id: Optional[str] = None,
    run_context: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
    model: Optional[str] = None,
    client: Optional[genai.Client] = None,
) -> Dict[str, Any]:
    """Runs multi-turn Director Chat over a video using GA Interactions API (`processing='agentic'`).

    - Turn 1 (`previous_interaction_id` is None): attaches the video (`gs://`, YouTube URL, or inline b64)
      with `"processing": "agentic"` and returns the new `interaction_id`.
    - Follow-up turns (`previous_interaction_id` is set): sends ONLY the follow-up message with
      `previous_interaction_id`, preserving full video context without reprocessing!
    - Falls back cleanly to `GenerateContent` with `media_processing='agentic'` if Interactions API
      raises an unsupported/transient error.
    """
    cfg = Config()
    target_model = model or cfg.ORCHESTRATOR_MODEL
    active_client = client or get_genai_client(timeout_ms=cfg.RATER_TIMEOUT_MS)

    sys_instr = (
        "You are the VidGen Supervising Film Director & Editor reviewing the active production video. "
        "Cite exact timestamps (e.g., 0:04–0:07), diagnose continuity/audio/pacing/style issues concretely, "
        "and recommend actionable next steps (Remake shot, EDL trim/J-cut, Conform to 1080p, or Color Match)."
    )
    ctx_prefix = ""
    if run_context and not previous_interaction_id:
        ctx_prefix = f"[Active Studio Context]\n{json.dumps(run_context, ensure_ascii=False)[:2000]}\n\n"
    user_text = f"{ctx_prefix}{message.strip()}"

    # 1. Follow-up turn via stateful Interactions API (ZERO video reprocessing!)
    if previous_interaction_id:
        try:
            interaction = active_client.interactions.create(
                model=target_model,
                input=user_text,
                previous_interaction_id=previous_interaction_id,
                system_instruction=sys_instr,
            )
            reply_text = _extract_interaction_text(interaction)
            new_id = getattr(interaction, "id", None) or previous_interaction_id
            if reply_text:
                return {
                    "reply": reply_text,
                    "interaction_id": str(new_id),
                    "reprocessed_video": False,
                    "backend": "interactions_avu_stateful",
                }
        except Exception as followup_err:
            print(f"[AVU Stateful Chat Notice] Follow-up turn fallback: {followup_err}")

    # 2. Initial turn (or recovery): resolve gs:// / YouTube URI first, else inline bytes
    resolved_uri, inline_bytes = (
        resolve_avu_video_source(video_uri_or_path, run_id=run_id)
        if video_uri_or_path
        else ("", None)
    )

    if resolved_uri or inline_bytes:
        try:
            if resolved_uri and (
                resolved_uri.startswith("gs://")
                or any(h in resolved_uri.lower() for h in ("youtube.com/", "youtu.be/"))
            ):
                video_input: Dict[str, Any] = {
                    "type": "video",
                    "uri": resolved_uri,
                    "mime_type": "video/mp4",
                    "processing": "agentic",
                }
            elif inline_bytes:
                video_input = {
                    "type": "video",
                    "data": base64.b64encode(inline_bytes).decode("ascii"),
                    "mime_type": "video/mp4",
                    "processing": "agentic",
                }
            else:
                video_input = {}

            if video_input:
                interaction = active_client.interactions.create(
                    model=target_model,
                    input=[video_input, {"type": "text", "text": user_text}],
                    system_instruction=sys_instr,
                )
                reply_text = _extract_interaction_text(interaction)
                new_id = getattr(interaction, "id", None)
                if reply_text:
                    return {
                        "reply": reply_text,
                        "interaction_id": str(new_id) if new_id else None,
                        "reprocessed_video": True,
                        "video_source": resolved_uri or "inline_bytes",
                        "backend": "interactions_avu_stateful",
                    }
        except Exception as init_err:
            print(f"[AVU Stateful Chat Notice] Interactions API fallback to GenerateContent: {init_err}")

    # 3. Fallback: GenerateContent with GA Agentic Video Processing
    contents: List[Any] = [f"{sys_instr}\n\n{user_text}"]
    if resolved_uri or inline_bytes:
        contents.insert(
            0,
            create_agentic_video_part(
                video_path_or_uri=resolved_uri or str(video_uri_or_path or ""),
                video_bytes=inline_bytes,
                media_processing=cfg.MEDIA_PROCESSING,
            ),
        )
    resp = active_client.models.generate_content(
        model=target_model,
        contents=contents,
    )
    return {
        "reply": (getattr(resp, "text", None) or "").strip() or "Unable to analyze video.",
        "interaction_id": None,
        "reprocessed_video": True,
        "video_source": resolved_uri or "inline_bytes",
        "backend": "generate_content_avu",
    }


def extract_style_from_reference_video(
    video_url_or_path: str,
    video_bytes: Optional[bytes] = None,
    model: Optional[str] = None,
    client: Optional[genai.Client] = None,
) -> Dict[str, Any]:
    """Analyzes a YouTube URL, `gs://` URI, or uploaded MP4 via GA AVU to extract a locked Style Bible & pacing."""
    cfg = Config()
    target_model = model or cfg.ORCHESTRATOR_MODEL
    active_client = client or get_genai_client(timeout_ms=cfg.RATER_TIMEOUT_MS)

    if video_bytes:
        resolved_uri, raw_bytes = video_url_or_path or "uploaded_reference.mp4", video_bytes
    else:
        resolved_uri, raw_bytes = resolve_avu_video_source(video_url_or_path)

    video_part = create_agentic_video_part(
        video_path_or_uri=resolved_uri,
        video_bytes=raw_bytes,
        media_processing=cfg.MEDIA_PROCESSING,
    )
    prompt = (
        "You are a Supervising Film Director & Cinematographer analyzing this reference video.\n"
        "Use Agentic Video Processing to inspect its visual medium/art style, color palette, lighting, "
        "lens/camera motion, shot durations, and editing rhythm.\n"
        "Extract a concise, reusable `style_bible` (1-2 sentences capturing exact visual medium, rendering texture, "
        "color palette, and lighting mood so an AI video generator can reproduce this exact look across every shot), "
        "plus `lighting_lens_note`, `pacing_notes`, `suggested_duration_sec` (10..120), `suggested_brief_addendum`, "
        "and `shot_rhythm`.\n"
        "Return strict JSON matching the schema."
    )
    resp = active_client.models.generate_content(
        model=target_model,
        contents=[video_part, prompt],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ReferenceVideoStyleReport,
            temperature=0.2,
        ),
    )
    raw_text = (getattr(resp, "text", None) or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw_text, re.DOTALL | re.IGNORECASE)
    if fence:
        raw_text = fence.group(1).strip()
    report = ReferenceVideoStyleReport.model_validate_json(raw_text)
    out = report.model_dump()
    out["telemetry"] = extract_avu_usage_telemetry(resp)
    out["video_source"] = resolved_uri
    return out
