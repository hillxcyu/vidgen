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

import os
import json
import base64
import inspect
import shutil
import urllib.request
import asyncio
import contextlib
from typing import Optional, List, Dict, Any
from collections.abc import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv

from a2a.server.tasks import InMemoryTaskStore
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService, Session
from google.genai import types as genai_types

from app.app_utils import services
from app.app_utils.a2a import attach_a2a_routes
from app.app_utils.reasoning_engine_adapter import attach_reasoning_engine_routes
from app.config import Config, get_genai_client
from app.state import PipelineState, VideoShot, StoryboardEntry, EditDecisionItem
from app.tools.video_parser import (
    extract_first_frame,
    extract_last_frame,
    extract_video_tail,
    trim_video_prefix,
    detect_seam_jump_cut,
    detect_r2v_first_frame_lock,
    decode_valid_image_b64,
)
from app.tools.omni_client import generate_omni_clip, build_omni_control_string
from app.tools.stitcher import stitch_videos, stitch_videos_with_edl, _video_stream_duration
from app.tools.gcs_storage import (
    save_run,
    get_saved_runs,
    delete_saved_run,
    persist_session_state,
    retrieve_session_state,
    gcs_uri_to_https_url,
    get_storage_client,
)
from app.agents.pipeline import (
    optimize_prompt,
    audit_prompt_health,
    evaluate_clip_quality,
    run_adk_agent,
    create_pipeline_agents,
    split_voice_transcript_across_shots,
    run_pre_production_async,
    run_production_loop_async,
    run_pipeline_async,
    regenerate_single_shot_async,
    extend_single_shot_async,
)
from app.agents.editor import (
    build_default_edl,
    run_editor_agent_async,
    run_director_final_review_async,
)

load_dotenv()

OUTPUT_DIR = os.path.abspath("./output")
os.makedirs(OUTPUT_DIR, exist_ok=True)

TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "index.html")
AGENT_DIR = os.path.dirname(os.path.abspath(__file__))

adk_session_service = InMemorySessionService()
session_subscribers: Dict[str, List[asyncio.Queue]] = {}
active_tasks: Dict[str, asyncio.Task] = {}


def get_session_subscribers(session_id: str) -> List[asyncio.Queue]:
    if session_id not in session_subscribers:
        session_subscribers[session_id] = []
    return session_subscribers[session_id]


def broadcast_log(session_id: str, event_data: Dict[str, Any], state_dict: Dict[str, Any]):
    logs = state_dict.setdefault("trajectory_logs", [])
    logs.append(event_data)
    if "step" in event_data:
        state_dict["step"] = event_data["step"]

    try:
        asyncio.create_task(asyncio.to_thread(persist_session_state, session_id, state_dict))
    except Exception:
        pass

    subscribers = session_subscribers.get(session_id, [])
    for q in list(subscribers):
        try:
            q.put_nowait(event_data)
        except Exception:
            pass


async def get_or_restore_adk_session(session_id: str) -> Optional[Session]:
    user_id = "xcyu"
    if hasattr(adk_session_service, "sessions"):
        direct_sess = adk_session_service.sessions.get("vidgen-omni", {}).get(user_id, {}).get(session_id)
        if direct_sess:
            return direct_sess

    session = None
    try:
        session = await adk_session_service.get_session(
            app_name="vidgen-omni",
            user_id=user_id,
            session_id=session_id
        )
    except Exception:
        session = None

    if not session:
        restored_state = await asyncio.to_thread(retrieve_session_state, session_id)
        if restored_state:
            session = await adk_session_service.create_session(
                app_name="vidgen-omni",
                user_id=user_id,
                session_id=session_id,
                state=restored_state
            )
            if hasattr(adk_session_service, "sessions"):
                session = adk_session_service.sessions.get("vidgen-omni", {}).get(user_id, {}).get(session.id) or session

    return session


async def _create_live_adk_session(
    state: Dict[str, Any],
    session_id: Optional[str] = None,
) -> Session:
    """Creates an ADK session and returns the live stored instance so in-place state mutations persist."""
    created = await adk_session_service.create_session(
        app_name="vidgen-omni",
        user_id="xcyu",
        session_id=session_id,
        state=state,
    )
    return (await get_or_restore_adk_session(created.id)) or created


class GenerateRequest(BaseModel):
    prompt: str
    num_shots: Optional[int] = None
    target_total_duration: Optional[int] = None
    mode: Optional[str] = "auto"
    aspect_ratio: Optional[str] = "16:9"
    resolution: Optional[str] = "720p"
    draft_mode: Optional[bool] = False
    draft_resolution: Optional[str] = "360p"
    duration: Optional[int] = 10
    max_attempts: Optional[int] = 2
    voice_transcript: Optional[str] = None
    tts_model: Optional[str] = "gemini-3.8-flash-tts"
    tts_voice: Optional[str] = "Kore"
    tts_style: Optional[str] = ""
    enable_tts_soundtrack: Optional[bool] = False
    enable_lyria_music: Optional[bool] = False
    music_prompt: Optional[str] = None
    reference_assets_b64: Optional[List[str]] = None
    reference_audio_b64: Optional[List[str]] = None
    auto_preprocess_refs: Optional[bool] = True
    auto_editor_cut: Optional[bool] = True
    auto_director_review: Optional[bool] = True
    pause_after_preprod: bool = False
    enable_color_match: bool = True
    film_grain: float = 0.0
    style_bible: Optional[str] = None
    storyboard: Optional[List[Dict[str, Any]]] = None
    run_id: Optional[str] = None
    session_id: Optional[str] = None


class GreenlightRequest(BaseModel):
    run_id: str
    session_id: Optional[str] = None
    style_bible: Optional[str] = None
    shots: Optional[List[Dict[str, Any]]] = None
    enable_color_match: bool = True
    film_grain: float = 0.0
    draft_mode: bool = False
    resolution: str = "720p"
    aspect_ratio: str = "16:9"
    enable_tts_soundtrack: bool = False
    enable_lyria_music: bool = False
    music_prompt: Optional[str] = None


class RegenerateAnchorRequest(BaseModel):
    run_id: Optional[str] = None
    asset_id: str
    label: str
    description: str = ""
    category: str = "character"
    style_bible: Optional[str] = None
    derived_from_asset_id: Optional[str] = None


class SelectTakeRequest(BaseModel):
    run_id: str
    shot_index: int
    take_id: str
    edl: Optional[List[Dict[str, Any]]] = None
    enable_color_match: bool = True
    film_grain: float = 0.0


class ConformRequest(BaseModel):
    run_id: str
    target_resolution: str = "1080p"
    enable_color_match: bool = True
    film_grain: float = 0.0


class ShotRegenerateRequest(BaseModel):
    run_id: Optional[str] = None
    session_id: Optional[str] = None
    shot_index: int
    goal: str = ""
    prompt: Optional[str] = None
    spoken_dialogue: Optional[str] = None
    mode_override: Optional[str] = None
    max_attempts: Optional[int] = 3
    draft_mode: Optional[bool] = False
    draft_resolution: Optional[str] = "360p"
    resolution: Optional[str] = "720p"
    aspect_ratio: Optional[str] = "16:9"
    duration: Optional[int] = 10
    mode: Optional[str] = None
    tts_model: Optional[str] = "gemini-3.8-flash-tts"
    tts_voice: Optional[str] = "Kore"
    tts_style: Optional[str] = ""
    enable_tts_soundtrack: Optional[bool] = False
    enable_lyria_music: Optional[bool] = False
    music_prompt: Optional[str] = None
    reference_assets_b64: Optional[List[str]] = None
    reference_audio_b64: Optional[List[str]] = None
    shots: Optional[List[Dict[str, Any]]] = None
    original_intent: Optional[str] = None


class AgentChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    image_b64: Optional[str] = None
    run_context: Optional[Dict[str, Any]] = None
    video_url: Optional[str] = None
    previous_interaction_id: Optional[str] = None
    run_id: Optional[str] = None
    use_video_avu: bool = True


class ReferenceVideoAnalyzeRequest(BaseModel):
    video_url: Optional[str] = None
    video_b64: Optional[str] = None


class ReferencePreprocessRequest(BaseModel):
    reference_assets_b64: List[str]
    max_refs: Optional[int] = 6


class EditorAutoRequest(BaseModel):
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    original_intent: Optional[str] = ""
    shots: Optional[List[Dict[str, Any]]] = None
    duration: Optional[int] = 10


class EDLApplyRequest(BaseModel):
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    edl: List[Dict[str, Any]]
    shots: Optional[List[Dict[str, Any]]] = None
    enable_color_match: bool = True
    film_grain: float = 0.0


class DirectorReviewRequest(BaseModel):
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    original_intent: Optional[str] = ""
    stitched_video: Optional[str] = None
    shots: Optional[List[Dict[str, Any]]] = None
    edl: Optional[List[Dict[str, Any]]] = None


class ShotExtendRequest(BaseModel):
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    shot_index: int
    extend_seconds: float = 4.0
    goal: str = ""
    original_intent: Optional[str] = ""
    aspect_ratio: Optional[str] = "16:9"
    resolution: Optional[str] = "720p"
    shots: Optional[List[Dict[str, Any]]] = None
    edl: Optional[List[Dict[str, Any]]] = None


class ResumePipelineRequest(BaseModel):
    run_id: str
    max_attempts: Optional[int] = None
    draft_mode: Optional[bool] = None


class AudioTTSRequest(BaseModel):
    text: str
    voice_name: Optional[str] = "Kore"
    language_code: Optional[str] = None
    style: Optional[str] = ""
    model_name: Optional[str] = "gemini-3.8-flash-tts"
    run_id: Optional[str] = None


class AudioLyriaRequest(BaseModel):
    prompt: str
    negative_prompt: Optional[str] = "vocals, singing, speech, distortion, harsh noise"
    seed: Optional[int] = None
    run_id: Optional[str] = None


class AudioMixRequest(BaseModel):
    run_id: Optional[str] = None
    session_id: Optional[str] = None
    stitched_video: Optional[str] = None
    voiceover_audio_url: Optional[str] = None
    music_audio_url: Optional[str] = None
    video_audio_volume: float = 0.35
    voiceover_volume: float = 1.0
    music_volume: float = 0.28
    duck_music_under_vo: bool = True
    dialogue_gain: float = 1.0
    ambience_gain: float = 0.85
    music_gain: float = 0.35
    normalize_lufs: bool = True


@contextlib.asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    from app.agent import app as adk_app
    from app.agent import root_agent

    runner = Runner(
        app=adk_app,
        session_service=services.get_session_service(),
        artifact_service=services.get_artifact_service(),
    )
    fastapi_app.state.runner = runner
    fastapi_app.state.agent_app_name = adk_app.name

    try:
        await attach_a2a_routes(
            fastapi_app,
            agent=root_agent,
            runner=runner,
            task_store=InMemoryTaskStore(),
            rpc_path=f"/a2a/{adk_app.name}",
        )
    except Exception as e:
        print(f"[A2A Notice]: {e}")

    yield


AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
otel_to_cloud = os.environ.get(
    "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY", ""
).lower() in ("true", "1")
allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",") if os.getenv("ALLOW_ORIGINS") else None
)

app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=otel_to_cloud,
    lifespan=lifespan,
)
app.title = "vidgen-omni"
app.description = "API for interacting with the vidgen-omni multi-agent video generator"
app.mount("/output", StaticFiles(directory=OUTPUT_DIR), name="output")
attach_reasoning_engine_routes(app)


def format_artifact_for_adk_ui(artifact: Any, artifact_name: str) -> dict:
    """Format artifact Part into the inlineData/mimeType structure expected by ADK Debug UI."""
    mime_type = "video/mp4" if artifact_name.endswith(".mp4") else "application/octet-stream"
    b64_data = ""

    if hasattr(artifact, "inline_data") and artifact.inline_data and getattr(artifact.inline_data, "data", None):
        mime_type = getattr(artifact.inline_data, "mime_type", None) or mime_type
        raw = artifact.inline_data.data
        b64_data = base64.b64encode(raw).decode("utf-8") if isinstance(raw, bytes) else str(raw)
    elif hasattr(artifact, "text") and artifact.text:
        mime_type = "text/plain"
        b64_data = base64.b64encode(artifact.text.encode("utf-8")).decode("utf-8")
    elif hasattr(artifact, "file_data") and artifact.file_data and getattr(artifact.file_data, "file_uri", None):
        mime_type = getattr(artifact.file_data, "mime_type", None) or mime_type
        uri = artifact.file_data.file_uri

        candidates = [
            uri,
            os.path.join(OUTPUT_DIR, os.path.basename(artifact_name)),
            os.path.join("/tmp/vidgen_output", os.path.basename(artifact_name)),
        ]
        found_bytes = None
        for c in candidates:
            if c and os.path.exists(c) and os.path.isfile(c):
                try:
                    with open(c, "rb") as fp:
                        found_bytes = fp.read()
                    break
                except Exception:
                    pass

        if found_bytes is None and uri.startswith(("http://", "https://")):
            try:
                with urllib.request.urlopen(uri, timeout=10) as resp:
                    found_bytes = resp.read()
            except Exception as e:
                print(f"[Artifact Fetch Warning]: {e}")

        if found_bytes:
            b64_data = base64.b64encode(found_bytes).decode("utf-8")
        else:
            b64_data = base64.b64encode(uri.encode("utf-8")).decode("utf-8")
            mime_type = "text/plain"

    return {
        "mimeType": mime_type,
        "data": b64_data,
        "inlineData": {
            "mimeType": mime_type,
            "data": b64_data,
        },
        "fileData": {
            "fileUri": getattr(artifact.file_data, "file_uri", "") if hasattr(artifact, "file_data") and artifact.file_data else "",
            "mimeType": mime_type,
        } if hasattr(artifact, "file_data") and artifact.file_data else None,
        "text": artifact.text if hasattr(artifact, "text") and artifact.text else None,
    }


def attach_enhanced_artifact_routes(fastapi_app: FastAPI) -> None:
    """Register enhanced artifact routes for ADK Debug UI compatibility."""
    for r in list(fastapi_app.routes):
        path = getattr(r, "path", "")
        if "/artifacts/{artifact_name:path}/versions/{version_id}" in path or path.endswith("/artifacts/{artifact_name:path}"):
            if "GET" in getattr(r, "methods", []):
                try:
                    fastapi_app.routes.remove(r)
                except ValueError:
                    pass

    @fastapi_app.get(
        "/apps/{app_name}/users/{user_id}/sessions/{session_id}/artifacts/{artifact_name:path}/versions/{version_id}"
    )
    async def load_artifact_version_enhanced(
        app_name: str,
        user_id: str,
        session_id: str,
        artifact_name: str,
        version_id: str,
    ):
        version: int | None = None
        if version_id != "latest":
            try:
                version = int(version_id)
            except ValueError:
                raise HTTPException(status_code=422, detail="Invalid version ID") from None

        artifact_svc = services.get_artifact_service()
        artifact = await artifact_svc.load_artifact(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
            filename=artifact_name,
            version=version,
        )
        if not artifact:
            raise HTTPException(status_code=404, detail="Artifact not found")

        return format_artifact_for_adk_ui(artifact, artifact_name)

    @fastapi_app.get(
        "/apps/{app_name}/users/{user_id}/sessions/{session_id}/artifacts/{artifact_name:path}"
    )
    async def load_artifact_latest_enhanced(
        app_name: str,
        user_id: str,
        session_id: str,
        artifact_name: str,
    ):
        return await load_artifact_version_enhanced(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
            artifact_name=artifact_name,
            version_id="latest",
        )


attach_enhanced_artifact_routes(app)

# Remove default ADK root routes so our Studio UI handles the root URL
for r in list(app.routes):
    if getattr(r, "path", None) in ["/", "/index.html"]:
        try:
            app.routes.remove(r)
        except ValueError:
            pass

# Mount ADK Debug & Chat UI at /adk
import google.adk.cli.fast_api as adk_fast_api
from pathlib import Path
adk_browser_dist = Path(adk_fast_api.__file__).parent.resolve() / "browser"
if adk_browser_dist.exists():
    app.mount("/adk", StaticFiles(directory=str(adk_browser_dist), html=True), name="adk")


@app.get("/", response_class=HTMLResponse)
@app.get("/index.html", response_class=HTMLResponse)
@app.get("/studio", response_class=HTMLResponse)
async def read_root():
    if os.path.exists(TEMPLATE_PATH):
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse(content="<h1>vidgen-omni Web Studio UI</h1>")


@app.post("/api/pipeline/start")
@app.post("/api/pipeline/generate")
async def start_pipeline_endpoint(req: GenerateRequest):
    session_id = req.session_id

    existing_session = None
    if session_id and session_id not in ["undefined", "null", ""]:
        existing_session = await get_or_restore_adk_session(session_id)

    if not existing_session:
        initial_state = {
            "original_intent": req.prompt,
            "num_shots": req.num_shots or (max(1, min(8, (req.target_total_duration + 9) // 10)) if req.target_total_duration else 3),
            "target_total_duration": req.target_total_duration,
            "mode": req.mode or "auto",
            "aspect_ratio": req.aspect_ratio or "16:9",
            "resolution": req.resolution or "720p",
            "draft_mode": bool(req.draft_mode),
            "draft_resolution": req.draft_resolution or "360p",
            "duration": req.duration or 10,
            "max_attempts": req.max_attempts or 2,
            "voice_transcript": req.voice_transcript,
            "tts_model": req.tts_model or "gemini-3.8-flash-tts",
            "tts_voice": req.tts_voice or "Kore",
            "tts_style": req.tts_style or "",
            "enable_tts_soundtrack": bool(req.enable_tts_soundtrack),
            "enable_lyria_music": bool(req.enable_lyria_music),
            "music_prompt": req.music_prompt,
            "reference_assets_b64": req.reference_assets_b64 or [],
            "reference_audio_b64": req.reference_audio_b64 or [],
            "auto_preprocess_refs": True if req.auto_preprocess_refs is None else bool(req.auto_preprocess_refs),
            "auto_editor_cut": True if req.auto_editor_cut is None else bool(req.auto_editor_cut),
            "auto_director_review": True if req.auto_director_review is None else bool(req.auto_director_review),
            "pause_after_preprod": bool(req.pause_after_preprod),
            "enable_color_match": True if req.enable_color_match is None else bool(req.enable_color_match),
            "film_grain": float(req.film_grain or 0.0),
            "style_bible": req.style_bible,
            "storyboard": req.storyboard or [],
            "target_run_id": req.run_id,
            "status": "running",
            "step": 0,
            "trajectory_logs": [],
            "result": None
        }
        adk_session = await _create_live_adk_session(
            state=initial_state,
            session_id=session_id if session_id and session_id not in ["undefined", "null", ""] else None,
        )
        session_id = adk_session.id
    else:
        adk_session = existing_session

    if session_id not in active_tasks or active_tasks[session_id].done():
        task = asyncio.create_task(run_adk_pipeline_background(adk_session))
        active_tasks[session_id] = task

    return {
        "session_id": session_id,
        "status": adk_session.state.get("status", "running"),
        "step": adk_session.state.get("step", 0)
    }


@app.post("/api/pipeline/stop/{session_id}")
async def stop_pipeline_endpoint(session_id: str):
    session = await get_or_restore_adk_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="ADK Session not found")

    task = active_tasks.get(session_id)
    if task and not task.done():
        task.cancel()

    session.state["status"] = "stopped"
    broadcast_log(session_id, {
        'step': 0,
        'agent': 'OrchestratorAgent',
        'action': 'PIPELINE_STOPPED',
        'details': {'status': 'stopped', 'message': 'Pipeline execution manually terminated by user.'}
    }, session.state)

    await asyncio.to_thread(persist_session_state, session_id, session.state)

    return {
        "session_id": session_id,
        "status": "stopped",
        "message": "Pipeline execution terminated successfully."
    }


def _mark_orphaned_session_if_needed(session: Session) -> bool:
    """Marks a GCS-restored 'running' session as 'interrupted' if no live background task exists."""
    if session.state.get("status") != "running":
        return False
    task = active_tasks.get(session.id)
    if task is not None and not task.done():
        return False
    session.state["status"] = "interrupted"
    session.state["error"] = "Previous server instance recycled before completion. Please re-run or edit individual shots."
    logs = session.state.setdefault("trajectory_logs", [])
    if not logs or logs[-1].get("action") != "PIPELINE_INTERRUPTED":
        logs.append({
            "step": session.state.get("step", 0),
            "agent": "OrchestratorAgent",
            "action": "PIPELINE_INTERRUPTED",
            "details": {"error": session.state["error"]},
        })
    try:
        asyncio.create_task(asyncio.to_thread(persist_session_state, session.id, session.state))
    except Exception:
        pass
    return True


@app.get("/api/pipeline/session/{session_id}")
async def get_adk_session_status(session_id: str):
    session = await get_or_restore_adk_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="ADK Session not found")
    _mark_orphaned_session_if_needed(session)
    return {
        "session_id": session.id,
        "status": session.state.get("status", "unknown"),
        "step": session.state.get("step", 0),
        "trajectory_logs": session.state.get("trajectory_logs", []),
        "result": session.state.get("result"),
        "request_data": {
            "prompt": session.state.get("original_intent"),
            "num_shots": session.state.get("num_shots"),
            "mode": session.state.get("mode"),
            "aspect_ratio": session.state.get("aspect_ratio"),
            "resolution": session.state.get("resolution"),
            "draft_mode": session.state.get("draft_mode", False),
            "duration": session.state.get("duration")
        }
    }


@app.get("/api/pipeline/stream/{session_id}")
async def stream_adk_pipeline(session_id: str):
    session = await get_or_restore_adk_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="ADK Session not found")
    _mark_orphaned_session_if_needed(session)

    async def event_generator():
        queue = asyncio.Queue()
        subscribers = get_session_subscribers(session_id)
        subscribers.append(queue)

        try:
            historical_logs = session.state.get("trajectory_logs", [])
            for log_item in list(historical_logs):
                yield f"data: {json.dumps(log_item)}\n\n"

            while session.state.get("status") == "running":
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    yield f"data: {json.dumps(event)}\n\n"
                    if event.get("action") in [
                        "COMPLETE_PIPELINE",
                        "PIPELINE_FAILED",
                        "PIPELINE_STOPPED",
                        "PIPELINE_INTERRUPTED",
                        "AWAITING_GREENLIGHT",
                    ]:
                        break
                except asyncio.TimeoutError:
                    yield f": keepalive\n\n"

        finally:
            if queue in subscribers:
                subscribers.remove(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _serialize_shot(
    s: VideoShot,
    default_duration: int = 10,
    ts_bust: Optional[int] = None,
) -> Dict[str, Any]:
    """Serializes a VideoShot including Take Bin dailies and blocking/lighting metadata."""
    bust_q = f"?v={ts_bust}" if ts_bust else ""
    has_local = bool(s.video_path and os.path.exists(s.video_path))
    takes_list: List[Dict[str, Any]] = []
    for t in (getattr(s, "takes", None) or []):
        takes_list.append(t.model_dump() if hasattr(t, "model_dump") else dict(t))
    return {
        "shot_index": s.shot_index,
        "prompt": s.prompt,
        "screenwriting": s.screenwriting or s.prompt,
        "spoken_dialogue": s.spoken_dialogue,
        "evaluation_criteria": s.evaluation_criteria,
        "mode_override": s.mode_override,
        "mode_rationale": s.mode_rationale,
        "duration_sec": s.duration_sec,
        "screen_direction": getattr(s, "screen_direction", None),
        "lighting_lens_note": getattr(s, "lighting_lens_note", None),
        "location_id": getattr(s, "location_id", None),
        "asset_ids": list(s.asset_ids or []),
        "raw_duration_sec": s.raw_duration_sec or float(s.duration_sec or default_duration or 10),
        "quality_score": s.quality_score,
        "detected_genmedia_issues": list(s.detected_genmedia_issues or []),
        "transcript_wer": s.transcript_wer,
        "edit_goal": s.edit_goal,
        "takes": takes_list,
        "active_take_id": getattr(s, "active_take_id", None),
        "video_path": f"/output/shot_{s.shot_index}.mp4{bust_q}" if has_local else None,
        "video_url": f"/output/shot_{s.shot_index}.mp4{bust_q}" if has_local else None,
        "frame_path": f"/output/shot_{s.shot_index}_last_frame.png{bust_q}",
        "frame_url": f"/output/shot_{s.shot_index}_last_frame.png{bust_q}",
        "status": s.status,
    }


def _serialize_asset(a: Any) -> Dict[str, Any]:
    """Serializes a ReferenceAsset without raw base64 payload."""
    return {
        "asset_id": a.asset_id,
        "label": a.label,
        "category": a.category,
        "description": a.description,
        "source": a.source,
        "derived_from_asset_id": a.derived_from_asset_id,
        "preview_url": a.preview_url,
    }


def _call_stitch_videos_with_edl(
    clip_map: Dict[int, str],
    edl_items: List[Dict[str, Any]],
    output_path: str,
    enable_color_match: bool = True,
    film_grain: float = 0.0,
) -> str:
    """Calls `stitch_videos_with_edl`, passing color-match/grain kwargs only when supported."""
    sig = inspect.signature(stitch_videos_with_edl)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    extra: Dict[str, Any] = {}
    if accepts_kwargs or "enable_color_match" in params:
        extra["enable_color_match"] = bool(enable_color_match)
    if accepts_kwargs or "film_grain" in params:
        extra["film_grain"] = float(film_grain or 0.0)
    return stitch_videos_with_edl(clip_map, edl_items, output_path, **extra)


def _call_mix_soundtrack_into_video(
    video_path: str,
    output_path: str,
    voiceover_wav_path: Optional[str],
    music_wav_path: Optional[str],
    video_audio_volume: float,
    voiceover_volume: float,
    music_volume: float,
    duck_music_under_vo: bool,
    dialogue_gain: float = 1.0,
    ambience_gain: float = 0.85,
    music_gain: float = 0.35,
    normalize_lufs: bool = True,
) -> str:
    """Calls `mix_soundtrack_into_video`, passing 3-stem/LUFS kwargs only when supported."""
    from app.tools.audio_studio import mix_soundtrack_into_video

    sig = inspect.signature(mix_soundtrack_into_video)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    extra: Dict[str, Any] = {}
    if accepts_kwargs or "dialogue_gain" in params:
        extra["dialogue_gain"] = float(dialogue_gain)
    if accepts_kwargs or "ambience_gain" in params:
        extra["ambience_gain"] = float(ambience_gain)
    if accepts_kwargs or "music_gain" in params:
        extra["music_gain"] = float(music_gain)
    if accepts_kwargs or "normalize_lufs" in params:
        extra["normalize_lufs"] = bool(normalize_lufs)
    return mix_soundtrack_into_video(
        video_path,
        output_path,
        voiceover_wav_path,
        music_wav_path,
        video_audio_volume,
        voiceover_volume,
        music_volume,
        duck_music_under_vo,
        **extra,
    )


async def run_adk_pipeline_background(adk_session: Session):
    """Unified background worker delegating directly to app.agents.pipeline.run_pipeline_async."""
    state_dict = adk_session.state
    session_id = adk_session.id
    prompt = state_dict.get("original_intent", "")
    shots = state_dict.get("num_shots", 3)
    mode = state_dict.get("mode", "i2v_chaining")
    aspect_ratio = state_dict.get("aspect_ratio", "16:9")
    resolution = state_dict.get("resolution", "720p")
    draft_mode = bool(state_dict.get("draft_mode", False))
    draft_resolution = state_dict.get("draft_resolution", "360p")
    duration = state_dict.get("duration", 10)
    max_attempts = state_dict.get("max_attempts", 2)
    voice_transcript = state_dict.get("voice_transcript")
    tts_model = state_dict.get("tts_model", "gemini-3.8-flash-tts")
    tts_voice = state_dict.get("tts_voice", "Kore")
    tts_style = state_dict.get("tts_style", "")
    reference_assets_b64 = state_dict.get("reference_assets_b64", [])
    reference_audio_b64 = state_dict.get("reference_audio_b64", [])
    raw_storyboard = state_dict.get("storyboard", [])
    target_run_id = state_dict.get("target_run_id") or session_id

    action_step_map: Dict[str, int] = {
        "INITIATE_PIPELINE": 1,
        "PREPROCESS_REFERENCES": 1,
        "PLAN_SHOT_ASSETS": 1,
        "EXPAND_SCRIPT": 2,
        "GENERATE_STORYBOARD": 3,
        "OPTIMIZE_PROMPT": 4,
        "AUDIT_PROMPT": 5,
        "SYNTHESIZE_TTS": 5,
        "RENDER_CLIP": 6,
        "VERIFY_R2V_SCENE_OPENING": 6,
        "VERIFY_SEAM_CONTINUITY": 6,
        "EVALUATE_QUALITY": 7,
        "EXTRACT_TERMINAL_FRAME": 8,
        "EXTRACT_VIDEO_TAIL": 8,
        "UPSCALE_SHOT": 8,
        "EDITOR_CUT_EDL": 9,
        "STITCHING_CLIPS": 9,
        "CONCATENATE_CLIPS": 9,
        "EVALUATE_MASTER_SEAMS": 9,
        "DIRECTOR_FINAL_REVIEW": 9,
        "EXTEND_SHOT": 6,
    }

    try:
        client = get_genai_client()
        num_shots = max(1, min(10, shots or 3))
        valid_mode = (
            mode
            if mode in ["auto", "reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts"]
            else "auto"
        )
        parsed_sb: List[StoryboardEntry] = []
        if isinstance(raw_storyboard, list) and raw_storyboard:
            for idx, sb_item in enumerate(raw_storyboard[:num_shots]):
                if isinstance(sb_item, dict):
                    parsed_sb.append(
                        StoryboardEntry(
                            scene_number=sb_item.get("scene_number", idx + 1),
                            description=sb_item.get("description", f"Scene {idx + 1}"),
                            camera_angle=sb_item.get("camera_angle", "medium"),
                            spoken_dialogue=sb_item.get("spoken_dialogue"),
                            evaluation_criteria=sb_item.get(
                                "evaluation_criteria",
                                "Check character identity lock, smooth motion, and object persistence.",
                            ),
                            mode_override=sb_item.get("mode_override"),
                        )
                    )

        pipeline_state = PipelineState(
            run_id=target_run_id,
            original_intent=prompt,
            num_shots=num_shots,
            target_total_duration=state_dict.get("target_total_duration"),
            mode=valid_mode,
            aspect_ratio=aspect_ratio or "16:9",
            resolution=resolution or "720p",
            draft_mode=draft_mode,
            draft_resolution=draft_resolution or "360p",
            duration=duration or 10,
            max_attempts=max_attempts or 2,
            voice_transcript=voice_transcript,
            tts_model=tts_model or "gemini-3.8-flash-tts",
            tts_voice=tts_voice or "Kore",
            tts_style=tts_style or "",
            enable_tts_soundtrack=bool(state_dict.get("enable_tts_soundtrack", False)),
            enable_lyria_music=bool(state_dict.get("enable_lyria_music", False)),
            music_prompt=state_dict.get("music_prompt"),
            reference_assets_b64=reference_assets_b64,
            reference_audio_b64=reference_audio_b64,
            auto_preprocess_refs=bool(state_dict.get("auto_preprocess_refs", True)),
            auto_editor_cut=bool(state_dict.get("auto_editor_cut", True)),
            auto_director_review=bool(state_dict.get("auto_director_review", True)),
            pause_after_preprod=bool(state_dict.get("pause_after_preprod", False)),
            enable_color_match=bool(state_dict.get("enable_color_match", True)),
            film_grain=float(state_dict.get("film_grain", 0.0) or 0.0),
            style_bible=state_dict.get("style_bible") or None,
            storyboard=parsed_sb,
        )

        def _serialize_pipeline_shots_and_assets(ps: PipelineState) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
            s_data = [_serialize_shot(s, default_duration=duration) for s in ps.shots]
            a_lib = [_serialize_asset(a) for a in (ps.asset_library or [])]
            return s_data, a_lib

        def _schedule_autosave(checkpoint_status: str = "in_progress") -> None:
            try:
                s_data, a_lib = _serialize_pipeline_shots_and_assets(pipeline_state)
                edl_ser = [it.model_dump() for it in (pipeline_state.edl or [])]
                asyncio.create_task(
                    asyncio.to_thread(
                        save_run,
                        run_id=target_run_id,
                        original_intent=prompt,
                        num_shots=num_shots,
                        mode=valid_mode,
                        stitched_video_path=pipeline_state.stitched_video_path,
                        shots=s_data,
                        trajectory_logs=state_dict.get("trajectory_logs", []),
                        voice_transcript=voice_transcript,
                        aspect_ratio=aspect_ratio,
                        resolution=resolution,
                        duration=duration,
                        output_dir=OUTPUT_DIR,
                        master_quality_report=pipeline_state.master_quality_report,
                        status=checkpoint_status,
                        asset_library=a_lib,
                        edl=edl_ser,
                        director_review_report=pipeline_state.director_review_report,
                        style_bible=pipeline_state.style_bible,
                    )
                )
            except Exception as auto_err:
                print(f"[Autosave Notice]: {auto_err}")

        def _on_pipeline_event(ev: Dict[str, Any]) -> None:
            action = ev.get("action", "PIPELINE_EVENT")
            agent = ev.get("agent", "OrchestratorAgent")
            step_num = action_step_map.get(action, state_dict.get("step", 1))
            details = ev.get("details")
            if details is None and isinstance(ev.get("state"), dict):
                t_logs = ev["state"].get("trajectory_logs") or []
                if t_logs:
                    details = t_logs[-1].get("details", {})
            broadcast_log(
                session_id,
                {
                    "step": step_num,
                    "agent": agent,
                    "action": action,
                    "details": details or {},
                },
                state_dict,
            )
            # Incremental GCS autosave after anchors, storyboard, each completed shot, EDL, and director review
            if action in ("PLAN_SHOT_ASSETS", "GENERATE_STORYBOARD", "EVALUATE_QUALITY", "UPSCALE_SHOT", "EDITOR_CUT_EDL", "DIRECTOR_FINAL_REVIEW"):
                _schedule_autosave("in_progress")

        if pipeline_state.pause_after_preprod:
            pipeline_state = await run_pre_production_async(
                pipeline_state,
                output_dir=OUTPUT_DIR,
                client=client,
                event_callback=_on_pipeline_event,
                is_stopped=lambda: state_dict.get("status") == "stopped",
            )
            if state_dict.get("status") == "stopped":
                _schedule_autosave("interrupted")
                return

            sb_by_num = {sb.scene_number: sb for sb in (pipeline_state.storyboard or [])}
            if not pipeline_state.shots and pipeline_state.storyboard:
                pipeline_state.shots = [
                    VideoShot(
                        shot_index=sb.scene_number,
                        prompt=f"{sb.camera_angle} shot: {sb.description}",
                        screenwriting=f"{sb.camera_angle} shot: {sb.description}",
                        spoken_dialogue=sb.spoken_dialogue,
                        evaluation_criteria=sb.evaluation_criteria,
                        mode_override=sb.mode_override,
                        mode_rationale=sb.mode_rationale,
                        duration_sec=max(4, min(15, int(sb.duration_sec or duration or 10))),
                        raw_duration_sec=float(max(4, min(15, int(sb.duration_sec or duration or 10)))),
                        screen_direction=getattr(sb, "screen_direction", None),
                        lighting_lens_note=getattr(sb, "lighting_lens_note", None),
                        location_id=getattr(sb, "location_id", None),
                        asset_ids=list(sb.asset_ids or []),
                        status="awaiting_approval",
                    )
                    for sb in pipeline_state.storyboard
                ]
            else:
                for sh in pipeline_state.shots:
                    sh.status = "awaiting_approval"
                    sb_match = sb_by_num.get(sh.shot_index)
                    if sb_match is not None:
                        if not getattr(sh, "screen_direction", None):
                            sh.screen_direction = getattr(sb_match, "screen_direction", None)
                        if not getattr(sh, "lighting_lens_note", None):
                            sh.lighting_lens_note = getattr(sb_match, "lighting_lens_note", None)
                        if not getattr(sh, "location_id", None):
                            sh.location_id = getattr(sb_match, "location_id", None)

            shots_data, asset_lib_serialized = _serialize_pipeline_shots_and_assets(pipeline_state)
            saved_entry = await asyncio.to_thread(
                save_run,
                run_id=target_run_id,
                original_intent=prompt,
                num_shots=len(shots_data) or num_shots,
                mode=valid_mode,
                stitched_video_path=None,
                shots=shots_data,
                trajectory_logs=state_dict.get("trajectory_logs", []),
                voice_transcript=voice_transcript,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration=duration,
                output_dir=OUTPUT_DIR,
                status="awaiting_approval",
                asset_library=asset_lib_serialized,
                style_bible=pipeline_state.style_bible,
            )
            greenlight_details = {
                "run_id": target_run_id,
                "session_id": session_id,
                "status": "awaiting_approval",
                "style_bible": pipeline_state.style_bible,
                "shots": saved_entry.get("shots") or shots_data,
                "asset_library": saved_entry.get("asset_library") or asset_lib_serialized,
            }
            state_dict["status"] = "awaiting_approval"
            state_dict["result"] = greenlight_details
            broadcast_log(
                session_id,
                {
                    "step": 2,
                    "agent": "DirectorAgent",
                    "action": "AWAITING_GREENLIGHT",
                    "details": greenlight_details,
                },
                state_dict,
            )
            return

        pipeline_state = await run_pipeline_async(
            pipeline_state,
            output_dir=OUTPUT_DIR,
            client=client,
            event_callback=_on_pipeline_event,
            is_stopped=lambda: state_dict.get("status") == "stopped",
        )

        completed_shots = [s for s in pipeline_state.shots if s.status == "completed" and s.video_path]
        if state_dict.get("status") != "stopped" and pipeline_state.stitched_video_path and completed_shots:
            if reference_assets_b64:
                decoded_ref = decode_valid_image_b64(reference_assets_b64[0])
                if decoded_ref:
                    try:
                        with open(os.path.join(OUTPUT_DIR, "reference_anchor.png"), "wb") as rf:
                            rf.write(decoded_ref[0])
                    except Exception:
                        pass
            for s in pipeline_state.shots:
                if s.video_path and os.path.exists(s.video_path):
                    try:
                        await asyncio.to_thread(
                            extract_first_frame,
                            s.video_path,
                            os.path.join(OUTPUT_DIR, f"shot_{s.shot_index}_first_frame.png"),
                        )
                    except Exception:
                        pass

            stitched_filename = os.path.basename(pipeline_state.stitched_video_path)
            shots_data, asset_lib_serialized = _serialize_pipeline_shots_and_assets(pipeline_state)

            stitched_dur = _video_stream_duration(pipeline_state.stitched_video_path) if pipeline_state.stitched_video_path else 0.0
            final_dur_str = f"{stitched_dur:.1f}s" if stitched_dur > 0.5 else f"{len(completed_shots) * 10}s"
            edl_serialized = [it.model_dump() for it in (pipeline_state.edl or build_default_edl(pipeline_state))]
            result_summary = {
                "status": "completed",
                "run_id": target_run_id,
                "mode": valid_mode,
                "draft_mode": draft_mode,
                "draft_resolution": draft_resolution,
                "resolution": resolution,
                "style_bible": pipeline_state.style_bible,
                "stitched_video": f"/output/{stitched_filename}",
                "stitched_video_url": f"/output/{stitched_filename}",
                "stitched_video_path": f"/output/{stitched_filename}",
                "final_duration": final_dur_str,
                "shots": shots_data,
                "edl": edl_serialized,
                "asset_library": asset_lib_serialized,
                "master_quality_report": pipeline_state.master_quality_report,
                "director_review_report": pipeline_state.director_review_report,
            }
            saved_entry = await asyncio.to_thread(
                save_run,
                run_id=target_run_id,
                original_intent=prompt,
                num_shots=num_shots,
                mode=valid_mode,
                stitched_video_path=pipeline_state.stitched_video_path,
                shots=shots_data,
                trajectory_logs=state_dict.get("trajectory_logs", []),
                voice_transcript=voice_transcript,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration=duration,
                output_dir=OUTPUT_DIR,
                master_quality_report=pipeline_state.master_quality_report,
                status="completed",
                asset_library=asset_lib_serialized,
                edl=edl_serialized,
                director_review_report=pipeline_state.director_review_report,
                style_bible=pipeline_state.style_bible,
            )
            if saved_entry.get("stitched_video_url"):
                result_summary["stitched_video"] = saved_entry["stitched_video_url"]
                result_summary["stitched_video_url"] = saved_entry["stitched_video_url"]
                result_summary["shots"] = saved_entry.get("shots") or shots_data
                result_summary["asset_library"] = saved_entry.get("asset_library") or asset_lib_serialized

            state_dict["status"] = "completed"
            state_dict["result"] = result_summary

            broadcast_log(
                session_id,
                {
                    "step": 9,
                    "agent": "OrchestratorAgent",
                    "action": "COMPLETE_PIPELINE",
                    "details": result_summary,
                },
                state_dict,
            )
        elif state_dict.get("status") == "stopped":
            _schedule_autosave("interrupted")

    except Exception as e:
        import traceback
        traceback.print_exc()
        _schedule_autosave("interrupted")
        state_dict["status"] = "failed"
        state_dict["error"] = str(e)
        broadcast_log(
            session_id,
            {
                "step": 0,
                "agent": "OrchestratorAgent",
                "action": "PIPELINE_FAILED",
                "details": {"error": str(e)},
            },
            state_dict,
        )


def _ensure_local_shot_clip(shot_meta: Dict[str, Any], shot_idx: int) -> Optional[str]:
    """Ensures an existing shot MP4 is available on disk in OUTPUT_DIR (downloading from GCS if needed)."""
    local_path = os.path.join(OUTPUT_DIR, f"shot_{shot_idx}.mp4")
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        return local_path
    src_url = str(shot_meta.get("video_url") or shot_meta.get("video_path") or "")
    if src_url.startswith("/output/"):
        cand = os.path.join(OUTPUT_DIR, os.path.basename(src_url.split("?")[0]))
        if os.path.exists(cand) and os.path.getsize(cand) > 0:
            return cand
    if src_url.startswith("gs://"):
        try:
            without = src_url[5:]
            bname, bpath = without.split("/", 1)
            sc = get_storage_client()
            sc.bucket(bname).blob(bpath).download_to_filename(local_path)
            if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
                return local_path
        except Exception as dl_err:
            print(f"[ShotRegenerate] GCS download fallback warning for shot {shot_idx}: {dl_err}")
    return local_path if os.path.exists(local_path) else None


async def run_shot_regenerate_background(adk_session: Session):
    """Background worker for single-shot goal-driven edit/regenerate + re-stitch."""
    state_dict = adk_session.state
    session_id = adk_session.id
    shot_index = int(state_dict.get("shot_index", 1))
    goal = str(state_dict.get("goal", "") or "")
    target_run_id = state_dict.get("target_run_id") or session_id
    max_attempts = max(1, min(5, int(state_dict.get("max_attempts", 3) or 3)))
    draft_mode = bool(state_dict.get("draft_mode", False))
    draft_resolution = state_dict.get("draft_resolution") or "360p"
    resolution = state_dict.get("resolution") or "720p"
    aspect_ratio = state_dict.get("aspect_ratio") or "16:9"
    duration = int(state_dict.get("duration") or 10)
    mode = state_dict.get("mode") or "auto"
    valid_mode = mode if mode in ["auto", "reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts"] else "auto"

    action_step_map: Dict[str, int] = {
        "OPTIMIZE_PROMPT": 4,
        "AUDIT_PROMPT": 5,
        "SYNTHESIZE_TTS": 5,
        "RENDER_CLIP": 6,
        "VERIFY_R2V_SCENE_OPENING": 6,
        "VERIFY_SEAM_CONTINUITY": 6,
        "EVALUATE_QUALITY": 7,
        "UPSCALE_SHOT": 8,
        "STITCHING_CLIPS": 9,
        "CONCATENATE_CLIPS": 9,
        "EVALUATE_MASTER_SEAMS": 9,
    }

    try:
        client = get_genai_client()
        raw_shots: List[Dict[str, Any]] = list(state_dict.get("shots") or [])
        saved_style_bible: Optional[str] = state_dict.get("style_bible")
        if not raw_shots or not saved_style_bible:
            saved = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR)
            matched = next((r for r in saved if r.get("run_id") == target_run_id), None)
            if matched:
                if not raw_shots:
                    raw_shots = list(matched.get("shots") or [])
                if not state_dict.get("original_intent"):
                    state_dict["original_intent"] = matched.get("original_intent", "")
                if not saved_style_bible:
                    saved_style_bible = matched.get("style_bible")

        from app.state import ShotTake

        video_shots: List[VideoShot] = []
        for idx, sm in enumerate(raw_shots):
            s_idx = int(sm.get("shot_index", idx + 1))
            local_p = await asyncio.to_thread(_ensure_local_shot_clip, sm, s_idx)
            s_prompt = sm.get("prompt", f"Shot {s_idx}")
            s_dialogue = sm.get("spoken_dialogue")
            s_mode_ov = sm.get("mode_override")
            s_goal = sm.get("edit_goal")
            if s_idx == shot_index:
                if state_dict.get("override_prompt"):
                    s_prompt = state_dict["override_prompt"]
                if state_dict.get("override_dialogue") is not None:
                    s_dialogue = state_dict["override_dialogue"]
                if state_dict.get("override_mode") is not None:
                    s_mode_ov = state_dict["override_mode"] or None
                if goal:
                    s_goal = goal
            takes_models = [
                t if isinstance(t, ShotTake) else ShotTake(
                    take_id=str(t.get("take_id") or f"take_{ti + 1}"),
                    attempt=int(t.get("attempt") or 1),
                    video_path=t.get("video_path"),
                    video_url=t.get("video_url"),
                    quality_score=t.get("quality_score"),
                    prompt=str(t.get("prompt") or ""),
                    resolution=str(t.get("resolution") or "720p"),
                    source=t.get("source") if t.get("source") in ("auto", "remake", "conform", "extend") else "auto",
                    created_at=t.get("created_at"),
                )
                for ti, t in enumerate(sm.get("takes") or [])
                if isinstance(t, (dict, ShotTake))
            ]
            video_shots.append(
                VideoShot(
                    shot_index=s_idx,
                    prompt=s_prompt,
                    screenwriting=sm.get("screenwriting") or s_prompt,
                    spoken_dialogue=s_dialogue,
                    evaluation_criteria=sm.get("evaluation_criteria"),
                    mode_override=s_mode_ov if s_mode_ov in ("reference", "i2v_chaining", "video_extend", "tpvg_tts") else None,
                    duration_sec=max(4, min(15, int(sm.get("duration_sec") or duration or 10))),
                    screen_direction=sm.get("screen_direction"),
                    lighting_lens_note=sm.get("lighting_lens_note"),
                    location_id=sm.get("location_id"),
                    asset_ids=list(sm.get("asset_ids") or sm.get("used_asset_ids") or []),
                    video_path=local_p,
                    quality_score=sm.get("quality_score"),
                    detected_genmedia_issues=list(sm.get("detected_genmedia_issues") or []),
                    transcript_wer=sm.get("transcript_wer"),
                    edit_goal=s_goal,
                    takes=takes_models,
                    active_take_id=sm.get("active_take_id"),
                    status="pending" if s_idx == shot_index else sm.get("status", "completed"),
                )
            )

        if not any(s.shot_index == shot_index for s in video_shots):
            video_shots.append(
                VideoShot(
                    shot_index=shot_index,
                    prompt=state_dict.get("override_prompt") or state_dict.get("original_intent") or f"Shot {shot_index}",
                    spoken_dialogue=state_dict.get("override_dialogue"),
                    mode_override=state_dict.get("override_mode") if state_dict.get("override_mode") in ("reference", "i2v_chaining", "video_extend") else None,
                    edit_goal=goal or None,
                    status="pending",
                )
            )

        pipeline_state = PipelineState(
            original_intent=state_dict.get("original_intent") or f"Edit Shot #{shot_index}",
            num_shots=len(video_shots),
            mode=valid_mode,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            draft_mode=draft_mode,
            draft_resolution=draft_resolution,
            duration=duration,
            max_attempts=max_attempts,
            voice_transcript=" ".join(s.spoken_dialogue for s in video_shots if s.spoken_dialogue) or None,
            tts_model=state_dict.get("tts_model") or "gemini-3.8-flash-tts",
            tts_voice=state_dict.get("tts_voice") or "Kore",
            tts_style=state_dict.get("tts_style") or "",
            reference_assets_b64=state_dict.get("reference_assets_b64") or [],
            reference_audio_b64=state_dict.get("reference_audio_b64") or [],
            style_bible=saved_style_bible,
            shots=video_shots,
        )

        broadcast_log(
            session_id,
            {
                "step": 4,
                "agent": "OrchestratorAgent",
                "action": "REGENERATE_SHOT_START",
                "details": {
                    "shot_index": shot_index,
                    "goal": goal,
                    "max_attempts": max_attempts,
                    "draft_mode": draft_mode,
                },
            },
            state_dict,
        )

        def _on_event(ev: Dict[str, Any]) -> None:
            action = ev.get("action", "PIPELINE_EVENT")
            agent = ev.get("agent", "OrchestratorAgent")
            step_num = action_step_map.get(action, state_dict.get("step", 4))
            broadcast_log(
                session_id,
                {"step": step_num, "agent": agent, "action": action, "details": ev.get("details") or {}},
                state_dict,
            )

        pipeline_state = await regenerate_single_shot_async(
            state=pipeline_state,
            shot_index=shot_index,
            goal=goal,
            output_dir=OUTPUT_DIR,
            client=client,
            event_callback=_on_event,
            is_stopped=lambda: state_dict.get("status") == "stopped",
        )

        if state_dict.get("status") != "stopped":
            ts_bust = int(asyncio.get_event_loop().time() * 1000)
            stitched_fn = os.path.basename(pipeline_state.stitched_video_path) if pipeline_state.stitched_video_path else f"output_stitched_{len(pipeline_state.shots) * 10}s.mp4"
            shots_data = [_serialize_shot(s, default_duration=duration, ts_bust=ts_bust) for s in pipeline_state.shots]
            result_summary = {
                "status": "completed",
                "run_id": target_run_id,
                "edited_shot_index": shot_index,
                "edit_goal": goal,
                "draft_mode": draft_mode,
                "resolution": resolution,
                "stitched_video": f"/output/{stitched_fn}?v={ts_bust}",
                "stitched_video_url": f"/output/{stitched_fn}?v={ts_bust}",
                "stitched_video_path": f"/output/{stitched_fn}?v={ts_bust}",
                "final_duration": f"{len(shots_data) * 10}s",
                "shots": shots_data,
                "master_quality_report": pipeline_state.master_quality_report,
            }
            state_dict["status"] = "completed"
            state_dict["result"] = result_summary
            broadcast_log(
                session_id,
                {"step": 9, "agent": "OrchestratorAgent", "action": "COMPLETE_PIPELINE", "details": result_summary},
                state_dict,
            )
            if pipeline_state.stitched_video_path and os.path.exists(pipeline_state.stitched_video_path):
                await asyncio.to_thread(
                    save_run,
                    run_id=target_run_id,
                    original_intent=pipeline_state.original_intent,
                    num_shots=len(shots_data),
                    mode=valid_mode,
                    stitched_video_path=pipeline_state.stitched_video_path,
                    shots=shots_data,
                    trajectory_logs=state_dict.get("trajectory_logs", []),
                    voice_transcript=pipeline_state.voice_transcript,
                    aspect_ratio=aspect_ratio,
                    resolution=resolution,
                    duration=duration,
                    output_dir=OUTPUT_DIR,
                    master_quality_report=pipeline_state.master_quality_report,
                )
    except Exception as e:
        import traceback
        traceback.print_exc()
        state_dict["status"] = "failed"
        state_dict["error"] = str(e)
        broadcast_log(
            session_id,
            {"step": 0, "agent": "OrchestratorAgent", "action": "PIPELINE_FAILED", "details": {"error": str(e)}},
            state_dict,
        )


@app.post("/api/pipeline/shot/regenerate")
async def regenerate_shot_endpoint(req: ShotRegenerateRequest):
    """Starts a single-shot goal-driven generate->eval->retry loop and returns an SSE session_id."""
    initial_state = {
        "target_run_id": req.run_id or req.session_id,
        "shot_index": req.shot_index,
        "goal": req.goal,
        "override_prompt": req.prompt,
        "override_dialogue": req.spoken_dialogue,
        "override_mode": req.mode_override,
        "max_attempts": req.max_attempts or 3,
        "draft_mode": bool(req.draft_mode),
        "draft_resolution": req.draft_resolution or "360p",
        "resolution": req.resolution or "720p",
        "aspect_ratio": req.aspect_ratio or "16:9",
        "duration": req.duration or 10,
        "mode": req.mode or "i2v_chaining",
        "tts_model": req.tts_model or "gemini-3.8-flash-tts",
        "tts_voice": req.tts_voice or "Kore",
        "tts_style": req.tts_style or "",
        "reference_assets_b64": req.reference_assets_b64 or [],
        "reference_audio_b64": req.reference_audio_b64 or [],
        "shots": req.shots or [],
        "original_intent": req.original_intent or "",
        "status": "running",
        "step": 4,
        "trajectory_logs": [],
        "result": None,
    }
    adk_session = await _create_live_adk_session(state=initial_state)
    task = asyncio.create_task(run_shot_regenerate_background(adk_session))
    active_tasks[adk_session.id] = task
    return {
        "session_id": adk_session.id,
        "shot_index": req.shot_index,
        "status": "running",
    }


@app.post("/api/video/analyze-reference")
async def analyze_reference_video_endpoint(req: ReferenceVideoAnalyzeRequest):
    """Analyzes a YouTube URL, gs:// URI, or uploaded MP4 via GA AVU to extract a locked Style Bible & pacing."""
    from app.tools.avu_session import extract_style_from_reference_video

    video_url = (req.video_url or "").strip()
    video_bytes: Optional[bytes] = None
    if req.video_b64:
        raw_b64 = req.video_b64.split(",", 1)[-1].strip()
        try:
            video_bytes = base64.b64decode(raw_b64)
        except Exception as err:
            raise HTTPException(status_code=400, detail=f"Invalid base64 video payload: {err}")
    if not video_url and not video_bytes:
        raise HTTPException(status_code=400, detail="Provide a reference video_url (YouTube / gs://) or video_b64.")

    try:
        report = await asyncio.to_thread(
            extract_style_from_reference_video,
            video_url_or_path=video_url,
            video_bytes=video_bytes,
        )
        return {"status": "ok", **report}
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Reference video AVU analysis failed: {err}")


@app.post("/api/agent/chat")
async def agent_chat_endpoint(req: AgentChatRequest):
    """Direct interactive chat with the ADK `vidgen_orchestrator` or stateful GA AVU video session."""
    if req.use_video_avu and (req.video_url or req.previous_interaction_id):
        import uuid
        from app.tools.avu_session import chat_about_video_stateful

        try:
            avu_res = await asyncio.to_thread(
                chat_about_video_stateful,
                message=req.message,
                video_uri_or_path=req.video_url,
                previous_interaction_id=req.previous_interaction_id,
                run_context=req.run_context,
                run_id=req.run_id,
            )
            return {
                "session_id": req.session_id or str(uuid.uuid4()),
                "reply": avu_res.get("reply", ""),
                "interaction_id": avu_res.get("interaction_id"),
                "reprocessed_video": avu_res.get("reprocessed_video", False),
                "backend": avu_res.get("backend", "interactions_avu_stateful"),
                "tool_calls": [],
                "media_urls": [],
            }
        except Exception as avu_err:
            print(f"[AgentChat AVU Fallback]: {avu_err}")

    from app.agent import app as adk_app

    user_id = "xcyu"
    chat_session_id = req.session_id if (req.session_id and req.session_id not in ("null", "undefined", "")) else None
    existing = None
    if chat_session_id:
        try:
            existing = await adk_session_service.get_session(
                app_name=adk_app.name,
                user_id=user_id,
                session_id=chat_session_id,
            )
        except Exception:
            existing = None

    if not existing:
        existing = await adk_session_service.create_session(
            app_name=adk_app.name,
            user_id=user_id,
            session_id=chat_session_id,
        )
    chat_session_id = existing.id

    runner = Runner(app=adk_app, session_service=adk_session_service)
    parts: List[genai_types.Part] = []
    if req.image_b64:
        decoded = decode_valid_image_b64(req.image_b64)
        if decoded:
            parts.append(genai_types.Part.from_bytes(data=decoded[0], mime_type=decoded[1]))

    prompt_text = req.message.strip()
    if req.run_context:
        ctx_json = json.dumps(req.run_context, ensure_ascii=False)[:2500]
        prompt_text = f"[Active Studio Context]\n{ctx_json}\n\n[User Message]\n{prompt_text}"
    parts.append(genai_types.Part.from_text(text=prompt_text))
    user_content = genai_types.Content(role="user", parts=parts)

    reply_chunks: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    media_urls: List[str] = []

    try:
        async for event in runner.run_async(
            user_id=user_id,
            session_id=chat_session_id,
            new_message=user_content,
        ):
            author = getattr(event, "author", "vidgen_orchestrator")
            content = getattr(event, "content", None)
            if not content or not getattr(content, "parts", None):
                continue
            for p in content.parts:
                fc = getattr(p, "function_call", None)
                if fc is not None:
                    tool_calls.append({"agent": author, "tool": getattr(fc, "name", "tool")})
                txt = getattr(p, "text", None)
                if txt and author != "user":
                    reply_chunks.append(txt)
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Agent chat error: {err}") from err

    reply_text = "\n\n".join(c.strip() for c in reply_chunks if c and c.strip()) or "(Agent completed without text output.)"
    import re as _re
    for m in _re.findall(r"(?:/output/|/api/gcs/)[^\s\"')]+", reply_text):
        if m not in media_urls:
            media_urls.append(m)

    return {
        "session_id": chat_session_id,
        "reply": reply_text,
        "tool_calls": tool_calls,
        "media_urls": media_urls,
    }


@app.post("/api/references/preprocess")
async def preprocess_references_endpoint(req: ReferencePreprocessRequest):
    """On-demand Nano Banana reference preprocessing: isolates `#FFFFFF` background & splits multi-object photos."""
    from app.tools.reference_prep import preprocess_reference_assets_async

    if not req.reference_assets_b64:
        raise HTTPException(status_code=400, detail="Provide at least one reference image.")
    prepared = await preprocess_reference_assets_async(
        reference_assets_b64=req.reference_assets_b64,
        output_dir=OUTPUT_DIR,
        max_refs=max(1, min(6, int(req.max_refs or 6))),
    )
    return {
        "status": "ok",
        "input_count": len(req.reference_assets_b64),
        "output_count": len(prepared),
        "items": [p.model_dump() for p in prepared],
    }


def _download_gcs_blob_to_local(bucket_name: str, blob_path: str, local_target: str) -> Optional[str]:
    """Downloads a GCS blob to `local_target` if it exists; returns local path or None."""
    try:
        sc = get_storage_client()
        if not sc:
            return None
        blob = sc.bucket(bucket_name).blob(blob_path.lstrip("/"))
        if not blob.exists():
            return None
        os.makedirs(os.path.dirname(os.path.abspath(local_target)), exist_ok=True)
        data = blob.download_as_bytes()
        if not data:
            return None
        with open(local_target, "wb") as fp:
            fp.write(data)
        return local_target
    except Exception:
        return None


def _resolve_local_media_path(
    raw_url_or_path: Optional[str],
    fallback_filename: str,
    run_id: Optional[str] = None,
) -> Optional[str]:
    """Resolves a local path, `/output/...`, `/api/gcs/...`, `https://storage.googleapis.com/...`,
    or GCS `showcase/{run_id}/{fallback_filename}` into a local file in OUTPUT_DIR."""
    from app.tools.gcs_storage import get_default_bucket_name

    local_target = os.path.join(OUTPUT_DIR, fallback_filename)
    if raw_url_or_path:
        clean = str(raw_url_or_path).split("?", 1)[0].strip()
        if os.path.isabs(clean) and os.path.exists(clean) and os.path.getsize(clean) > 0:
            return clean
        if clean.startswith("/output/"):
            cand = os.path.join(OUTPUT_DIR, os.path.basename(clean))
            if os.path.exists(cand) and os.path.getsize(cand) > 0:
                return cand
        if clean.startswith("/api/gcs/"):
            rest = clean[len("/api/gcs/"):]
            if "/" in rest:
                b_name, b_path = rest.split("/", 1)
                dl = _download_gcs_blob_to_local(b_name, b_path, local_target)
                if dl:
                    return dl
        if clean.startswith("https://storage.googleapis.com/"):
            rest = clean[len("https://storage.googleapis.com/"):]
            if "/" in rest:
                b_name, b_path = rest.split("/", 1)
                dl = _download_gcs_blob_to_local(b_name, b_path, local_target)
                if dl:
                    return dl
        if clean.startswith("gs://"):
            rest = clean[len("gs://"):]
            if "/" in rest:
                b_name, b_path = rest.split("/", 1)
                dl = _download_gcs_blob_to_local(b_name, b_path, local_target)
                if dl:
                    return dl

    if os.path.exists(local_target) and os.path.getsize(local_target) > 0:
        return local_target

    # Cloud Run ephemeral disk recovery: fetch persisted file from GCS under showcase/{run_id}/
    if run_id:
        bucket_name = get_default_bucket_name()
        dl = _download_gcs_blob_to_local(bucket_name, f"showcase/{run_id}/{fallback_filename}", local_target)
        if dl:
            return dl
        if raw_url_or_path:
            base_fn = os.path.basename(str(raw_url_or_path).split("?", 1)[0].strip())
            if base_fn and base_fn != fallback_filename:
                dl2 = _download_gcs_blob_to_local(bucket_name, f"showcase/{run_id}/{base_fn}", local_target)
                if dl2:
                    return dl2
    return None


def _persist_stitched_output_url(local_path: str, filename: str, run_id: Optional[str], ts_bust: int) -> str:
    """Uploads a newly stitched master MP4 to GCS when `run_id` is available, returning a durable URL."""
    if run_id and os.path.exists(local_path):
        try:
            from app.tools.gcs_storage import ensure_gcs_bucket, gcs_proxy_url, get_default_bucket_name, upload_file_to_gcs
            sc = get_storage_client()
            bucket_name = get_default_bucket_name()
            bucket = ensure_gcs_bucket(sc, bucket_name) if sc else None
            blob_path = f"showcase/{run_id}/{filename}"
            if bucket and upload_file_to_gcs(bucket, local_path, blob_path):
                return f"{gcs_proxy_url(bucket.name, blob_path)}?v={ts_bust}"
        except Exception:
            pass
    return f"/output/{filename}?v={ts_bust}"


def _build_state_from_request(
    original_intent: str,
    shots_raw: Optional[List[Dict[str, Any]]],
    edl_raw: Optional[List[Dict[str, Any]]] = None,
    aspect_ratio: str = "16:9",
    resolution: str = "720p",
    duration: int = 10,
    run_id: Optional[str] = None,
) -> PipelineState:
    """Reconstructs a lightweight PipelineState from UI shot/EDL payloads, recovering clips from GCS if needed."""
    video_shots: List[VideoShot] = []
    for idx, sh in enumerate(shots_raw or [], start=1):
        s_idx = int(sh.get("shot_index", idx))
        raw_v = sh.get("video_url") or sh.get("gcs_video_url") or sh.get("video_path")
        local_p = _resolve_local_media_path(raw_v, f"shot_{s_idx}.mp4", run_id=run_id)
        raw_dur = _video_stream_duration(local_p) if local_p else float(sh.get("raw_duration_sec") or duration or 10)
        video_shots.append(
            VideoShot(
                shot_index=s_idx,
                prompt=str(sh.get("prompt") or f"Shot {s_idx}"),
                spoken_dialogue=sh.get("spoken_dialogue"),
                evaluation_criteria=sh.get("evaluation_criteria"),
                mode_override=sh.get("mode_override") if sh.get("mode_override") in ("reference", "i2v_chaining", "video_extend", "tpvg_tts") else None,
                mode_rationale=sh.get("mode_rationale"),
                video_path=local_p,
                raw_duration_sec=round(raw_dur, 2) if raw_dur > 0.5 else float(duration or 10),
                quality_score=sh.get("quality_score"),
                detected_genmedia_issues=list(sh.get("detected_genmedia_issues") or []),
                status=str(sh.get("status") or ("completed" if local_p else "pending")),
            )
        )
    edl_items: List[EditDecisionItem] = []
    for idx, e in enumerate(edl_raw or [], start=1):
        raw_offset = float(e.get("audio_offset_sec") or 0.0)
        clamped_offset = max(-2.0, min(2.0, raw_offset))
        edl_items.append(
            EditDecisionItem(
                shot_index=int(e.get("shot_index", idx)),
                order=int(e.get("order", idx)),
                trim_start_sec=float(e.get("trim_start_sec", 0.0)),
                trim_end_sec=e.get("trim_end_sec"),
                raw_duration_sec=float(e.get("raw_duration_sec", duration or 10.0)),
                transition_out=e.get("transition_out") if e.get("transition_out") in ("hard_cut", "crossfade_80ms", "none") else "hard_cut",
                audio_offset_sec=clamped_offset,
                action=str(e.get("action") or "KEEP"),
                editor_note=str(e.get("editor_note") or ""),
            )
        )
    return PipelineState(
        original_intent=original_intent or "Video commercial",
        num_shots=max(1, len(video_shots) or 1),
        mode="auto",
        aspect_ratio=aspect_ratio or "16:9",
        resolution=resolution or "720p",
        duration=duration or 10,
        shots=video_shots,
        edl=edl_items,
    )


@app.post("/api/pipeline/editor/auto")
async def editor_auto_cut_endpoint(req: EditorAutoRequest):
    """Runs EditorAgent AVU on rendered clips, builds an EDL (trim/swap/transitions), and stitches master."""
    active_run_id = req.run_id or req.session_id
    state = _build_state_from_request(
        original_intent=req.original_intent or "",
        shots_raw=req.shots,
        duration=req.duration or 10,
        run_id=active_run_id,
    )
    if not state.shots:
        raise HTTPException(status_code=400, detail="No rendered shots provided for EditorAgent.")

    edl_items, summary = await run_editor_agent_async(state=state)
    state.edl = edl_items

    clip_map = {
        s.shot_index: s.video_path
        for s in state.shots
        if s.video_path and os.path.exists(s.video_path)
    }
    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    stitched_url = None
    final_dur = 0.0
    if clip_map:
        out_fn = f"output_stitched_edl_{ts_bust}.mp4"
        out_path = os.path.join(OUTPUT_DIR, out_fn)
        await asyncio.to_thread(
            _call_stitch_videos_with_edl,
            clip_map,
            [it.model_dump() for it in edl_items],
            out_path,
        )
        final_dur = _video_stream_duration(out_path)
        stitched_url = await asyncio.to_thread(_persist_stitched_output_url, out_path, out_fn, active_run_id, ts_bust)

    return {
        "status": "ok",
        "summary": summary,
        "edl": [it.model_dump() for it in edl_items],
        "stitched_video": stitched_url,
        "final_duration": f"{final_dur:.1f}s" if final_dur > 0.5 else None,
    }


@app.post("/api/pipeline/edl/apply")
async def apply_edl_endpoint(req: EDLApplyRequest):
    """Applies a user- or agent-edited EDL (trim In/Out, reorder/swap, transitions, DI color-match/grain) with 0s video-gen."""
    if not req.edl:
        raise HTTPException(status_code=400, detail="EDL list cannot be empty.")

    active_run_id = req.run_id or req.session_id
    state = _build_state_from_request(
        original_intent="",
        shots_raw=req.shots,
        edl_raw=req.edl,
        run_id=active_run_id,
    )
    clip_map: Dict[int, str] = {}
    for s in state.shots:
        if s.video_path and os.path.exists(s.video_path):
            clip_map[s.shot_index] = s.video_path
    for e in req.edl:
        s_idx = int(e["shot_index"])
        if s_idx not in clip_map:
            p = _resolve_local_media_path(e.get("video_url") or e.get("video_path"), f"shot_{s_idx}.mp4", run_id=active_run_id)
            if p:
                clip_map[s_idx] = p

    if not clip_map:
        raise HTTPException(status_code=404, detail="No shot video files found locally or in GCS to stitch.")

    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    out_fn = f"output_stitched_edl_{ts_bust}.mp4"
    out_path = os.path.join(OUTPUT_DIR, out_fn)
    await asyncio.to_thread(
        _call_stitch_videos_with_edl,
        clip_map,
        req.edl,
        out_path,
        req.enable_color_match,
        req.film_grain,
    )
    final_dur = _video_stream_duration(out_path)
    stitched_url = await asyncio.to_thread(_persist_stitched_output_url, out_path, out_fn, active_run_id, ts_bust)

    return {
        "status": "ok",
        "edl": req.edl,
        "enable_color_match": req.enable_color_match,
        "film_grain": req.film_grain,
        "stitched_video": stitched_url,
        "final_duration": f"{final_dur:.1f}s" if final_dur > 0.5 else None,
    }


@app.post("/api/pipeline/director/review")
async def director_final_review_endpoint(req: DirectorReviewRequest):
    """DirectorAgent watches the stitched master video and returns cut/remake/extend suggestions."""
    active_run_id = req.run_id or req.session_id
    state = _build_state_from_request(
        original_intent=req.original_intent or "",
        shots_raw=req.shots,
        edl_raw=req.edl,
        run_id=active_run_id,
    )
    master_path = _resolve_local_media_path(req.stitched_video, "output_stitched_30s.mp4", run_id=active_run_id)
    if not master_path:
        # Try finding latest output_stitched_*.mp4 in OUTPUT_DIR
        candidates = sorted(
            [
                os.path.join(OUTPUT_DIR, f)
                for f in os.listdir(OUTPUT_DIR)
                if f.startswith("output_stitched") and f.endswith(".mp4")
            ],
            key=os.path.getmtime,
            reverse=True,
        )
        master_path = candidates[0] if candidates else None

    if not master_path:
        raise HTTPException(status_code=404, detail="Stitched master video not found locally or in GCS for Director review.")

    report = await run_director_final_review_async(state=state, stitched_video_path=master_path)
    return {
        "status": "ok",
        "director_review_report": report.model_dump(),
    }


@app.post("/api/pipeline/shot/extend")
async def extend_shot_endpoint(req: ShotExtendRequest):
    """Extends a single rendered shot via Omni `video_extend`, updates EDL, and re-stitches master."""
    active_run_id = req.run_id or req.session_id
    state = _build_state_from_request(
        original_intent=req.original_intent or "",
        shots_raw=req.shots,
        edl_raw=req.edl,
        aspect_ratio=req.aspect_ratio or "16:9",
        resolution=req.resolution or "720p",
        run_id=active_run_id,
    )
    if not state.shots:
        local_p = _resolve_local_media_path(None, f"shot_{req.shot_index}.mp4", run_id=active_run_id)
        if not local_p:
            raise HTTPException(status_code=404, detail=f"Shot #{req.shot_index} not found.")
        state.shots = [VideoShot(shot_index=req.shot_index, prompt=req.goal or f"Shot {req.shot_index}", video_path=local_p)]

    updated_state = await extend_single_shot_async(
        state=state,
        shot_index=req.shot_index,
        extend_seconds=req.extend_seconds,
        goal=req.goal,
        output_dir=OUTPUT_DIR,
    )
    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    stitched_fn = os.path.basename(updated_state.stitched_video_path) if updated_state.stitched_video_path else None
    final_dur = _video_stream_duration(updated_state.stitched_video_path) if updated_state.stitched_video_path else 0.0
    target_shot = next((s for s in updated_state.shots if s.shot_index == req.shot_index), None)
    stitched_url = (
        await asyncio.to_thread(_persist_stitched_output_url, updated_state.stitched_video_path, stitched_fn, active_run_id, ts_bust)
        if (updated_state.stitched_video_path and stitched_fn)
        else None
    )
    shot_local = os.path.join(OUTPUT_DIR, f"shot_{req.shot_index}.mp4")
    shot_url = await asyncio.to_thread(_persist_stitched_output_url, shot_local, f"shot_{req.shot_index}.mp4", active_run_id, ts_bust)

    return {
        "status": "ok",
        "shot_index": req.shot_index,
        "new_duration_sec": target_shot.raw_duration_sec if target_shot else None,
        "shot_video": shot_url,
        "edl": [it.model_dump() for it in updated_state.edl],
        "stitched_video": stitched_url,
        "final_duration": f"{final_dur:.1f}s" if final_dur > 0.5 else None,
    }


@app.post("/api/pipeline/resume")
async def resume_pipeline_endpoint(req: ResumePipelineRequest):
    """Resumes an autosaved/interrupted run from GCS, skipping already-completed shots."""
    from app.agents.pipeline import run_production_loop_async
    from app.state import ReferenceAsset

    saved = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR)
    run = next((r for r in saved if r.get("run_id") == req.run_id), None)
    if not run:
        raise HTTPException(status_code=404, detail=f"Autosaved run '{req.run_id}' not found.")

    # Restore anchor PNGs & completed shot MP4s from GCS back to OUTPUT_DIR
    restored_assets: List[ReferenceAsset] = []
    for a in run.get("asset_library") or []:
        local_a = _resolve_local_media_path(a.get("preview_url"), f"anchor_{a.get('asset_id', 'ref')}.png")
        b64_data = None
        if local_a and os.path.exists(local_a):
            with open(local_a, "rb") as fp:
                b64_data = base64.b64encode(fp.read()).decode("utf-8")
        restored_assets.append(
            ReferenceAsset(
                asset_id=str(a.get("asset_id") or "ref"),
                label=str(a.get("label") or a.get("asset_id") or "ref"),
                category=a.get("category") if a.get("category") in ("character", "product", "prop", "animal", "environment", "other") else "character",
                description=str(a.get("description") or ""),
                source=a.get("source") if a.get("source") in ("user_upload", "nano_banana_generated", "nano_banana_variant") else "nano_banana_generated",
                derived_from_asset_id=a.get("derived_from_asset_id"),
                image_b64=b64_data,
                preview_url=a.get("preview_url"),
            )
        )

    restored_shots: List[VideoShot] = []
    for idx, sh in enumerate(run.get("shots") or [], start=1):
        s_idx = int(sh.get("shot_index", idx))
        local_clip = _resolve_local_media_path(sh.get("video_url") or sh.get("gcs_video_url"), f"shot_{s_idx}.mp4")
        has_clip = bool(local_clip and os.path.exists(local_clip) and os.path.getsize(local_clip) > 0)
        restored_shots.append(
            VideoShot(
                shot_index=s_idx,
                prompt=str(sh.get("prompt") or f"Shot {s_idx}"),
                spoken_dialogue=sh.get("spoken_dialogue"),
                evaluation_criteria=sh.get("evaluation_criteria"),
                mode_override=sh.get("mode_override") if sh.get("mode_override") in ("reference", "i2v_chaining", "video_extend", "tpvg_tts") else "reference",
                mode_rationale=sh.get("mode_rationale"),
                asset_ids=list(sh.get("asset_ids") or []),
                video_path=local_clip if has_clip else None,
                raw_duration_sec=sh.get("raw_duration_sec"),
                quality_score=sh.get("quality_score"),
                status="completed" if has_clip else "pending",
            )
        )

    if not restored_shots:
        raise HTTPException(status_code=400, detail="No storyboard shots found in autosaved checkpoint to resume.")

    initial_state = {
        "original_intent": run.get("original_intent") or "",
        "num_shots": len(restored_shots),
        "mode": run.get("mode") or "auto",
        "aspect_ratio": run.get("aspect_ratio") or "16:9",
        "resolution": run.get("resolution") or "720p",
        "draft_mode": bool(req.draft_mode) if req.draft_mode is not None else False,
        "draft_resolution": "360p",
        "duration": int(run.get("duration") or 10),
        "max_attempts": int(req.max_attempts or 2),
        "voice_transcript": run.get("voice_transcript"),
        "target_run_id": req.run_id,
        "status": "running",
        "step": 4,
        "trajectory_logs": list(run.get("trajectory_logs") or []),
        "result": None,
    }
    adk_session = await adk_session_service.create_session(
        app_name="vidgen-omni",
        user_id="xcyu",
        state=initial_state,
    )
    sess_id = adk_session.id

    async def _resume_worker() -> None:
        st_dict = adk_session.state
        ps = PipelineState(
            original_intent=initial_state["original_intent"],
            num_shots=len(restored_shots),
            mode=initial_state["mode"] if initial_state["mode"] in ("auto", "reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts") else "auto",
            aspect_ratio=initial_state["aspect_ratio"],
            resolution=initial_state["resolution"],
            draft_mode=initial_state["draft_mode"],
            duration=initial_state["duration"],
            max_attempts=initial_state["max_attempts"],
            voice_transcript=initial_state["voice_transcript"],
            asset_library=restored_assets,
            reference_assets_b64=[a.image_b64 for a in restored_assets if a.image_b64][:6],
            style_bible=matched.get("style_bible"),
            shots=restored_shots,
        )

        def _on_ev(ev: Dict[str, Any]) -> None:
            act = ev.get("action", "PIPELINE_EVENT")
            broadcast_log(
                sess_id,
                {"step": 6, "agent": ev.get("agent", "OrchestratorAgent"), "action": act, "details": ev.get("details") or {}},
                st_dict,
            )
            if act in ("EVALUATE_QUALITY", "UPSCALE_SHOT", "EDITOR_CUT_EDL", "DIRECTOR_FINAL_REVIEW"):
                s_snap = [
                    {
                        "shot_index": s.shot_index,
                        "prompt": s.prompt,
                        "spoken_dialogue": s.spoken_dialogue,
                        "mode_override": s.mode_override,
                        "asset_ids": list(s.asset_ids or []),
                        "quality_score": s.quality_score,
                        "status": s.status,
                    }
                    for s in ps.shots
                ]
                a_snap = [{k: v for k, v in a.model_dump().items() if k != "image_b64"} for a in ps.asset_library]
                asyncio.create_task(
                    asyncio.to_thread(
                        save_run,
                        run_id=req.run_id,
                        original_intent=ps.original_intent,
                        num_shots=len(ps.shots),
                        mode=ps.mode,
                        stitched_video_path=ps.stitched_video_path,
                        shots=s_snap,
                        voice_transcript=ps.voice_transcript,
                        aspect_ratio=ps.aspect_ratio,
                        resolution=ps.resolution,
                        duration=ps.duration,
                        output_dir=OUTPUT_DIR,
                        status="in_progress",
                        asset_library=a_snap,
                        edl=[it.model_dump() for it in (ps.edl or [])],
                        director_review_report=ps.director_review_report,
                        style_bible=ps.style_bible,
                    )
                )

        try:
            ps = await run_production_loop_async(
                state=ps,
                output_dir=OUTPUT_DIR,
                event_callback=_on_ev,
                is_stopped=lambda: st_dict.get("status") == "stopped",
            )
            s_final = [
                {
                    "shot_index": s.shot_index,
                    "prompt": s.prompt,
                    "screenwriting": s.screenwriting or s.prompt,
                    "spoken_dialogue": s.spoken_dialogue,
                    "mode_override": s.mode_override,
                    "mode_rationale": s.mode_rationale,
                    "asset_ids": list(s.asset_ids or []),
                    "raw_duration_sec": s.raw_duration_sec or float(ps.duration),
                    "quality_score": s.quality_score,
                    "video_url": f"/output/shot_{s.shot_index}.mp4",
                    "status": s.status,
                }
                for s in ps.shots
            ]
            a_final = [{k: v for k, v in a.model_dump().items() if k != "image_b64"} for a in ps.asset_library]
            edl_final = [it.model_dump() for it in (ps.edl or build_default_edl(ps))]
            saved_final = await asyncio.to_thread(
                save_run,
                run_id=req.run_id,
                original_intent=ps.original_intent,
                num_shots=len(ps.shots),
                mode=ps.mode,
                stitched_video_path=ps.stitched_video_path,
                shots=s_final,
                trajectory_logs=st_dict.get("trajectory_logs", []),
                voice_transcript=ps.voice_transcript,
                aspect_ratio=ps.aspect_ratio,
                resolution=ps.resolution,
                duration=ps.duration,
                output_dir=OUTPUT_DIR,
                master_quality_report=ps.master_quality_report,
                status="completed",
                asset_library=a_final,
                edl=edl_final,
                director_review_report=ps.director_review_report,
                style_bible=ps.style_bible,
            )
            res_summary = {
                "status": "completed",
                "run_id": req.run_id,
                "stitched_video_url": saved_final.get("stitched_video_url"),
                "shots": saved_final.get("shots") or s_final,
                "asset_library": saved_final.get("asset_library") or a_final,
                "edl": edl_final,
                "master_quality_report": ps.master_quality_report,
                "director_review_report": ps.director_review_report,
            }
            st_dict["status"] = "completed"
            st_dict["result"] = res_summary
            broadcast_log(sess_id, {"step": 9, "agent": "OrchestratorAgent", "action": "COMPLETE_PIPELINE", "details": res_summary}, st_dict)
        except Exception as err:
            st_dict["status"] = "failed"
            broadcast_log(sess_id, {"step": 0, "agent": "OrchestratorAgent", "action": "PIPELINE_FAILED", "details": {"error": str(err)}}, st_dict)

    task = asyncio.create_task(_resume_worker())
    active_tasks[sess_id] = task
    completed_already = sum(1 for s in restored_shots if s.status == "completed")
    return {
        "session_id": sess_id,
        "run_id": req.run_id,
        "status": "running",
        "completed_shots": completed_already,
        "total_shots": len(restored_shots),
    }


@app.get("/api/runs")
@app.get("/api/runs/list")
async def list_runs_endpoint():
    runs = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR)
    return {"runs": runs}


@app.post("/api/runs/save")
async def save_run_endpoint(req: Request):
    data = await req.json()
    run_id = data.get("run_id") or f"run_{int(asyncio.get_event_loop().time()*1000)}"
    stitched_path = data.get("stitched_video_path")
    if stitched_path and not os.path.isabs(stitched_path):
        stitched_path = os.path.join(OUTPUT_DIR, os.path.basename(stitched_path))

    saved = await asyncio.to_thread(
        save_run,
        run_id=run_id,
        original_intent=data.get("original_intent", ""),
        num_shots=data.get("num_shots", 3),
        mode=data.get("mode", "i2v_chaining"),
        stitched_video_path=stitched_path,
        shots=data.get("shots", []),
        trajectory_logs=data.get("trajectory_logs", []),
        voice_transcript=data.get("voice_transcript"),
        aspect_ratio=data.get("aspect_ratio", "16:9"),
        resolution=data.get("resolution", "720p"),
        duration=data.get("duration", 10),
        output_dir=OUTPUT_DIR
    )
    return {"status": "success", "run": saved}


@app.post("/api/runs/{run_id}/pin")
async def pin_run_endpoint(run_id: str):
    session = await get_or_restore_adk_session(run_id)
    if not session:
        raise HTTPException(status_code=404, detail="Run/Session not found")

    state = session.state
    res = state.get("result", {})
    shots_data = res.get("shots", [])
    stitched_path = os.path.join(OUTPUT_DIR, os.path.basename(res.get("stitched_video", ""))) if res.get("stitched_video") else None

    pinned = await asyncio.to_thread(
        save_run,
        run_id=run_id,
        original_intent=state.get("original_intent", ""),
        num_shots=state.get("num_shots", 3),
        mode=state.get("mode", "i2v_chaining"),
        stitched_video_path=stitched_path,
        shots=shots_data,
        trajectory_logs=state.get("trajectory_logs", []),
        voice_transcript=state.get("voice_transcript"),
        aspect_ratio=state.get("aspect_ratio", "16:9"),
        resolution=state.get("resolution", "720p"),
        duration=state.get("duration", 10),
        output_dir=OUTPUT_DIR
    )
    return {"status": "success", "run": pinned}


@app.delete("/api/runs/{run_id}")
async def delete_run_endpoint(run_id: str):
    await asyncio.to_thread(delete_saved_run, run_id, OUTPUT_DIR)
    return {"status": "success", "run_id": run_id}


@app.get("/api/gcs/{bucket_name}/{blob_path:path}")
async def proxy_gcs_media(bucket_name: str, blob_path: str):
    """Streams GCS showcase media (MP4/PNG/JPG) using server ADC credentials when Public Access Prevention is enforced."""
    def _download() -> bytes:
        client = get_storage_client()
        if not client:
            raise FileNotFoundError("GCS client unavailable")
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_path)
        return blob.download_as_bytes()

    try:
        data = await asyncio.to_thread(_download)
    except Exception as err:
        raise HTTPException(status_code=404, detail=f"GCS media not found: {err}")

    lower = blob_path.lower()
    media_type = (
        "video/mp4" if lower.endswith(".mp4")
        else ("audio/wav" if lower.endswith(".wav")
              else ("image/png" if lower.endswith(".png")
                    else ("image/jpeg" if lower.endswith((".jpg", ".jpeg"))
                          else ("image/webp" if lower.endswith(".webp") else "application/octet-stream"))))
    )
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "no-cache, max-age=0", "Accept-Ranges": "bytes"},
    )


def _load_benchmark_catalog() -> List[Dict[str, Any]]:
    """Loads benchmark preset catalog from local gitignored cache or private GCS bucket."""
    local_catalog = os.path.abspath("benchmarks/private/accio/catalog.json")
    if os.path.exists(local_catalog):
        try:
            with open(local_catalog, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            return list(data.get("cases") or [])
        except Exception:
            pass

    try:
        from app.tools.gcs_storage import get_default_bucket_name
        sc = get_storage_client()
        if sc:
            bucket_name = get_default_bucket_name()
            blob = sc.bucket(bucket_name).blob("benchmarks/accio/catalog.json")
            if blob.exists():
                data = json.loads(blob.download_as_text())
                return list(data.get("cases") or [])
    except Exception as err:
        print(f"[Benchmark Catalog Notice]: {err}")
    return []


@app.get("/api/benchmarks")
async def list_benchmarks_endpoint():
    """Returns selectable benchmark presets for the landing page loadout."""
    cases = await asyncio.to_thread(_load_benchmark_catalog)
    return {"total": len(cases), "cases": cases}


@app.get("/api/benchmarks/{case_id}/load")
async def load_benchmark_case_endpoint(case_id: str):
    """Loads a benchmark case's prompt, params, and base64 reference images for 1-click brief population."""
    cases = await asyncio.to_thread(_load_benchmark_catalog)
    matched = next((c for c in cases if c.get("case_id") == case_id), None)
    if not matched:
        raise HTTPException(status_code=404, detail=f"Benchmark case '{case_id}' not found.")

    refs_payload: List[Dict[str, Any]] = []

    def _fetch_refs() -> List[Dict[str, Any]]:
        from app.tools.gcs_storage import get_default_bucket_name
        out: List[Dict[str, Any]] = []
        bucket_name = get_default_bucket_name()
        sc = get_storage_client()
        for blob_path in (matched.get("ref_blobs") or [])[:6]:
            fname = os.path.basename(blob_path)
            ext = os.path.splitext(fname)[1].lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            raw_bytes: Optional[bytes] = None
            # Prefer local gitignored copy if running locally
            local_rel = blob_path.replace("benchmarks/accio/inputs_73/", "benchmarks/private/accio/media_73/inputs_73/").replace("benchmarks/accio/inputs_prev23/", "benchmarks/private/accio/media_23/inputs_prev23/")
            if os.path.exists(local_rel):
                with open(local_rel, "rb") as fp:
                    raw_bytes = fp.read()
            elif sc:
                try:
                    raw_bytes = sc.bucket(bucket_name).blob(blob_path).download_as_bytes()
                except Exception:
                    raw_bytes = None
            if raw_bytes:
                b64_url = f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('utf-8')}"
                out.append({
                    "object_label": os.path.splitext(fname)[0],
                    "action": "BENCHMARK_REF",
                    "preview_url": f"/api/gcs/{bucket_name}/{blob_path}",
                    "image_b64": b64_url,
                })
        return out

    refs_payload = await asyncio.to_thread(_fetch_refs)
    return {
        "status": "ok",
        "case": matched,
        "references": refs_payload,
    }


@app.post("/api/audio/tts")
async def generate_tts_soundtrack_endpoint(req: AudioTTSRequest):
    """Generates a standalone Gemini 3.8 TTS voiceover WAV track and persists it to GCS."""
    from app.tools.audio_studio import synthesize_voiceover_soundtrack

    if not req.text or not req.text.strip():
        raise HTTPException(status_code=400, detail="Provide voiceover text for Gemini 3.8 TTS.")
    try:
        wav_bytes, meta = await asyncio.to_thread(
            synthesize_voiceover_soundtrack,
            text=req.text.strip(),
            voice_name=req.voice_name or "Kore",
            language_code=req.language_code,
            style=req.style or "",
            model_name=req.model_name or Config.TTS_MODEL,
        )
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Gemini 3.8 TTS failed: {err}") from err

    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    fn = f"voiceover_{ts_bust}.wav"
    local_p = os.path.join(OUTPUT_DIR, fn)
    with open(local_p, "wb") as fp:
        fp.write(wav_bytes)
    audio_url = await asyncio.to_thread(_persist_stitched_output_url, local_p, fn, req.run_id, ts_bust)
    return {"status": "ok", "audio_url": audio_url, "meta": meta}


@app.post("/api/audio/lyria")
async def generate_lyria_music_endpoint(req: AudioLyriaRequest):
    """Generates an instrumental background music WAV track via Vertex AI Lyria (`lyria-002`)."""
    from app.tools.audio_studio import generate_lyria_music_wav

    if not req.prompt or not req.prompt.strip():
        raise HTTPException(status_code=400, detail="Provide a music style prompt for Lyria.")
    try:
        wav_bytes, meta = await asyncio.to_thread(
            generate_lyria_music_wav,
            prompt=req.prompt.strip(),
            negative_prompt=req.negative_prompt or "vocals, singing, speech, distortion",
            seed=req.seed,
        )
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Lyria music generation failed: {err}") from err

    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    fn = f"lyria_bgm_{ts_bust}.wav"
    local_p = os.path.join(OUTPUT_DIR, fn)
    with open(local_p, "wb") as fp:
        fp.write(wav_bytes)
    audio_url = await asyncio.to_thread(_persist_stitched_output_url, local_p, fn, req.run_id, ts_bust)
    return {"status": "ok", "audio_url": audio_url, "meta": meta}


@app.post("/api/audio/mix")
async def mix_audio_soundtrack_endpoint(req: AudioMixRequest):
    """Mixes Gemini 3.8 TTS voiceover and/or Lyria music bed into the master video (0s video gen)."""
    active_run_id = req.run_id or req.session_id
    video_p = _resolve_local_media_path(req.stitched_video, "output_stitched_30s.mp4", run_id=active_run_id)
    if not video_p:
        candidates = sorted(
            [
                os.path.join(OUTPUT_DIR, f)
                for f in os.listdir(OUTPUT_DIR)
                if f.startswith("output_stitched") and f.endswith(".mp4")
            ],
            key=os.path.getmtime,
            reverse=True,
        )
        video_p = candidates[0] if candidates else None
    if not video_p:
        raise HTTPException(status_code=404, detail="Master video not found locally or in GCS for audio mixing.")

    vo_p = _resolve_local_media_path(req.voiceover_audio_url, "voiceover_soundtrack.wav", run_id=active_run_id) if req.voiceover_audio_url else None
    bgm_p = _resolve_local_media_path(req.music_audio_url, "lyria_music.wav", run_id=active_run_id) if req.music_audio_url else None
    if not vo_p and not bgm_p:
        raise HTTPException(status_code=400, detail="Generate or provide at least one voiceover or Lyria music track first.")

    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    out_fn = f"output_stitched_mastered_{ts_bust}.mp4"
    out_p = os.path.join(OUTPUT_DIR, out_fn)
    await asyncio.to_thread(
        _call_mix_soundtrack_into_video,
        video_p,
        out_p,
        vo_p,
        bgm_p,
        req.video_audio_volume,
        req.voiceover_volume,
        req.music_volume,
        req.duck_music_under_vo,
        req.dialogue_gain,
        req.ambience_gain,
        req.music_gain,
        req.normalize_lufs,
    )
    mastered_url = await asyncio.to_thread(_persist_stitched_output_url, out_p, out_fn, active_run_id, ts_bust)
    return {
        "status": "ok",
        "stitched_video": mastered_url,
        "voiceover_mixed": bool(vo_p),
        "music_mixed": bool(bgm_p),
        "dialogue_gain": req.dialogue_gain,
        "ambience_gain": req.ambience_gain,
        "music_gain": req.music_gain,
        "normalize_lufs": req.normalize_lufs,
    }


def _restore_assets_from_dicts(asset_dicts: List[Dict[str, Any]], run_id: Optional[str] = None) -> List[Any]:
    """Hydrates ReferenceAsset models from saved metadata, recovering PNGs from GCS if needed."""
    from app.state import ReferenceAsset

    restored: List[ReferenceAsset] = []
    for a in asset_dicts or []:
        aid = str(a.get("asset_id") or "ref")
        safe_id = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in aid.lower())[:40] or "anchor"
        local_a = _resolve_local_media_path(a.get("preview_url"), f"anchor_{safe_id}.png", run_id=run_id)
        if not local_a:
            local_a = _resolve_local_media_path(a.get("preview_url"), f"anchors/anchor_{safe_id}.png", run_id=run_id)
        b64_data = a.get("image_b64")
        if not b64_data and local_a and os.path.exists(local_a):
            with open(local_a, "rb") as fp:
                b64_data = base64.b64encode(fp.read()).decode("utf-8")
        restored.append(
            ReferenceAsset(
                asset_id=aid,
                label=str(a.get("label") or aid),
                category=a.get("category") if a.get("category") in ("character", "product", "prop", "animal", "environment", "other") else "character",
                description=str(a.get("description") or ""),
                source=a.get("source") if a.get("source") in ("user_upload", "nano_banana_generated", "nano_banana_variant") else "nano_banana_generated",
                derived_from_asset_id=a.get("derived_from_asset_id"),
                image_b64=b64_data,
                preview_url=a.get("preview_url"),
            )
        )
    return restored


def _restore_shots_from_dicts(
    shot_dicts: List[Dict[str, Any]],
    default_duration: int = 10,
    run_id: Optional[str] = None,
    force_pending: bool = False,
) -> List[VideoShot]:
    """Hydrates VideoShot models (including Take Bin, blocking, and lighting metadata)."""
    from app.state import ShotTake

    restored: List[VideoShot] = []
    for idx, sh in enumerate(shot_dicts or [], start=1):
        s_idx = int(sh.get("shot_index", idx))
        local_clip = None
        if not force_pending:
            local_clip = _resolve_local_media_path(
                sh.get("video_url") or sh.get("gcs_video_url") or sh.get("video_path"),
                f"shot_{s_idx}.mp4",
                run_id=run_id,
            )
        has_clip = bool(local_clip and os.path.exists(local_clip) and os.path.getsize(local_clip) > 0)
        prompt_val = sh.get("prompt") or sh.get("screenwriting") or sh.get("description") or f"Shot {s_idx}"
        screenwriting_val = sh.get("screenwriting") or sh.get("description") or prompt_val
        dur_val = max(4, min(15, int(sh.get("duration_sec") or default_duration or 10)))
        mode_ov = sh.get("mode_override")
        valid_mode_ov = mode_ov if mode_ov in ("reference", "i2v_chaining", "video_extend", "tpvg_tts") else None
        takes_models: List[ShotTake] = []
        for t in sh.get("takes") or []:
            if isinstance(t, ShotTake):
                takes_models.append(t)
            elif isinstance(t, dict):
                takes_models.append(
                    ShotTake(
                        take_id=str(t.get("take_id") or f"take_{len(takes_models) + 1}"),
                        attempt=int(t.get("attempt") or 1),
                        video_path=t.get("video_path"),
                        video_url=t.get("video_url"),
                        quality_score=t.get("quality_score"),
                        prompt=str(t.get("prompt") or ""),
                        resolution=str(t.get("resolution") or "720p"),
                        source=t.get("source") if t.get("source") in ("auto", "remake", "conform", "extend") else "auto",
                        created_at=t.get("created_at"),
                    )
                )
        restored.append(
            VideoShot(
                shot_index=s_idx,
                prompt=str(prompt_val),
                screenwriting=str(screenwriting_val),
                spoken_dialogue=sh.get("spoken_dialogue"),
                evaluation_criteria=sh.get("evaluation_criteria"),
                mode_override=valid_mode_ov,
                mode_rationale=sh.get("mode_rationale"),
                duration_sec=dur_val,
                screen_direction=sh.get("screen_direction"),
                lighting_lens_note=sh.get("lighting_lens_note"),
                location_id=sh.get("location_id"),
                asset_ids=list(sh.get("asset_ids") or []),
                video_path=local_clip if has_clip else None,
                raw_duration_sec=sh.get("raw_duration_sec") or float(dur_val),
                quality_score=sh.get("quality_score"),
                detected_genmedia_issues=list(sh.get("detected_genmedia_issues") or []),
                transcript_wer=sh.get("transcript_wer"),
                edit_goal=sh.get("edit_goal"),
                takes=takes_models,
                active_take_id=sh.get("active_take_id"),
                status="pending" if force_pending else ("completed" if has_clip else str(sh.get("status") or "pending")),
            )
        )
    return restored


@app.post("/api/pipeline/greenlight")
async def greenlight_pipeline_endpoint(req: GreenlightRequest):
    """Approves pre-vis (with user edits to Style Bible / Shots) and runs production loop + post-prod in background."""
    from app.agents.pipeline import run_production_loop_async

    saved = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR)
    run = next((r for r in saved if r.get("run_id") == req.run_id), None)
    existing_sess = await get_or_restore_adk_session(req.session_id or req.run_id)
    sess_res = (existing_sess.state.get("result") or {}) if existing_sess else {}

    if not run and not existing_sess and not req.shots:
        raise HTTPException(status_code=404, detail=f"Run '{req.run_id}' not found for greenlight.")

    base_shots = list((run or {}).get("shots") or sess_res.get("shots") or [])
    base_by_idx = {int(s.get("shot_index", i + 1)): s for i, s in enumerate(base_shots)}
    merged_shot_dicts: List[Dict[str, Any]] = []
    if req.shots is not None:
        for idx, sh in enumerate(req.shots, start=1):
            s_idx = int(sh.get("shot_index", idx))
            merged = dict(base_by_idx.get(s_idx, {}))
            merged.update(sh)
            if "prompt" not in sh or not sh.get("prompt"):
                edited_desc = sh.get("screenwriting") or sh.get("description")
                if edited_desc:
                    merged["prompt"] = edited_desc
                    merged["screenwriting"] = edited_desc
            elif "screenwriting" not in sh and sh.get("prompt"):
                merged["screenwriting"] = sh["prompt"]
            merged["shot_index"] = s_idx
            merged_shot_dicts.append(merged)
    else:
        merged_shot_dicts = base_shots

    if not merged_shot_dicts:
        raise HTTPException(status_code=400, detail="No shots provided or found to greenlight.")

    default_dur = int((run or {}).get("duration") or (existing_sess.state.get("duration") if existing_sess else 10) or 10)
    restored_shots = _restore_shots_from_dicts(
        merged_shot_dicts,
        default_duration=default_dur,
        run_id=req.run_id,
        force_pending=True,
    )
    raw_assets = list((run or {}).get("asset_library") or sess_res.get("asset_library") or [])
    restored_assets = _restore_assets_from_dicts(raw_assets, run_id=req.run_id)

    effective_style_bible = (
        req.style_bible
        if req.style_bible is not None
        else ((run or {}).get("style_bible") or sess_res.get("style_bible"))
    )
    original_intent = (run or {}).get("original_intent") or (existing_sess.state.get("original_intent") if existing_sess else "") or "Video commercial"
    raw_mode = (run or {}).get("mode") or (existing_sess.state.get("mode") if existing_sess else "auto") or "auto"
    valid_mode = raw_mode if raw_mode in ("auto", "reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts") else "auto"
    voice_transcript = (run or {}).get("voice_transcript") or (existing_sess.state.get("voice_transcript") if existing_sess else None)

    initial_state = {
        "original_intent": original_intent,
        "num_shots": len(restored_shots),
        "mode": valid_mode,
        "aspect_ratio": req.aspect_ratio or (run or {}).get("aspect_ratio") or "16:9",
        "resolution": req.resolution or (run or {}).get("resolution") or "720p",
        "draft_mode": bool(req.draft_mode),
        "draft_resolution": "360p",
        "duration": default_dur,
        "max_attempts": int((existing_sess.state.get("max_attempts") if existing_sess else 2) or 2),
        "voice_transcript": voice_transcript,
        "enable_color_match": bool(req.enable_color_match),
        "film_grain": float(req.film_grain or 0.0),
        "enable_tts_soundtrack": bool(req.enable_tts_soundtrack),
        "enable_lyria_music": bool(req.enable_lyria_music),
        "music_prompt": req.music_prompt,
        "target_run_id": req.run_id,
        "status": "running",
        "step": 4,
        "trajectory_logs": list((run or {}).get("trajectory_logs") or (existing_sess.state.get("trajectory_logs") if existing_sess else []) or []),
        "result": None,
    }
    adk_session = await _create_live_adk_session(state=initial_state)
    sess_id = adk_session.id

    async def _greenlight_worker() -> None:
        st_dict = adk_session.state
        ps = PipelineState(
            original_intent=original_intent,
            num_shots=len(restored_shots),
            mode=valid_mode,
            aspect_ratio=initial_state["aspect_ratio"],
            resolution=initial_state["resolution"],
            draft_mode=initial_state["draft_mode"],
            duration=default_dur,
            max_attempts=initial_state["max_attempts"],
            voice_transcript=voice_transcript,
            tts_model=(existing_sess.state.get("tts_model") if existing_sess else None) or "gemini-3.8-flash-tts",
            tts_voice=(existing_sess.state.get("tts_voice") if existing_sess else None) or "Kore",
            tts_style=(existing_sess.state.get("tts_style") if existing_sess else None) or "",
            enable_tts_soundtrack=bool(req.enable_tts_soundtrack),
            enable_lyria_music=bool(req.enable_lyria_music),
            music_prompt=req.music_prompt,
            enable_color_match=bool(req.enable_color_match),
            film_grain=float(req.film_grain or 0.0),
            asset_library=restored_assets,
            reference_assets_b64=[a.image_b64 for a in restored_assets if a.image_b64][:6],
            style_bible=effective_style_bible,
            shots=restored_shots,
        )

        broadcast_log(
            sess_id,
            {
                "step": 4,
                "agent": "DirectorAgent",
                "action": "GREENLIGHT_APPROVED",
                "details": {
                    "run_id": req.run_id,
                    "style_bible": effective_style_bible,
                    "shots_count": len(restored_shots),
                },
            },
            st_dict,
        )

        def _on_ev(ev: Dict[str, Any]) -> None:
            act = ev.get("action", "PIPELINE_EVENT")
            broadcast_log(
                sess_id,
                {"step": 6, "agent": ev.get("agent", "OrchestratorAgent"), "action": act, "details": ev.get("details") or {}},
                st_dict,
            )

        try:
            client = get_genai_client()
            ps = await run_production_loop_async(
                state=ps,
                output_dir=OUTPUT_DIR,
                client=client,
                event_callback=_on_ev,
                is_stopped=lambda: st_dict.get("status") == "stopped",
            )
            if st_dict.get("status") == "stopped":
                return

            s_final = [_serialize_shot(s, default_duration=default_dur) for s in ps.shots]
            a_final = [_serialize_asset(a) for a in (ps.asset_library or [])]
            edl_final = [it.model_dump() for it in (ps.edl or build_default_edl(ps))]
            stitched_fn = os.path.basename(ps.stitched_video_path) if ps.stitched_video_path else None
            stitched_dur = _video_stream_duration(ps.stitched_video_path) if ps.stitched_video_path else 0.0
            final_dur_str = f"{stitched_dur:.1f}s" if stitched_dur > 0.5 else f"{len(s_final) * default_dur}s"

            saved_final = await asyncio.to_thread(
                save_run,
                run_id=req.run_id,
                original_intent=ps.original_intent,
                num_shots=len(ps.shots),
                mode=ps.mode,
                stitched_video_path=ps.stitched_video_path,
                shots=s_final,
                trajectory_logs=st_dict.get("trajectory_logs", []),
                voice_transcript=ps.voice_transcript,
                aspect_ratio=ps.aspect_ratio,
                resolution=ps.resolution,
                duration=ps.duration,
                output_dir=OUTPUT_DIR,
                master_quality_report=ps.master_quality_report,
                status="completed",
                asset_library=a_final,
                edl=edl_final,
                director_review_report=ps.director_review_report,
                style_bible=ps.style_bible,
            )
            stitched_url = saved_final.get("stitched_video_url") or (f"/output/{stitched_fn}" if stitched_fn else None)
            res_summary = {
                "status": "completed",
                "run_id": req.run_id,
                "mode": ps.mode,
                "draft_mode": ps.draft_mode,
                "resolution": ps.resolution,
                "style_bible": ps.style_bible,
                "stitched_video": stitched_url,
                "stitched_video_url": stitched_url,
                "stitched_video_path": f"/output/{stitched_fn}" if stitched_fn else None,
                "final_duration": final_dur_str,
                "shots": saved_final.get("shots") or s_final,
                "asset_library": saved_final.get("asset_library") or a_final,
                "edl": edl_final,
                "master_quality_report": ps.master_quality_report,
                "director_review_report": ps.director_review_report,
            }
            st_dict["status"] = "completed"
            st_dict["result"] = res_summary
            broadcast_log(sess_id, {"step": 9, "agent": "OrchestratorAgent", "action": "COMPLETE_PIPELINE", "details": res_summary}, st_dict)
        except Exception as err:
            import traceback
            traceback.print_exc()
            st_dict["status"] = "failed"
            st_dict["error"] = str(err)
            broadcast_log(sess_id, {"step": 0, "agent": "OrchestratorAgent", "action": "PIPELINE_FAILED", "details": {"error": str(err)}}, st_dict)

    task = asyncio.create_task(_greenlight_worker())
    active_tasks[sess_id] = task
    return {
        "session_id": sess_id,
        "run_id": req.run_id,
        "status": "running",
        "total_shots": len(restored_shots),
    }


@app.post("/api/assets/regenerate")
async def regenerate_asset_anchor_endpoint(req: RegenerateAnchorRequest):
    """Regenerates a single Nano Banana identity anchor or location plate and updates saved run metadata."""
    from app.tools.reference_prep import generate_anchor_with_nanobanana
    from app.tools.gcs_storage import ensure_gcs_bucket, gcs_proxy_url, get_default_bucket_name, upload_file_to_gcs

    saved_runs = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR) if req.run_id else []
    matched_run = next((r for r in saved_runs if r.get("run_id") == req.run_id), None)

    effective_style_bible = req.style_bible if req.style_bible is not None else (matched_run or {}).get("style_bible")
    base_anchor_b64: Optional[str] = None
    if req.derived_from_asset_id:
        safe_base = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in req.derived_from_asset_id.lower())[:40] or "anchor"
        base_asset_meta = next(
            (a for a in ((matched_run or {}).get("asset_library") or []) if a.get("asset_id") == req.derived_from_asset_id),
            {},
        )
        base_local = _resolve_local_media_path(base_asset_meta.get("preview_url"), f"anchor_{safe_base}.png", run_id=req.run_id)
        if base_local and os.path.exists(base_local):
            with open(base_local, "rb") as fp:
                base_anchor_b64 = base64.b64encode(fp.read()).decode("utf-8")

    img_bytes = await asyncio.to_thread(
        generate_anchor_with_nanobanana,
        label=req.label,
        description=req.description,
        category=req.category or "character",
        base_anchor_b64=base_anchor_b64,
        aspect_ratio="1:1",
        style_bible=effective_style_bible,
    )

    safe_id = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in req.asset_id.lower())[:40] or "anchor"
    fn = f"anchor_{safe_id}.png"
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    local_path = os.path.join(OUTPUT_DIR, fn)
    with open(local_path, "wb") as fp:
        fp.write(img_bytes)

    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    preview_url = f"/output/{fn}?v={ts_bust}"
    if req.run_id:
        try:
            sc = get_storage_client()
            if sc:
                bucket = ensure_gcs_bucket(sc, get_default_bucket_name())
                a_blob = f"showcase/{req.run_id}/anchors/{fn}"
                if bucket and upload_file_to_gcs(bucket, local_path, a_blob):
                    preview_url = f"{gcs_proxy_url(bucket.name, a_blob)}?v={ts_bust}"
        except Exception:
            pass

    asset_dict = {
        "asset_id": req.asset_id,
        "label": req.label,
        "category": req.category or "character",
        "description": req.description,
        "source": "nano_banana_variant" if req.derived_from_asset_id else "nano_banana_generated",
        "derived_from_asset_id": req.derived_from_asset_id,
        "preview_url": preview_url,
    }

    if matched_run and req.run_id:
        existing_lib = list(matched_run.get("asset_library") or [])
        updated_lib: List[Dict[str, Any]] = []
        replaced = False
        for item in existing_lib:
            if item.get("asset_id") == req.asset_id:
                updated_lib.append(asset_dict)
                replaced = True
            else:
                updated_lib.append(item)
        if not replaced:
            updated_lib.append(asset_dict)

        stitched_p = matched_run.get("stitched_video_path")
        if stitched_p and not os.path.isabs(stitched_p):
            stitched_p = os.path.join(OUTPUT_DIR, os.path.basename(stitched_p))
        await asyncio.to_thread(
            save_run,
            run_id=req.run_id,
            original_intent=matched_run.get("original_intent", ""),
            num_shots=int(matched_run.get("num_shots") or len(matched_run.get("shots") or []) or 3),
            mode=matched_run.get("mode", "auto"),
            stitched_video_path=stitched_p if (stitched_p and os.path.exists(stitched_p)) else None,
            shots=matched_run.get("shots") or [],
            trajectory_logs=matched_run.get("trajectory_logs") or [],
            voice_transcript=matched_run.get("voice_transcript"),
            aspect_ratio=matched_run.get("aspect_ratio", "16:9"),
            resolution=matched_run.get("resolution", "720p"),
            duration=int(matched_run.get("duration") or 10),
            output_dir=OUTPUT_DIR,
            master_quality_report=matched_run.get("master_quality_report"),
            status=matched_run.get("status", "awaiting_approval"),
            asset_library=updated_lib,
            edl=matched_run.get("edl") or [],
            director_review_report=matched_run.get("director_review_report"),
            style_bible=effective_style_bible,
        )

    return {"status": "ok", "asset": asset_dict}


@app.post("/api/pipeline/shot/select_take")
async def select_shot_take_endpoint(req: SelectTakeRequest):
    """Selects a take from a shot's Take Bin ('Dailies'), activates it, and re-stitches the master."""
    saved_runs = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR)
    matched_run = next((r for r in saved_runs if r.get("run_id") == req.run_id), None)
    shots_list: List[Dict[str, Any]] = [dict(s) for s in (matched_run.get("shots") or [])] if matched_run else []

    target_shot = next((s for s in shots_list if int(s.get("shot_index", 0)) == req.shot_index), None)
    take_meta: Dict[str, Any] = {}
    if target_shot:
        for t in target_shot.get("takes") or []:
            if isinstance(t, dict) and t.get("take_id") == req.take_id:
                take_meta = t
                break

    fallback_take_fn = f"shot_{req.shot_index}_{req.take_id}.mp4"
    take_local = _resolve_local_media_path(
        take_meta.get("video_url") or take_meta.get("gcs_video_url") or take_meta.get("video_path"),
        fallback_take_fn,
        run_id=req.run_id,
    )
    if not take_local or not os.path.exists(take_local):
        raise HTTPException(status_code=404, detail=f"Take '{req.take_id}' for shot #{req.shot_index} not found.")

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    active_clip_path = os.path.join(OUTPUT_DIR, f"shot_{req.shot_index}.mp4")
    if os.path.abspath(take_local) != os.path.abspath(active_clip_path):
        shutil.copyfile(take_local, active_clip_path)

    ts_bust = int(asyncio.get_event_loop().time() * 1000)
    if target_shot is None:
        target_shot = {"shot_index": req.shot_index, "prompt": take_meta.get("prompt") or f"Shot {req.shot_index}", "status": "completed"}
        shots_list.append(target_shot)

    target_shot["active_take_id"] = req.take_id
    target_shot["video_path"] = f"/output/shot_{req.shot_index}.mp4"
    target_shot["video_url"] = f"/output/shot_{req.shot_index}.mp4?v={ts_bust}"
    if take_meta.get("quality_score") is not None:
        target_shot["quality_score"] = take_meta["quality_score"]
    if take_meta.get("prompt"):
        target_shot["prompt"] = take_meta["prompt"]
    clip_dur = _video_stream_duration(active_clip_path)
    if clip_dur > 0.5:
        target_shot["raw_duration_sec"] = round(clip_dur, 2)
    target_shot["status"] = "completed"

    clip_map: Dict[int, str] = {}
    for sh in shots_list:
        s_idx = int(sh.get("shot_index", 1))
        if s_idx == req.shot_index:
            clip_map[s_idx] = active_clip_path
        else:
            p = _resolve_local_media_path(
                sh.get("video_url") or sh.get("gcs_video_url") or sh.get("video_path"),
                f"shot_{s_idx}.mp4",
                run_id=req.run_id,
            )
            if p and os.path.exists(p):
                clip_map[s_idx] = p

    raw_edl = req.edl if req.edl else ((matched_run or {}).get("edl") or [])
    edl_items = [e for e in raw_edl if int(e.get("shot_index", 0)) in clip_map]
    if not edl_items:
        sorted_idxs = sorted(clip_map.keys())
        edl_items = [
            {
                "shot_index": s_idx,
                "order": i + 1,
                "trim_start_sec": 0.0,
                "trim_end_sec": None,
                "transition_out": "hard_cut" if i < len(sorted_idxs) - 1 else "none",
            }
            for i, s_idx in enumerate(sorted_idxs)
        ]

    out_fn = f"output_stitched_edl_{ts_bust}.mp4"
    out_path = os.path.join(OUTPUT_DIR, out_fn)
    await asyncio.to_thread(
        _call_stitch_videos_with_edl,
        clip_map,
        edl_items,
        out_path,
        req.enable_color_match,
        req.film_grain,
    )

    saved_entry = await asyncio.to_thread(
        save_run,
        run_id=req.run_id,
        original_intent=(matched_run or {}).get("original_intent", ""),
        num_shots=int((matched_run or {}).get("num_shots") or len(shots_list) or 1),
        mode=(matched_run or {}).get("mode", "auto"),
        stitched_video_path=out_path,
        shots=shots_list,
        trajectory_logs=(matched_run or {}).get("trajectory_logs") or [],
        voice_transcript=(matched_run or {}).get("voice_transcript"),
        aspect_ratio=(matched_run or {}).get("aspect_ratio", "16:9"),
        resolution=(matched_run or {}).get("resolution", "720p"),
        duration=int((matched_run or {}).get("duration") or 10),
        output_dir=OUTPUT_DIR,
        master_quality_report=(matched_run or {}).get("master_quality_report"),
        status=(matched_run or {}).get("status", "completed"),
        asset_library=(matched_run or {}).get("asset_library") or [],
        edl=edl_items,
        director_review_report=(matched_run or {}).get("director_review_report"),
        style_bible=(matched_run or {}).get("style_bible"),
    )
    stitched_url = saved_entry.get("stitched_video_url") or await asyncio.to_thread(
        _persist_stitched_output_url, out_path, out_fn, req.run_id, ts_bust
    )
    if "?" not in stitched_url:
        stitched_url = f"{stitched_url}?v={ts_bust}"

    return {
        "status": "ok",
        "run_id": req.run_id,
        "shot_index": req.shot_index,
        "active_take_id": req.take_id,
        "stitched_video_url": stitched_url,
        "stitched_video": stitched_url,
        "shots": saved_entry.get("shots") or shots_list,
    }


@app.post("/api/pipeline/conform")
async def conform_pipeline_endpoint(req: ConformRequest):
    """Offline -> Online Conform: upscales kept EDL shots to target HD resolution and re-stitches in background."""
    from app.agents.pipeline import conform_edl_shots_to_hd_async

    saved_runs = await asyncio.to_thread(get_saved_runs, OUTPUT_DIR)
    matched_run = next((r for r in saved_runs if r.get("run_id") == req.run_id), None)
    existing_sess = await get_or_restore_adk_session(req.run_id)
    sess_res = (existing_sess.state.get("result") or {}) if existing_sess else {}

    if not matched_run and not existing_sess:
        raise HTTPException(status_code=404, detail=f"Run '{req.run_id}' not found for conform.")

    raw_shots = list((matched_run or {}).get("shots") or sess_res.get("shots") or [])
    if not raw_shots:
        raise HTTPException(status_code=400, detail="No shots found in run to conform.")

    default_dur = int((matched_run or {}).get("duration") or (existing_sess.state.get("duration") if existing_sess else 10) or 10)
    restored_shots = _restore_shots_from_dicts(raw_shots, default_duration=default_dur, run_id=req.run_id)
    raw_edl = list((matched_run or {}).get("edl") or sess_res.get("edl") or [])
    edl_models = [
        EditDecisionItem(
            shot_index=int(e.get("shot_index", idx)),
            order=int(e.get("order", idx)),
            trim_start_sec=float(e.get("trim_start_sec", 0.0)),
            trim_end_sec=e.get("trim_end_sec"),
            raw_duration_sec=float(e.get("raw_duration_sec", default_dur)),
            transition_out=e.get("transition_out") if e.get("transition_out") in ("hard_cut", "crossfade_80ms", "none") else "hard_cut",
            audio_offset_sec=max(-2.0, min(2.0, float(e.get("audio_offset_sec") or 0.0))),
            action=str(e.get("action") or "KEEP"),
            editor_note=str(e.get("editor_note") or ""),
        )
        for idx, e in enumerate(raw_edl, start=1)
    ]
    raw_assets = list((matched_run or {}).get("asset_library") or sess_res.get("asset_library") or [])
    restored_assets = _restore_assets_from_dicts(raw_assets, run_id=req.run_id)

    original_intent = (matched_run or {}).get("original_intent") or (existing_sess.state.get("original_intent") if existing_sess else "") or "Video commercial"
    raw_mode = (matched_run or {}).get("mode") or (existing_sess.state.get("mode") if existing_sess else "auto") or "auto"
    valid_mode = raw_mode if raw_mode in ("auto", "reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts") else "auto"

    initial_state = {
        "original_intent": original_intent,
        "num_shots": len(restored_shots),
        "mode": valid_mode,
        "aspect_ratio": (matched_run or {}).get("aspect_ratio") or "16:9",
        "resolution": req.target_resolution,
        "draft_mode": False,
        "duration": default_dur,
        "target_run_id": req.run_id,
        "status": "running",
        "step": 8,
        "trajectory_logs": list((matched_run or {}).get("trajectory_logs") or []),
        "result": None,
    }
    adk_session = await _create_live_adk_session(state=initial_state)
    sess_id = adk_session.id

    async def _conform_worker() -> None:
        st_dict = adk_session.state
        ps = PipelineState(
            original_intent=original_intent,
            num_shots=len(restored_shots),
            mode=valid_mode,
            aspect_ratio=initial_state["aspect_ratio"],
            resolution=req.target_resolution,
            draft_resolution=str((matched_run or {}).get("resolution") or "360p"),
            duration=default_dur,
            enable_color_match=bool(req.enable_color_match),
            film_grain=float(req.film_grain or 0.0),
            style_bible=(matched_run or {}).get("style_bible") or sess_res.get("style_bible"),
            asset_library=restored_assets,
            shots=restored_shots,
            edl=edl_models,
        )

        def _on_ev(ev: Dict[str, Any]) -> None:
            act = ev.get("action", "CONFORM_EVENT")
            broadcast_log(
                sess_id,
                {"step": 8, "agent": ev.get("agent", "GeminiOmniUpscaler"), "action": act, "details": ev.get("details") or {}},
                st_dict,
            )

        try:
            client = get_genai_client()
            ps = await conform_edl_shots_to_hd_async(
                state=ps,
                output_dir=OUTPUT_DIR,
                target_resolution=req.target_resolution,
                client=client,
                event_callback=_on_ev,
                is_stopped=lambda: st_dict.get("status") == "stopped",
            )
            if st_dict.get("status") == "stopped":
                return

            ts_bust = int(asyncio.get_event_loop().time() * 1000)
            s_final = [_serialize_shot(s, default_duration=default_dur, ts_bust=ts_bust) for s in ps.shots]
            a_final = [_serialize_asset(a) for a in (ps.asset_library or [])]
            edl_final = [it.model_dump() for it in (ps.edl or build_default_edl(ps))]
            stitched_fn = os.path.basename(ps.stitched_video_path) if ps.stitched_video_path else None
            stitched_dur = _video_stream_duration(ps.stitched_video_path) if ps.stitched_video_path else 0.0
            final_dur_str = f"{stitched_dur:.1f}s" if stitched_dur > 0.5 else f"{len(s_final) * default_dur}s"

            saved_final = await asyncio.to_thread(
                save_run,
                run_id=req.run_id,
                original_intent=ps.original_intent,
                num_shots=len(ps.shots),
                mode=ps.mode,
                stitched_video_path=ps.stitched_video_path,
                shots=s_final,
                trajectory_logs=st_dict.get("trajectory_logs", []),
                voice_transcript=(matched_run or {}).get("voice_transcript"),
                aspect_ratio=ps.aspect_ratio,
                resolution=req.target_resolution,
                duration=ps.duration,
                output_dir=OUTPUT_DIR,
                master_quality_report=(matched_run or {}).get("master_quality_report"),
                status="completed",
                asset_library=a_final,
                edl=edl_final,
                director_review_report=(matched_run or {}).get("director_review_report"),
                style_bible=ps.style_bible,
            )
            stitched_url = saved_final.get("stitched_video_url") or (f"/output/{stitched_fn}?v={ts_bust}" if stitched_fn else None)
            res_summary = {
                "status": "completed",
                "run_id": req.run_id,
                "resolution": req.target_resolution,
                "stitched_video": stitched_url,
                "stitched_video_url": stitched_url,
                "stitched_video_path": f"/output/{stitched_fn}?v={ts_bust}" if stitched_fn else None,
                "final_duration": final_dur_str,
                "shots": saved_final.get("shots") or s_final,
                "asset_library": saved_final.get("asset_library") or a_final,
                "edl": edl_final,
            }
            st_dict["status"] = "completed"
            st_dict["result"] = res_summary
            broadcast_log(sess_id, {"step": 9, "agent": "OrchestratorAgent", "action": "COMPLETE_PIPELINE", "details": res_summary}, st_dict)
        except Exception as err:
            import traceback
            traceback.print_exc()
            st_dict["status"] = "failed"
            st_dict["error"] = str(err)
            broadcast_log(sess_id, {"step": 0, "agent": "OrchestratorAgent", "action": "PIPELINE_FAILED", "details": {"error": str(err)}}, st_dict)

    task = asyncio.create_task(_conform_worker())
    active_tasks[sess_id] = task
    return {
        "session_id": sess_id,
        "run_id": req.run_id,
        "status": "running",
        "target_resolution": req.target_resolution,
    }

