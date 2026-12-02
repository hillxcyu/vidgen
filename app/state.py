from typing import List, Optional, Literal, Dict, Any
from pydantic import BaseModel, Field


class EditDecisionItem(BaseModel):
    shot_index: int
    order: int
    trim_start_sec: float = 0.0
    trim_end_sec: Optional[float] = None
    raw_duration_sec: float = 10.0
    transition_out: Literal["hard_cut", "crossfade_80ms", "none"] = "hard_cut"
    audio_offset_sec: float = Field(
        default=0.0,
        ge=-2.0,
        le=2.0,
        description="Negative = J-cut (next shot audio leads in early); Positive = L-cut (audio trails over cut).",
    )
    action: str = "KEEP"
    editor_note: str = ""


class DirectorReviewSuggestion(BaseModel):
    suggestion_id: str
    action_type: Literal["editor_cut", "remake_segment", "extend_shot"]
    shot_index: int
    timecode: str = ""
    title: str = ""
    reason: str = ""
    trim_start_sec: Optional[float] = None
    trim_end_sec: Optional[float] = None
    swap_with_shot_index: Optional[int] = None
    suggested_goal: Optional[str] = None
    extend_seconds: float = 4.0
    applied: bool = False


class DirectorReviewReport(BaseModel):
    verdict: Literal["APPROVED", "NEEDS_POLISH"] = "APPROVED"
    overall_score: float = 0.9
    summary: str = ""
    suggestions: List[DirectorReviewSuggestion] = Field(default_factory=list)


class ReferenceAsset(BaseModel):
    asset_id: str
    label: str
    category: Literal["character", "product", "prop", "animal", "environment", "other"] = "character"
    description: str = ""
    source: Literal["user_upload", "nano_banana_generated", "nano_banana_variant"] = "nano_banana_generated"
    derived_from_asset_id: Optional[str] = None
    image_b64: Optional[str] = None
    preview_url: Optional[str] = None


class ShotTake(BaseModel):
    """Represents a single rendered take in a shot's non-destructive Dailies Take Bin."""

    take_id: str
    attempt: int = 1
    video_path: Optional[str] = None
    video_url: Optional[str] = None
    quality_score: Optional[float] = None
    prompt: str = ""
    resolution: str = "720p"
    source: Literal["auto", "remake", "conform", "extend"] = "auto"
    created_at: Optional[str] = None


class VideoShot(BaseModel):
    shot_index: int
    prompt: str
    screenwriting: Optional[str] = None
    spoken_dialogue: Optional[str] = None
    evaluation_criteria: Optional[str] = None
    mode_override: Optional[Literal["reference", "i2v_chaining", "video_extend", "tpvg_tts"]] = None
    mode_rationale: Optional[str] = None
    duration_sec: int = Field(default=10, ge=4, le=15)
    screen_direction: Optional[str] = None
    lighting_lens_note: Optional[str] = None
    location_id: Optional[str] = None
    asset_ids: List[str] = Field(default_factory=list)
    video_path: Optional[str] = None
    draft_video_path: Optional[str] = None
    raw_duration_sec: Optional[float] = None
    extracted_last_frame_b64: Optional[str] = None
    quality_score: Optional[float] = None
    detected_genmedia_issues: List[str] = Field(default_factory=list)
    transcript_wer: Optional[float] = None
    edit_goal: Optional[str] = None
    takes: List[ShotTake] = Field(default_factory=list)
    active_take_id: Optional[str] = None
    status: str = "pending"


class StoryboardEntry(BaseModel):
    scene_number: int
    description: str
    camera_angle: str = "medium"
    spoken_dialogue: Optional[str] = None
    evaluation_criteria: Optional[str] = None
    mode_override: Optional[Literal["reference", "i2v_chaining", "video_extend", "tpvg_tts"]] = None
    mode_rationale: Optional[str] = None
    duration_sec: int = Field(default=10, ge=4, le=15)
    screen_direction: Optional[str] = None
    lighting_lens_note: Optional[str] = None
    location_id: Optional[str] = None
    asset_ids: List[str] = Field(default_factory=list)
    visual_elements: List[str] = Field(default_factory=list)


class PipelineState(BaseModel):
    original_intent: str
    num_shots: int = Field(default=3, ge=1, le=10)
    target_total_duration: Optional[int] = Field(default=None, ge=5, le=120)
    mode: Literal["auto", "reference", "i2v_chaining", "video_extend", "hybrid", "tpvg_tts"] = "auto"
    aspect_ratio: str = "16:9"
    resolution: str = "720p"
    draft_mode: bool = False
    draft_resolution: str = "360p"
    duration: int = 10
    max_attempts: int = Field(default=2, ge=1, le=5)
    voice_transcript: Optional[str] = None
    tts_model: str = "gemini-3.8-flash-tts"
    tts_voice: str = "Kore"
    tts_style: str = ""
    enable_tts_soundtrack: bool = False
    enable_lyria_music: bool = False
    music_prompt: Optional[str] = None
    voiceover_wav_path: Optional[str] = None
    music_wav_path: Optional[str] = None
    reference_assets_b64: List[str] = Field(default_factory=list)
    reference_audio_b64: List[str] = Field(default_factory=list)
    auto_preprocess_refs: bool = True
    auto_editor_cut: bool = True
    auto_director_review: bool = True
    pause_after_preprod: bool = False
    enable_color_match: bool = True
    film_grain: float = 0.0
    preprocessed_reference_metadata: List[Dict[str, Any]] = Field(default_factory=list)
    asset_library: List[ReferenceAsset] = Field(default_factory=list)
    style_bible: Optional[str] = None
    screenplay_draft: Optional[str] = None
    storyboard: List[StoryboardEntry] = Field(default_factory=list)
    shots: List[VideoShot] = Field(default_factory=list)
    edl: List[EditDecisionItem] = Field(default_factory=list)
    stitched_video_path: Optional[str] = None
    quality_rating: Optional[float] = None
    master_quality_report: Optional[Dict[str, Any]] = None
    director_review_report: Optional[Dict[str, Any]] = None
    attempt_counter: int = 0
    trajectory_logs: List[Dict[str, Any]] = Field(default_factory=list)

    def log_event(self, agent: str, action: str, details: Dict[str, Any]):
        """Logs an agent interaction event into the execution trajectory."""
        self.trajectory_logs.append({
            "agent": agent,
            "action": action,
            "details": details
        })
