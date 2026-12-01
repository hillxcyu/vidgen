# Copyright 2026 Google LLC. Author:Hill YU(xcyu@)
"""Automatic reference-image inspection and Nano Banana `#FFFFFF` anchor preprocessing for Gemini Omni.

Inspects uploaded reference images with Gemini 3.8 Flash vision to detect real-life/cluttered
backgrounds, watermarks/text overlays, and multi-object composite images. When needed, invokes
Nano Banana (`gemini-nano-banana-2.1`, fallback `gemini-3.1-flash-image-preview`) to generate
isolated pure `#FFFFFF` studio-white reference anchors—one clean image per distinct object/subject,
capped at Omni's 6-reference R2V sweet spot.
"""

import asyncio
import base64
import json
import os
from typing import Any, Callable, Dict, List, Literal, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.config import Config, get_genai_client
from app.tools.video_parser import decode_valid_image_b64


IMAGE_GEN_MODEL = os.getenv("IMAGE_GEN_MODEL", "gemini-nano-banana-2.1")
IMAGE_GEN_FALLBACK_MODEL = os.getenv("IMAGE_GEN_FALLBACK_MODEL", "gemini-3.1-flash-image-preview")
MAX_OMNI_IMAGE_REFS = 6


class DetectedReferenceObject(BaseModel):
    """A single distinct character, product, or hero prop detected inside a reference image."""

    label: str = Field(description="Short snake_case or title label (e.g. 'spokesperson', 'amber_serum_bottle').")
    category: Literal["character", "product", "prop", "animal", "other"] = Field(
        default="product",
        description="Entity category.",
    )
    description: str = Field(
        description="Concise visual description of this single entity (appearance, colors, materials, wardrobe/packaging)."
    )


class ReferenceInspectionResult(BaseModel):
    """Structured vision inspection report deciding whether Nano Banana preprocessing is needed."""

    has_non_white_background: bool = Field(
        default=False,
        description="True if the image has a real-life, outdoor, indoor, gradient, or colored background rather than pure studio white (#FFFFFF).",
    )
    has_multiple_objects: bool = Field(
        default=False,
        description="True if two or more distinct hero subjects/objects appear in the same image (e.g. a person holding a product, or multiple products).",
    )
    has_text_or_watermark: bool = Field(
        default=False,
        description="True if overlaid promotional text, watermarks, UI chrome, or letterbox bars are present.",
    )
    needs_preprocessing: bool = Field(
        default=False,
        description="True if background isolation, watermark cleanup, or multi-object splitting is recommended for Omni R2V.",
    )
    reason: str = Field(default="", description="Short explanation of the preprocessing decision.")
    distinct_objects: List[DetectedReferenceObject] = Field(
        default_factory=list,
        description="List of distinct hero subjects/objects in the image (1 to 4 max).",
    )


class PreparedReferenceAsset(BaseModel):
    """One prepared reference anchor returned by `preprocess_reference_assets_async`."""

    original_index: int
    action: Literal["KEEP_AS_IS", "ISOLATE_WHITE_BG", "SPLIT_MULTI_OBJECT"]
    object_label: str
    category: str = "product"
    reason: str = ""
    image_b64: str
    preview_url: Optional[str] = None


def inspect_reference_image(
    image_b64: str,
    client: Optional[genai.Client] = None,
) -> ReferenceInspectionResult:
    """Uses Gemini 3.8 Flash vision to inspect whether a reference image needs `#FFFFFF` isolation or multi-object splitting."""
    decoded = decode_valid_image_b64(image_b64)
    if decoded is None:
        raise ValueError("Invalid or empty base64 reference image.")
    img_bytes, mime = decoded
    active_client = client or get_genai_client(timeout_ms=Config().RATER_TIMEOUT_MS)

    prompt = (
        "Inspect this reference image for Gemini Omni Reference-to-Video (R2V) conditioning.\n"
        "Omni R2V works best when EVERY reference image contains ONE single isolated hero subject/object "
        "on a clean pure #FFFFFF studio-white background with zero real-life clutter, watermarks, or overlaid text.\n\n"
        "Determine:\n"
        "1. `has_non_white_background`: True if the background is a real-life scene, room, outdoor environment, studio gray/colored backdrop, or cluttered surface (False ONLY if already clean pure white #FFFFFF).\n"
        "2. `has_multiple_objects`: True if 2+ distinct hero subjects/objects appear (e.g., a person holding a product bottle -> 2 objects: the person AND the product; or 2 separate products side-by-side).\n"
        "3. `has_text_or_watermark`: True if overlaid watermarks, promotional banners, price tags, or black letterbox bars exist.\n"
        "4. `distinct_objects`: List each distinct hero subject/object (max 4) with a concise `label`, `category`, and exact visual `description`.\n"
        "5. `needs_preprocessing`: True if any of (1), (2), or (3) is True.\n"
        "Return strict JSON matching the schema."
    )

    resp = active_client.models.generate_content(
        model=Config().ORCHESTRATOR_MODEL,
        contents=[
            types.Part.from_bytes(data=img_bytes, mime_type=mime),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ReferenceInspectionResult,
            temperature=0.0,
        ),
    )
    raw_text = (getattr(resp, "text", None) or "").strip()
    if not raw_text:
        return ReferenceInspectionResult(needs_preprocessing=False, reason="Empty inspection output; kept as-is.")
    parsed = ReferenceInspectionResult.model_validate(json.loads(raw_text))
    if parsed.has_non_white_background or parsed.has_multiple_objects or parsed.has_text_or_watermark:
        parsed.needs_preprocessing = True
    return parsed


def isolate_reference_object_with_nanobanana(
    image_b64: str,
    object_label: str,
    object_description: str,
    aspect_ratio: str = "1:1",
    client: Optional[genai.Client] = None,
) -> bytes:
    """Generates a pure `#FFFFFF` studio-white anchor for one isolated subject/object via Nano Banana."""
    decoded = decode_valid_image_b64(image_b64)
    if decoded is None:
        raise ValueError("Invalid base64 source image for Nano Banana isolation.")
    img_bytes, mime = decoded
    active_client = client or get_genai_client(timeout_ms=Config().RATER_TIMEOUT_MS)

    isolation_prompt = (
        f"Extract ONLY the single hero subject '{object_label}' ({object_description}) from the provided reference image "
        "and render it centered on a seamless, pure solid white (#FFFFFF) studio e-commerce background. "
        "Preserve exact identity, proportions, materials, colors, silhouette, and fine surface details from the source image. "
        "Remove all original real-life background, all other objects or people, hands (if extracting a product), shadows, "
        "watermarks, overlaid text, and borders. Soft even studio lighting, sharp focus, full object visible without cropping."
    )

    cfg = types.GenerateContentConfig(
        response_modalities=["IMAGE"],
        image_config=types.ImageConfig(aspect_ratio=aspect_ratio),
    )
    contents = [types.Part.from_bytes(data=img_bytes, mime_type=mime), isolation_prompt]

    try:
        resp = active_client.models.generate_content(model=IMAGE_GEN_MODEL, contents=contents, config=cfg)
    except Exception as primary_err:
        err_text = str(primary_err)
        if (
            IMAGE_GEN_FALLBACK_MODEL
            and IMAGE_GEN_FALLBACK_MODEL != IMAGE_GEN_MODEL
            and any(tok in err_text for tok in ("404", "not_found", "NotFound", "403", "PERMISSION_DENIED"))
        ):
            resp = active_client.models.generate_content(model=IMAGE_GEN_FALLBACK_MODEL, contents=contents, config=cfg)
        else:
            raise

    final_img_bytes: Optional[bytes] = None
    for cand in getattr(resp, "candidates", None) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", None) or []:
            if bool(getattr(part, "thought", False)):
                continue
            inline = getattr(part, "inline_data", None)
            raw_data = getattr(inline, "data", None) if inline is not None else None
            if raw_data:
                final_img_bytes = base64.b64decode(raw_data) if isinstance(raw_data, str) else raw_data
    if not final_img_bytes:
        raise RuntimeError(f"Nano Banana returned no non-thought image bytes for '{object_label}'.")
    return final_img_bytes


async def preprocess_reference_assets_async(
    reference_assets_b64: List[str],
    output_dir: Optional[str] = None,
    max_refs: int = MAX_OMNI_IMAGE_REFS,
    client: Optional[genai.Client] = None,
    event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> List[PreparedReferenceAsset]:
    """Inspects uploaded references and isolates/splits them into `#FFFFFF` anchors via Nano Banana when needed."""
    if not reference_assets_b64:
        return []

    active_client = client or get_genai_client(timeout_ms=Config().RATER_TIMEOUT_MS)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    prepared: List[PreparedReferenceAsset] = []
    for orig_idx, raw_b64 in enumerate(reference_assets_b64):
        if len(prepared) >= max_refs:
            break
        if not raw_b64 or not raw_b64.strip():
            continue

        try:
            inspection = await asyncio.to_thread(inspect_reference_image, raw_b64, active_client)
        except Exception as insp_err:
            print(f"[ReferencePrep Notice] Inspection failed for ref #{orig_idx + 1}: {insp_err}; keeping original.")
            prepared.append(
                PreparedReferenceAsset(
                    original_index=orig_idx,
                    action="KEEP_AS_IS",
                    object_label=f"reference_{orig_idx + 1}",
                    reason=f"Inspection skipped ({type(insp_err).__name__}); kept original.",
                    image_b64=raw_b64,
                )
            )
            continue

        if not inspection.needs_preprocessing:
            label = inspection.distinct_objects[0].label if inspection.distinct_objects else f"reference_{orig_idx + 1}"
            cat = inspection.distinct_objects[0].category if inspection.distinct_objects else "product"
            preview_url = None
            if output_dir:
                decoded = decode_valid_image_b64(raw_b64)
                if decoded:
                    fn = f"prep_ref_{orig_idx + 1}_kept.png"
                    with open(os.path.join(output_dir, fn), "wb") as fp:
                        fp.write(decoded[0])
                    preview_url = f"/output/{fn}"
            prepared.append(
                PreparedReferenceAsset(
                    original_index=orig_idx,
                    action="KEEP_AS_IS",
                    object_label=label,
                    category=cat,
                    reason=inspection.reason or "Already a clean single-object #FFFFFF studio anchor.",
                    image_b64=raw_b64,
                    preview_url=preview_url,
                )
            )
            continue

        objects_to_isolate = inspection.distinct_objects[: max(1, max_refs - len(prepared))]
        if not objects_to_isolate:
            objects_to_isolate = [
                DetectedReferenceObject(
                    label=f"subject_{orig_idx + 1}",
                    category="product",
                    description="Primary hero subject in the reference image",
                )
            ]

        action_label: Literal["ISOLATE_WHITE_BG", "SPLIT_MULTI_OBJECT"] = (
            "SPLIT_MULTI_OBJECT" if (inspection.has_multiple_objects and len(objects_to_isolate) > 1) else "ISOLATE_WHITE_BG"
        )

        async def _isolate_one(obj_i: int, obj: DetectedReferenceObject) -> Optional[PreparedReferenceAsset]:
            try:
                iso_bytes = await asyncio.to_thread(
                    isolate_reference_object_with_nanobanana,
                    raw_b64,
                    obj.label,
                    obj.description,
                    "1:1",
                    active_client,
                )
                iso_b64 = base64.b64encode(iso_bytes).decode("utf-8")
                prev_url = None
                if output_dir:
                    safe_lbl = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in obj.label.lower())[:32] or f"obj_{obj_i + 1}"
                    fn = f"prep_ref_{orig_idx + 1}_{obj_i + 1}_{safe_lbl}.png"
                    with open(os.path.join(output_dir, fn), "wb") as fp:
                        fp.write(iso_bytes)
                    prev_url = f"/output/{fn}"
                return PreparedReferenceAsset(
                    original_index=orig_idx,
                    action=action_label,
                    object_label=obj.label,
                    category=obj.category,
                    reason=inspection.reason or (
                        "Split multi-object reference into isolated #FFFFFF anchor."
                        if action_label == "SPLIT_MULTI_OBJECT"
                        else "Isolated real-life background onto pure #FFFFFF studio anchor."
                    ),
                    image_b64=iso_b64,
                    preview_url=prev_url,
                )
            except Exception as iso_err:
                print(f"[ReferencePrep Notice] Nano Banana isolation failed for '{obj.label}': {iso_err}")
                return None

        isolated_results = await asyncio.gather(*(_isolate_one(j, o) for j, o in enumerate(objects_to_isolate)))
        valid_isolated = [r for r in isolated_results if r is not None]
        if valid_isolated:
            prepared.extend(valid_isolated[: max_refs - len(prepared)])
        else:
            prepared.append(
                PreparedReferenceAsset(
                    original_index=orig_idx,
                    action="KEEP_AS_IS",
                    object_label=f"reference_{orig_idx + 1}",
                    reason="Nano Banana isolation fallback: kept original image.",
                    image_b64=raw_b64,
                )
            )

    summary_details = {
        "input_count": len(reference_assets_b64),
        "output_count": len(prepared),
        "items": [
            {
                "original_index": p.original_index,
                "action": p.action,
                "object_label": p.object_label,
                "category": p.category,
                "reason": p.reason,
                "preview_url": p.preview_url,
            }
            for p in prepared
        ],
    }
    if event_callback:
        event_callback({
            "stage": "pre_production",
            "agent": "ReferencePrepAgent",
            "action": "PREPROCESS_REFERENCES",
            "details": summary_details,
        })
    return prepared
