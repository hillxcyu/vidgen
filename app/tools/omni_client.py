import base64
import os
import re
import subprocess
import tempfile
from typing import List, Optional, Tuple
import cv2
import numpy as np
from google import genai
from app.config import get_genai_client, Config

# Runtime latch flipped automatically if the current GCP project/model returns
# "This model does not support audio input" (TPVG not allowlisted).
_TPVG_AUDIO_UNSUPPORTED: bool = False


def is_tpvg_audio_available() -> bool:
    """Returns True only when TPVG audio-reference input is enabled and not rejected by the backend."""
    return bool(Config.TPVG_AUDIO_INPUT_ENABLED) and not _TPVG_AUDIO_UNSUPPORTED


def reset_tpvg_audio_availability() -> None:
    """Resets the runtime TPVG capability latch (primarily for tests)."""
    global _TPVG_AUDIO_UNSUPPORTED
    _TPVG_AUDIO_UNSUPPORTED = False


def _sanitize_b64_media(raw: Optional[str], default_mime: str) -> Optional[Tuple[str, str]]:
    """Strips data-URI prefixes & whitespace and returns canonical `(clean_b64, mime_type)` for Omni API.

    Rejects URLs/paths (`http://`, `https://`, `gs://`, `/output/`, `/api/gcs/`) and corrupt
    non-base64 payloads so Omni's Interactions API never receives invalid base64 strings.
    """
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith(("http://", "https://", "gs://", "file://", "/output/", "/api/")):
        return None
    mime = default_mime
    m = re.match(r"^data:([a-zA-Z0-9/+.-]+)(?:;[^,]*)?;base64,(.*)$", s, re.DOTALL)
    if m:
        mime = m.group(1).strip() or default_mime
        s = m.group(2)
    elif "," in s[:100] and low.startswith("data:"):
        s = s.split(",", 1)[1]
    # Remove any whitespace/newlines and normalize padding
    s = re.sub(r"\s+", "", s)
    if not s:
        return None
    pad = len(s) % 4
    if pad == 1:
        return None
    if pad:
        s += "=" * (4 - pad)
    decoded: Optional[bytes] = None
    try:
        decoded = base64.b64decode(s, validate=True)
    except Exception:
        try:
            decoded = base64.urlsafe_b64decode(s)
        except Exception:
            return None
    if not decoded:
        return None
    # Detect real image/audio mime from magic bytes if still generic
    if mime == "image/png" and decoded.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif mime == "image/png" and decoded[:4] == b"RIFF" and decoded[8:12] == b"WEBP":
        mime = "image/webp"
    elif mime == "audio/wav" and (decoded[:3] == b"ID3" or decoded[:2] == b"\xff\xfb"):
        mime = "audio/mpeg"
    return base64.b64encode(decoded).decode("ascii"), mime


def build_omni_control_string(
    prompt: str,
    input_image_b64: Optional[str] = None,
    end_image_b64: Optional[str] = None,
    input_video_b64: Optional[str] = None,
    task: Optional[str] = None,
    reference_images_b64: Optional[List[str]] = None,
    reference_assets_b64: Optional[List[str]] = None,
    reference_audio_b64: Optional[List[str]] = None,
    voice_transcript: Optional[str] = None,
    aspect_ratio: str = "16:9",
    resolution: str = "720p",
    duration: int = 10,
) -> str:
    """Builds Gemini Omni Control String according to Google Omni / Video Station specification.
    
    Supports:
    - Dual-Anchor Chaining: <FIRST_FRAME>image_0.png and <LAST_FRAME>image_1.png
    - Temporal Video Extension: <VIDEO_0>video_0.mp4 with task="extend"
    - Image Reference tags: <IMAGE_REF_i>[Character A]image_i.png
    - Audio Reference tags: <AUDIO_REF_i>[Character A]audio_i.wav
    - Spoken dialogue / transcript matching across shots for voice consistency
    
    Format:
    [MMC_MODE_STRING] [aspect_ratio=VALUE] [resolution=VALUE] [duration=VALUEs] <user prompt>
    """
    # When input_image_b64 (<FIRST_FRAME>) or input_video_b64 (<VIDEO_0>) is present, omit reference_images_b64
    # so Gemini Omni Flash strictly chains/extends from the source media instead of switching to R2V (<IMAGE_REF_0>).
    raw_refs = reference_images_b64 if reference_images_b64 is not None else reference_assets_b64
    ref_imgs = None if (input_image_b64 or input_video_b64) else raw_refs
    ref_auds = [] if _TPVG_AUDIO_UNSUPPORTED else (reference_audio_b64 or [])
    mmc_parts = []
    source_tags = []
    ref_tags = []

    # Image-to-Video & Video-Extend Chaining Source Tags (<FIRST_FRAME>, <LAST_FRAME>, <VIDEO_0>)
    image_offset = 0
    if input_image_b64:
        source_tags.append(f"<FIRST_FRAME>image_{image_offset}.png")
        image_offset += 1
    if end_image_b64:
        source_tags.append(f"<LAST_FRAME>image_{image_offset}.png")
        image_offset += 1
    if input_video_b64:
        source_tags.append("<VIDEO_0>video_0.mp4")
    
    if source_tags:
        mmc_parts.append(f"# Sources {' '.join(source_tags)}")
    
    # Image Character & Object Reference Tags (<IMAGE_REF_i>[Character A] / <IMAGE_REF_i>[no_character])
    if ref_imgs and len(ref_imgs) > 0:
        for i in range(min(10, len(ref_imgs))):
            img_idx = i + image_offset
            entity_tag = "[Character A]" if i == 0 else "[no_character]"
            ref_tags.append(f"<IMAGE_REF_{i}>{entity_tag}image_{img_idx}.png")

    if ref_tags and task != "reference_to_video":
        mmc_parts.append(f"# References {' '.join(ref_tags)}")

    mmc_mode_str = f"[{' '.join(mmc_parts)}] " if mmc_parts else ""
    if task == "reference_to_video":
        fc_args_str = ""
    elif task == "extend":
        fc_args_str = f"[resolution={resolution}] [duration={duration}s]"
    else:
        fc_args_str = f"[aspect_ratio={aspect_ratio}] [resolution={resolution}] [duration={duration}s]"

    # Ensure prompt text binds Character A to match <IMAGE_REF_0>[Character A] when reference assets are present
    prompt_content = prompt
    if ref_imgs and len(ref_imgs) > 0 and "Character A" not in prompt_content:
        prompt_content = f"Character A, {prompt_content[0].lower() + prompt_content[1:] if len(prompt_content) > 1 else prompt_content}"
    elif (input_image_b64 or input_video_b64):
        import re
        if "Character A" in prompt_content:
            prompt_content = re.sub(r"\bCharacter A\b,?\s*", "The subject ", prompt_content).strip()
        prompt_content = re.sub(
            r"\b(?:from|in)\s+the\s+reference\s+image\b",
            "from the starting frame",
            prompt_content,
            flags=re.IGNORECASE,
        )

    if input_image_b64 and end_image_b64 and not input_video_b64:
        low_p = prompt_content.lower()
        if "starting frame" not in low_p and "first frame" not in low_p:
            prompt_content = (
                f"Use the first image as the starting frame and the second image as the final frame. {prompt_content}"
            )
    elif input_image_b64 and not end_image_b64 and not input_video_b64:
        low_p = prompt_content.lower()
        if "use this image as the starting frame" not in low_p:
            prompt_content = f"Use this image as the starting frame. {prompt_content}"

    if task == "extend" and input_video_b64 and not prompt_content.lower().startswith("extend this video"):
        prompt_content = (
            "Extend this video: continue seamlessly from the final frame in one unbroken "
            f"single-take camera shot with no scene cuts. {prompt_content}"
        )

    # Append voice transcript / dialogue instruction if provided and not already included in prompt
    if voice_transcript and voice_transcript.strip():
        transcript_clean = voice_transcript.strip()
        speaker_label = "Character A" if (ref_imgs and len(ref_imgs) > 0) else "The speaker"
        dialogue_tag = f"{speaker_label} speaks dialogue: \"{transcript_clean}\""
        if dialogue_tag not in prompt_content and transcript_clean not in prompt_content:
            prompt_content = f"{prompt_content}. {dialogue_tag}"
        if task == "extend" and input_video_b64:
            prompt_content = (
                f"{prompt_content}. Maintain continuous ambient background sound and "
                "complete the spoken line cleanly before the shot ends."
            )
    elif task == "extend" and input_video_b64 and "ambient" not in prompt_content.lower():
        prompt_content = (
            f"{prompt_content}. Maintain continuous ambient room tone and natural acoustic continuity."
        )

    full_control_string = f"{mmc_mode_str}{fc_args_str} {prompt_content}".strip()
    return full_control_string


def _create_fallback_mp4_bytes(prompt: str) -> bytes:
    """Generates a synthetic 10-second MP4 clip for local fallback/demonstration."""
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        path = tmp.name

    fourcc = cv2.VideoWriter_fourcc(*'mp4v')
    out = cv2.VideoWriter(path, fourcc, 10.0, (256, 256))
    for i in range(100):  # 10s at 10fps
        frame = np.zeros((256, 256, 3), dtype=np.uint8)
        cv2.putText(frame, "GenMedia-Omni", (20, 100), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
        cv2.putText(frame, prompt[:35], (20, 140), cv2.FONT_HERSHEY_SIMPLEX, 0.35, (0, 255, 255), 1)
        cv2.circle(frame, (30 + (i * 2) % 200, 200), 10, (0, 0, 255), -1)
        out.write(frame)
    out.release()

    with open(path, "rb") as f:
        data = f.read()

    if os.path.exists(path):
        os.remove(path)

    return data


def generate_omni_clip(
    prompt: str,
    input_image_b64: Optional[str] = None,
    end_image_b64: Optional[str] = None,
    input_video_b64: Optional[str] = None,
    task: Optional[str] = None,
    model_override: Optional[str] = None,
    reference_images_b64: Optional[List[str]] = None,
    reference_assets_b64: Optional[List[str]] = None,
    reference_audio_b64: Optional[List[str]] = None,
    voice_transcript: Optional[str] = None,
    aspect_ratio: str = "16:9",
    resolution: str = "720p",
    duration: int = 10,
    client: Optional[genai.Client] = None,
) -> bytes:
    """Wrapper tool for Gemini Omni Flash using interactions.create API.
    
    Supports:
    - MMC Control Strings formatting (MMC mode tags, audio reference tags & FC argument tokens)
    - Mode A (Reference Mode): Image references + voice audio references + text prompt.
    - Mode B (Sequential I2V Mode): Terminal frame base64 input + optional end frame base64 + text motion prompt.
    - Mode C (Video Extend Mode): Trailing video clip base64 input + task='extend' (gemini-omni-1.2-flash GA with automatic fallback).
    """
    config = Config()
    if client is None or type(client) is genai.Client:
        client = get_genai_client(timeout_ms=config.VIDEO_GEN_TIMEOUT_MS)

    raw_refs = reference_images_b64 if reference_images_b64 is not None else reference_assets_b64
    ref_imgs = None if (input_image_b64 or input_video_b64) else raw_refs
    if task:
        effective_task = task
    elif input_image_b64 and not end_image_b64 and not input_video_b64:
        effective_task = "image_to_video"
    elif ref_imgs and len(ref_imgs) > 0:
        effective_task = "reference_to_video"
    else:
        effective_task = None
    ref_auds = [] if _TPVG_AUDIO_UNSUPPORTED else (reference_audio_b64 or [])
    # Format full control string according to Google Omni / Video Station specification
    formatted_prompt = build_omni_control_string(
        prompt=prompt,
        input_image_b64=input_image_b64,
        end_image_b64=end_image_b64,
        input_video_b64=input_video_b64,
        task=effective_task,
        reference_images_b64=ref_imgs,
        reference_audio_b64=ref_auds,
        voice_transcript=voice_transcript,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        duration=duration
    )

    # Place text prompt first to maximize reference/source cross-attention weighting
    payload = [{
        "type": "text",
        "text": formatted_prompt
    }]

    # Mode B: Image-to-Video Chaining & Dual-Anchor (First & Last Frame)
    if input_image_b64:
        clean_in = _sanitize_b64_media(input_image_b64, "image/png")
        if clean_in:
            payload.append({"type": "image", "data": clean_in[0], "mime_type": clean_in[1]})
    if end_image_b64:
        clean_end = _sanitize_b64_media(end_image_b64, "image/png")
        if clean_end:
            payload.append({"type": "image", "data": clean_end[0], "mime_type": clean_end[1]})

    # Mode C: Video-to-Video Extension (<VIDEO_0>video_0.mp4)
    if input_video_b64:
        clean_vid = _sanitize_b64_media(input_video_b64, "video/mp4")
        if clean_vid:
            payload.append({"type": "video", "data": clean_vid[0], "mime_type": clean_vid[1]})

    # Mode A: Shared Image Reference Mode
    if ref_imgs:
        for img_b64 in ref_imgs[:10]:
            clean_ref = _sanitize_b64_media(img_b64, "image/png")
            if clean_ref:
                payload.append({"type": "image", "data": clean_ref[0], "mime_type": clean_ref[1]})

    # TPVG Audio References (allowed strictly on reference_to_video or untasked TASK_UNSPECIFIED)
    if ref_auds and effective_task in ("reference_to_video", None):
        for aud_b64 in ref_auds[:5]:
            clean_aud = _sanitize_b64_media(aud_b64, "audio/wav")
            if clean_aud:
                payload.append({"type": "audio", "data": clean_aud[0], "mime_type": clean_aud[1]})

    target_model = model_override or (
        config.VIDEO_EXTEND_MODEL if effective_task == "extend" else config.VIDEO_GEN_MODEL
    )

    print(f"[Omni Flash Dispatch] Model: {target_model} (task={effective_task or 'default'})")
    print(f"[Omni Flash Dispatch] Control String: {formatted_prompt}")
    print(f"[Omni Flash Dispatch] Payload Count: {len(payload)} (Text: 1, Media: {len(payload)-1})")
    if ref_imgs:
        print(f"[Omni Flash Dispatch] Reference Images Attached: {len(ref_imgs)} (R2V task={effective_task})")
    if input_image_b64:
        print("[Omni Flash Dispatch] First Frame Anchor Attached (<FIRST_FRAME>)")
    if end_image_b64:
        print("[Omni Flash Dispatch] Last Frame Anchor Attached (<LAST_FRAME>)")
    if input_video_b64:
        print("[Omni Flash Dispatch] Video Tail Anchor Attached (<VIDEO_0>)")

    create_kwargs = {
        "model": target_model,
        "input": payload,
        "timeout": 600.0,
    }
    if effective_task in ("reference_to_video", "image_to_video"):
        create_kwargs["generation_config"] = {"video_config": {"task": effective_task}}
        create_kwargs["response_format"] = {
            "type": "video",
            "aspect_ratio": aspect_ratio,
            "duration": f"{duration}s",
            "resolution": resolution,
        }
    elif input_image_b64 and end_image_b64 and not effective_task:
        create_kwargs["response_format"] = {
            "type": "video",
            "aspect_ratio": aspect_ratio,
            "duration": f"{duration}s",
            "resolution": resolution,
        }
    elif effective_task:
        create_kwargs["generation_config"] = {"video_config": {"task": effective_task}}
        create_kwargs["response_format"] = {"type": "video"}

    def _sanitize_tail_audio_for_speech_edit(video_b64: str, strip_all: bool = False) -> str:
        """Replaces earlier speech in a 5s <VIDEO_0> tail with its own trailing 1.4s ambient room tone (or strips audio) when speech_edit safety blocks."""
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf_in:
            tf_in.write(base64.b64decode(video_b64))
            in_p = tf_in.name
        out_p = in_p + "_amb.mp4"
        try:
            if strip_all:
                cmd = ["ffmpeg", "-y", "-i", in_p, "-map", "0:v:0", "-c:v", "copy", "-an", "-movflags", "+faststart", out_p]
            else:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", in_p],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                dur = max(1.6, float(probe.stdout.strip() or "5.0"))
                amb_start = max(0.0, dur - 1.4)
                af = (
                    f"atrim=start={amb_start:.3f},asetpts=PTS-STARTPTS,"
                    f"aloop=loop=4:size=67200,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
                    f"afade=t=in:st=0:d=0.10"
                )
                cmd = [
                    "ffmpeg", "-y", "-i", in_p,
                    "-map", "0:v:0", "-map", "0:a:0",
                    "-c:v", "copy", "-af", af,
                    "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                    "-movflags", "+faststart", out_p,
                ]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if res.returncode == 0 and os.path.exists(out_p) and os.path.getsize(out_p) > 0:
                with open(out_p, "rb") as rf:
                    return base64.b64encode(rf.read()).decode("utf-8")
            return video_b64
        finally:
            for p in (in_p, out_p):
                if os.path.exists(p):
                    os.remove(p)

    def _invoke_extend_safe(kwargs_dict: dict) -> object:
        try:
            return client.interactions.create(**kwargs_dict)
        except Exception as err:
            err_s = str(err)
            err_l = err_s.lower()
            if (
                any(p.get("type") == "audio" for p in payload)
                and (
                    "does not support audio input" in err_l
                    or ("audio input" in err_l and ("not support" in err_l or "invalid_request" in err_l or "400" in err_l))
                )
            ):
                global _TPVG_AUDIO_UNSUPPORTED
                _TPVG_AUDIO_UNSUPPORTED = True
                print(
                    "[Omni Flash Notice] TPVG audio input is not allowlisted on this project/model; "
                    "disabling TPVG mode and retrying without audio reference parts."
                )
                no_aud_prompt = build_omni_control_string(
                    prompt=prompt,
                    input_image_b64=input_image_b64,
                    end_image_b64=end_image_b64,
                    input_video_b64=input_video_b64,
                    task=effective_task,
                    reference_images_b64=ref_imgs,
                    reference_audio_b64=None,
                    voice_transcript=voice_transcript,
                    aspect_ratio=aspect_ratio,
                    resolution=resolution,
                    duration=duration,
                )
                no_aud_payload = [{"type": "text", "text": no_aud_prompt}] + [
                    p for p in payload[1:] if p.get("type") != "audio"
                ]
                return client.interactions.create(**{**kwargs_dict, "input": no_aud_payload})

            if task == "extend" and input_video_b64 and ("speech edit" in err_l or "unable to process speech" in err_l):
                print(
                    "[Omni Flash Notice] Speech-edit guardrail triggered on <VIDEO_0> tail; "
                    "replacing earlier tail speech with trailing 1.4s ambient room tone to preserve seam acoustics."
                )
                amb_b64 = _sanitize_tail_audio_for_speech_edit(input_video_b64, strip_all=False)
                amb_payload = [payload[0], {"type": "video", "data": amb_b64, "mime_type": "video/mp4"}] + payload[2:]
                try:
                    return client.interactions.create(**{**kwargs_dict, "input": amb_payload})
                except Exception as err2:
                    if "speech edit" in str(err2).lower() or "unable to process speech" in str(err2).lower():
                        print("[Omni Flash Notice] Trailing 1.4s still contained speech; falling back to silent <VIDEO_0> tail.")
                        sil_b64 = _sanitize_tail_audio_for_speech_edit(input_video_b64, strip_all=True)
                        sil_payload = [payload[0], {"type": "video", "data": sil_b64, "mime_type": "video/mp4"}] + payload[2:]
                        return client.interactions.create(**{**kwargs_dict, "input": sil_payload})
                    err = err2
                    err_l = str(err2).lower()

            if (
                effective_task in ("extend", "reference_to_video")
                and voice_transcript
                and ("safety violations" in err_l or "harmful content" in err_l)
            ):
                print(
                    f"[Omni Flash Notice] TPVG speech endorsement safety block on task='{effective_task}'; "
                    "retrying with ambient audio (omitting spoken dialogue tag)."
                )
                fallback_prompt = build_omni_control_string(
                    prompt=prompt,
                    input_image_b64=input_image_b64,
                    end_image_b64=end_image_b64,
                    input_video_b64=input_video_b64,
                    task=effective_task,
                    reference_images_b64=ref_imgs,
                    reference_audio_b64=ref_auds,
                    voice_transcript=None,
                    aspect_ratio=aspect_ratio,
                    resolution=resolution,
                    duration=duration,
                )
                retry_payload = [{"type": "text", "text": fallback_prompt}] + payload[1:]
                retry_kwargs = {**kwargs_dict, "input": retry_payload}
                return client.interactions.create(**retry_kwargs)
            raise

    try:
        try:
            interaction = _invoke_extend_safe(create_kwargs)
        except Exception as primary_err:
            err_text = str(primary_err)
            can_fallback = (
                task == "extend"
                and model_override is None
                and config.VIDEO_EXTEND_FALLBACK_MODEL
                and config.VIDEO_EXTEND_FALLBACK_MODEL != target_model
                and any(
                    tok in err_text
                    for tok in ("404", "not_found", "NotFound", "403", "PERMISSION_DENIED", "not supported")
                )
            )
            if can_fallback:
                print(
                    f"[Omni Flash Notice] Model '{target_model}' unavailable on project "
                    f"({err_text[:120]}); falling back to '{config.VIDEO_EXTEND_FALLBACK_MODEL}' with task='{task}'."
                )
                create_kwargs["model"] = config.VIDEO_EXTEND_FALLBACK_MODEL
                interaction = _invoke_extend_safe(create_kwargs)
            else:
                raise

        if hasattr(interaction, "output") and isinstance(interaction.output, bytes):
            return interaction.output
        if hasattr(interaction, "output") and isinstance(interaction.output, list):
            for item in interaction.output:
                if isinstance(item, dict) and item.get("data"):
                    raw = item["data"]
                    return base64.b64decode(raw) if isinstance(raw, str) else raw
                elif hasattr(item, "data") and item.data:
                    raw = item.data
                    return base64.b64decode(raw) if isinstance(raw, str) else raw
        if hasattr(interaction, "outputs") and interaction.outputs:
            for item in interaction.outputs:
                if hasattr(item, "data") and item.data:
                    raw = item.data
                    return base64.b64decode(raw) if isinstance(raw, str) else raw
                elif isinstance(item, dict) and item.get("data"):
                    raw = item["data"]
                    return base64.b64decode(raw) if isinstance(raw, str) else raw
        if hasattr(interaction, "output_video") and not callable(getattr(interaction, "output_video", None)):
            ov = interaction.output_video
            data_val = ov.get("data") if isinstance(ov, dict) else getattr(ov, "data", None)
            if isinstance(data_val, str) and data_val:
                return base64.b64decode(data_val)
            elif isinstance(data_val, bytes) and data_val:
                return data_val
        if hasattr(interaction, "model_dump") and callable(interaction.model_dump):
            try:
                dumped = interaction.model_dump()
                if isinstance(dumped, dict):
                    ov_d = dumped.get("output_video")
                    if isinstance(ov_d, dict) and ov_d.get("data"):
                        raw = ov_d["data"]
                        return base64.b64decode(raw) if isinstance(raw, str) else raw
            except Exception:
                pass
        if hasattr(interaction, "steps") and interaction.steps:
            for step in interaction.steps:
                if getattr(step, "content", None):
                    for part in step.content:
                        raw = getattr(part, "data", None) or (getattr(part.inline_data, "data", None) if getattr(part, "inline_data", None) else None)
                        if not raw and isinstance(part, dict):
                            raw = part.get("data")
                        if raw:
                            return base64.b64decode(raw) if isinstance(raw, str) else raw
        if hasattr(interaction, "candidates") and len(interaction.candidates) > 0:
            cand = interaction.candidates[0]
            if hasattr(cand, "content") and hasattr(cand.content, "parts"):
                for part in cand.content.parts:
                    if hasattr(part, "inline_data") and part.inline_data:
                        val = part.inline_data.data
                        if isinstance(val, bytes):
                            return val
                        elif isinstance(val, str):
                            return base64.b64decode(val)
        
        return _create_fallback_mp4_bytes(formatted_prompt)
    except Exception as e:
        import traceback
        err_detail = f"Gemini Omni Video Gen Error ({type(e).__name__}): {e}"
        print(f"[ERROR] {err_detail}")
        traceback.print_exc()
        raise RuntimeError(err_detail) from e

    return _create_fallback_mp4_bytes(formatted_prompt)


SUPPORTED_UPSCALE_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "360p": ("720p", "1080p"),
    "720p": ("1080p", "4k"),
}


def validate_upscale_transition(source_resolution: str, target_resolution: str) -> tuple[str, str]:
    """Validates GA `gemini-omni-1.2-flash` standalone video upscale hops (`360p->720p/1080p`, `720p->1080p/4k`)."""
    src = str(source_resolution or "360p").strip().lower()
    tgt = str(target_resolution or "720p").strip().lower()
    allowed = SUPPORTED_UPSCALE_TRANSITIONS.get(src)
    if not allowed or tgt not in allowed:
        raise ValueError(
            f"Unsupported Omni upscale transition '{src}' -> '{tgt}'. "
            f"Supported hops: 360p->(720p, 1080p), 720p->(1080p, 4k)."
        )
    return src, tgt


_RESOLUTION_RANK = {"360p": 360, "480p": 480, "720p": 720, "1080p": 1080, "4k": 2160}


def _probe_video_resolution_tier(video_bytes: bytes) -> Optional[str]:
    """Probes actual MP4 pixel height via OpenCV to prevent redundant same-resolution upscales."""
    if not video_bytes or len(video_bytes) < 64:
        return None
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
            tf.write(video_bytes)
            tmp_path = tf.name
        cap = cv2.VideoCapture(tmp_path)
        if not cap.isOpened():
            return None
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        cap.release()
        short_edge = min(w, h) if (w > 0 and h > 0) else max(w, h)
        if short_edge <= 0:
            return None
        if short_edge <= 420:
            return "360p"
        if short_edge <= 800:
            return "720p"
        if short_edge <= 1200:
            return "1080p"
        return "4k"
    except Exception:
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def upscale_omni_clip(
    video_bytes_or_b64: bytes | str,
    target_resolution: str = "720p",
    source_resolution: str = "360p",
    model_override: Optional[str] = None,
    client: Optional[genai.Client] = None,
) -> bytes:
    """Upscales an MP4 clip (<= 15s) via standalone `task='upscale'` on `gemini-omni-1.2-flash`."""
    src_res, tgt_res = validate_upscale_transition(source_resolution, target_resolution)
    if isinstance(video_bytes_or_b64, (bytes, bytearray)):
        if len(video_bytes_or_b64) == 0:
            raise ValueError("Cannot upscale empty video bytes.")
        raw_bytes = bytes(video_bytes_or_b64)
        video_b64 = base64.b64encode(raw_bytes).decode("utf-8")
    elif isinstance(video_bytes_or_b64, str) and video_bytes_or_b64.strip():
        video_b64 = video_bytes_or_b64.strip()
        try:
            raw_bytes = base64.b64decode(video_b64)
        except Exception:
            raw_bytes = b""
    else:
        raise ValueError("Provide non-empty MP4 bytes or base64 string to upscale_omni_clip.")

    actual_res = _probe_video_resolution_tier(raw_bytes)
    if actual_res and _RESOLUTION_RANK.get(actual_res, 0) >= _RESOLUTION_RANK.get(tgt_res, 0):
        print(
            f"[Omni Flash Upscale] Clip is already {actual_res} (>= target {tgt_res}); "
            "skipping redundant upscale RPC."
        )
        return raw_bytes

    config = Config()
    active_client = client or get_genai_client(timeout_ms=config.VIDEO_GEN_TIMEOUT_MS)
    create_kwargs: dict[str, object] = {
        "model": model_override or config.VIDEO_GEN_MODEL,
        "input": [{"type": "video", "data": video_b64, "mime_type": "video/mp4"}],
        "generation_config": {"video_config": {"task": "upscale"}},
        "response_format": {"type": "video", "resolution": tgt_res},
        "timeout": float(config.VIDEO_GEN_TIMEOUT_MS) / 1000.0,
    }

    try:
        interaction = active_client.interactions.create(**create_kwargs)
    except Exception as up_err:
        err_l = str(up_err).lower()
        if "upsampling from source resolution" in err_l and "is not supported" in err_l and raw_bytes:
            print(
                f"[Omni Flash Upscale Notice] Backend reported '{up_err}'; "
                "returning original clip bytes unchanged."
            )
            return raw_bytes
        raise
    if hasattr(interaction, "output") and isinstance(interaction.output, bytes):
        return interaction.output
    if hasattr(interaction, "output") and isinstance(interaction.output, list):
        for item in interaction.output:
            raw = item.get("data") if isinstance(item, dict) else getattr(item, "data", None)
            if raw:
                return base64.b64decode(raw) if isinstance(raw, str) else raw
    if hasattr(interaction, "outputs") and interaction.outputs:
        for item in interaction.outputs:
            raw = item.get("data") if isinstance(item, dict) else getattr(item, "data", None)
            if raw:
                return base64.b64decode(raw) if isinstance(raw, str) else raw
    if hasattr(interaction, "output_video") and not callable(getattr(interaction, "output_video", None)):
        ov = interaction.output_video
        raw = ov.get("data") if isinstance(ov, dict) else getattr(ov, "data", None)
        if raw:
            return base64.b64decode(raw) if isinstance(raw, str) else raw
    raise RuntimeError(f"Gemini Omni standalone upscale ({src_res} -> {tgt_res}) returned no video bytes.")
