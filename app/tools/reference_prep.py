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


class PlannedAssetSpec(BaseModel):
    """A canonical character, animal, product, or prop anchor planned ahead for the storyboard."""

    asset_id: str = Field(description="Stable snake_case ID (e.g. 'barnaby_terrier', 'mia_girl', 'red_dog_bowl').")
    label: str = Field(description="Human-readable short name.")
    category: Literal["character", "product", "prop", "animal", "environment", "other"] = "character"
    description: str = Field(description="Exact, consistent visual design description for Nano Banana anchor generation.")
    reuse_existing_asset_id: Optional[str] = Field(
        default=None,
        description="If reusing an already-uploaded canonical anchor as-is, put its asset_id here.",
    )
    derived_from_asset_id: Optional[str] = Field(
        default=None,
        description="If generating a new outfit/state variant of an existing character/object, put the base canonical asset_id here so Nano Banana preserves identity.",
    )


class ShotAssetAssignment(BaseModel):
    """Maps a 1-based scene_number to ONLY the asset_ids actually appearing in that shot."""

    scene_number: int
    asset_ids: List[str] = Field(default_factory=list)


class ShotAssetPlan(BaseModel):
    """Full pre-production asset plan across all shots."""

    assets: List[PlannedAssetSpec] = Field(default_factory=list)
    shot_assignments: List[ShotAssetAssignment] = Field(default_factory=list)


def _call_nanobanana_image(
    contents: List[Any],
    aspect_ratio: str = "1:1",
    client: Optional[genai.Client] = None,
) -> bytes:
    """Invokes Nano Banana (with fallback model) and extracts final non-thought image bytes."""
    active_client = client or get_genai_client(timeout_ms=Config().RATER_TIMEOUT_MS)
    cfg = types.GenerateContentConfig(
        response_modalities=["IMAGE"],
        image_config=types.ImageConfig(aspect_ratio=aspect_ratio),
    )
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
        raise RuntimeError("Nano Banana returned no non-thought image bytes.")
    return final_img_bytes


def generate_anchor_with_nanobanana(
    label: str,
    description: str,
    category: str = "character",
    base_anchor_b64: Optional[str] = None,
    aspect_ratio: str = "1:1",
    client: Optional[genai.Client] = None,
    style_bible: Optional[str] = None,
) -> bytes:
    """Generates a canonical `#FFFFFF` studio anchor (or identity-locked variant) via Nano Banana."""
    style_clause = (
        f"LOCKED PROJECT ART STYLE (MANDATORY): Render strictly in this visual style — {style_bible.strip()}. "
        "Do NOT switch to photorealism if the style specifies animation, illustration, cel shading, claymation, or stylized art. "
        if style_bible and style_bible.strip()
        else ""
    )
    medium_prefix = "canonical" if (style_bible and style_bible.strip()) else "photorealistic canonical"
    env_prefix = "clean cinematic" if (style_bible and style_bible.strip()) else "clean, photorealistic cinematic"

    contents: List[Any] = []
    if base_anchor_b64:
        decoded = decode_valid_image_b64(base_anchor_b64)
        if decoded:
            contents.append(types.Part.from_bytes(data=decoded[0], mime_type=decoded[1]))
            prompt = (
                f"Generate a new reference anchor of the EXACT SAME identity from the attached image, updated as '{label}': {description}. "
                f"{style_clause}"
                "STRICT IDENTITY LOCK: Preserve the exact facial features, age, hair/fur color & markings, body proportions, and unique traits from the attached canonical anchor. "
                "Render centered on a seamless pure solid white (#FFFFFF) background with clean even lighting, full subject visible, zero text or watermarks."
            )
            contents.append(prompt)
            return _call_nanobanana_image(contents, aspect_ratio=aspect_ratio, client=client)

    if category == "environment":
        prompt = (
            f"Create a {env_prefix} location reference plate for '{label}': {description}. "
            f"{style_clause}"
            "No characters or people in frame, cohesive lighting, zero text, zero watermarks, full edge-to-edge composition."
        )
        return _call_nanobanana_image([prompt], aspect_ratio="16:9", client=client)

    prompt = (
        f"Create a {medium_prefix} reference anchor of a single isolated {category} '{label}': {description}. "
        f"{style_clause}"
        "Centered on a seamless, pure solid white (#FFFFFF) background. Clean even lighting, sharp focus, "
        "full body/object clearly visible without cropping, zero background clutter, zero text, zero watermarks."
    )
    return _call_nanobanana_image([prompt], aspect_ratio=aspect_ratio, client=client)


async def plan_and_generate_shot_assets_async(
    state: Any,
    output_dir: Optional[str] = None,
    client: Optional[genai.Client] = None,
    event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> List[Any]:
    """Plans canonical character/object anchors across the storyboard, reuses existing anchors,
    generates missing/variant anchors via Nano Banana, and assigns per-shot `asset_ids`."""
    from app.state import ReferenceAsset

    if not state.storyboard:
        return list(state.asset_library or [])

    active_client = client or get_genai_client(timeout_ms=Config().RATER_TIMEOUT_MS)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    # 1. Seed library with any existing user-uploaded / prepped anchors
    library_by_id: Dict[str, ReferenceAsset] = {a.asset_id: a for a in (state.asset_library or [])}
    if not library_by_id and state.reference_assets_b64:
        meta_list = state.preprocessed_reference_metadata or []
        for idx, b64_img in enumerate(state.reference_assets_b64):
            meta = meta_list[idx] if idx < len(meta_list) else {}
            raw_lbl = str(meta.get("object_label") or f"user_ref_{idx + 1}")
            aid = "".join(c if c.isalnum() or c == "_" else "_" for c in raw_lbl.lower()).strip("_") or f"user_ref_{idx + 1}"
            if aid in library_by_id:
                aid = f"{aid}_{idx + 1}"
            prev_url = meta.get("preview_url")
            if not prev_url and output_dir:
                decoded = decode_valid_image_b64(b64_img)
                if decoded:
                    fn = f"anchor_{aid}.png"
                    with open(os.path.join(output_dir, fn), "wb") as fp:
                        fp.write(decoded[0])
                    prev_url = f"/output/{fn}"
            library_by_id[aid] = ReferenceAsset(
                asset_id=aid,
                label=raw_lbl,
                category=meta.get("category") if meta.get("category") in ("character", "product", "prop", "animal", "environment", "other") else "product",
                description=str(meta.get("reason") or f"User-provided canonical anchor: {raw_lbl}"),
                source="user_upload",
                image_b64=b64_img,
                preview_url=prev_url,
            )

    existing_summary = [
        {"asset_id": a.asset_id, "label": a.label, "category": a.category, "description": a.description}
        for a in library_by_id.values()
    ]
    scenes_summary = [
        {
            "scene_number": sb.scene_number,
            "camera_angle": sb.camera_angle,
            "location_id": getattr(sb, "location_id", None),
            "description": sb.description,
            "mode_override": sb.mode_override,
        }
        for sb in state.storyboard
    ]

    loc_to_scenes: Dict[str, List[int]] = {}
    for sb in state.storyboard:
        raw_loc = getattr(sb, "location_id", None)
        loc = raw_loc.strip() if isinstance(raw_loc, str) and raw_loc.strip() else None
        if loc:
            loc_to_scenes.setdefault(loc, []).append(sb.scene_number)
    recurring_locations = {loc: snums for loc, snums in loc_to_scenes.items() if len(snums) >= 2}
    location_line = ""
    if loc_to_scenes:
        location_line = f"Scene Locations (`location_id` -> scene_numbers): {json.dumps(loc_to_scenes, ensure_ascii=False)}\n"
        if recurring_locations:
            location_line += (
                "Recurring Locations (2+ scenes — MUST each have 1 canonical `category='environment'` location plate): "
                f"{json.dumps(recurring_locations, ensure_ascii=False)}\n"
            )

    style_bible = getattr(state, "style_bible", None)
    style_bible_line = (
        f"Locked Project Style Bible (EVERY asset description and generated anchor MUST match this exact visual medium & art style): {style_bible}\n"
        if style_bible and str(style_bible).strip()
        else ""
    )
    plan_prompt = (
        "You are the Pre-Production Asset Planner for a multi-shot Gemini Omni R2V commercial.\n"
        f"Original Brief: {state.original_intent}\n"
        f"{style_bible_line}"
        f"{location_line}"
        f"Existing Canonical Anchors (MUST REUSE whenever possible): {json.dumps(existing_summary, ensure_ascii=False)}\n"
        f"Storyboard Scenes: {json.dumps(scenes_summary, ensure_ascii=False)}\n\n"
        "RULES:\n"
        "1. Identify all recurring hero characters, animals, products, and signature props across the storyboard (typically 1 to 5 total canonical anchors).\n"
        "2. ALWAYS reuse an existing anchor's `asset_id` (`reuse_existing_asset_id`) if that character/object already exists.\n"
        "3. Only define a NEW anchor if a shot introduces a character/animal/object NOT in existing anchors, OR if a shot requires a distinct visual state/outfit variant — "
        "in which case set `derived_from_asset_id` to the base character/object's `asset_id` so Nano Banana preserves exact identity.\n"
        "4. For each recurring `location_id` (appearing in 2+ scenes), define 1 canonical `category='environment'` location plate anchor "
        "(describing the physical setting, architecture, and atmosphere with zero people/characters, rendered in the project style_bible) "
        "and assign that location plate's `asset_id` in `shot_assignments` to EVERY scene sharing that `location_id`.\n"
        "5. In `shot_assignments`, assign EACH `scene_number` ONLY the `asset_ids` (1 to 4 max) that ACTUALLY appear on screen in that shot. Do NOT include absent characters/objects.\n"
        "Return strict JSON matching the schema."
    )

    try:
        resp = await asyncio.to_thread(
            active_client.models.generate_content,
            model=Config().ORCHESTRATOR_MODEL,
            contents=[plan_prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ShotAssetPlan,
                temperature=0.1,
            ),
        )
        plan = ShotAssetPlan.model_validate(json.loads((resp.text or "").strip()))
    except Exception as plan_err:
        print(f"[AssetPlanner Notice] Falling back to existing anchors: {plan_err}")
        state.asset_library = list(library_by_id.values())
        all_ids = list(library_by_id.keys())[:MAX_OMNI_IMAGE_REFS]
        for sb in state.storyboard:
            if not sb.asset_ids:
                sb.asset_ids = list(all_ids)
        return state.asset_library

    # 2. Generate base new anchors first, then derived variants (so base_anchor_b64 is ready!)
    base_specs = [a for a in plan.assets if not a.reuse_existing_asset_id and not a.derived_from_asset_id and a.asset_id not in library_by_id]
    variant_specs = [a for a in plan.assets if not a.reuse_existing_asset_id and a.derived_from_asset_id and a.asset_id not in library_by_id]

    async def _gen_spec(spec: PlannedAssetSpec) -> Optional[ReferenceAsset]:
        base_b64 = None
        src_kind: Literal["user_upload", "nano_banana_generated", "nano_banana_variant"] = "nano_banana_generated"
        if spec.derived_from_asset_id and spec.derived_from_asset_id in library_by_id:
            base_b64 = library_by_id[spec.derived_from_asset_id].image_b64
            src_kind = "nano_banana_variant"
        try:
            img_bytes = await asyncio.to_thread(
                generate_anchor_with_nanobanana,
                spec.label,
                spec.description,
                spec.category,
                base_b64,
                "16:9" if spec.category == "environment" else "1:1",
                active_client,
                style_bible,
            )
            img_b64 = base64.b64encode(img_bytes).decode("utf-8")
            prev_url = None
            if output_dir:
                safe_id = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in spec.asset_id.lower())[:40] or "anchor"
                fn = f"anchor_{safe_id}.png"
                with open(os.path.join(output_dir, fn), "wb") as fp:
                    fp.write(img_bytes)
                prev_url = f"/output/{fn}"
            return ReferenceAsset(
                asset_id=spec.asset_id,
                label=spec.label,
                category=spec.category,
                description=spec.description,
                source=src_kind,
                derived_from_asset_id=spec.derived_from_asset_id if src_kind == "nano_banana_variant" else None,
                image_b64=img_b64,
                preview_url=prev_url,
            )
        except Exception as gen_err:
            print(f"[AssetPlanner Notice] Nano Banana anchor generation failed for '{spec.asset_id}': {gen_err}")
            return None

    # Cap total new generated anchors per run to 5-6 for latency/cost discipline
    for batch in (base_specs[:5], variant_specs[:2]):
        if not batch:
            continue
        results = await asyncio.gather(*(_gen_spec(sp) for sp in batch))
        for res_asset in results:
            if res_asset is not None:
                library_by_id[res_asset.asset_id] = res_asset

    # 3. Bind per-shot asset_ids strictly to valid assets in library_by_id
    assign_map = {a.scene_number: a.asset_ids for a in plan.shot_assignments}
    for sb in state.storyboard:
        raw_ids = assign_map.get(sb.scene_number) or []
        valid_ids = [aid for aid in raw_ids if aid in library_by_id][:MAX_OMNI_IMAGE_REFS]
        if not valid_ids and library_by_id:
            valid_ids = list(library_by_id.keys())[:MAX_OMNI_IMAGE_REFS]
        sb.asset_ids = valid_ids

    # 3b. Deterministic post-check: keep/assign any generated environment anchor across recurring location_ids (2+ scenes)
    if recurring_locations:
        env_assets = [a for a in library_by_id.values() if a.category == "environment"]
        for loc in recurring_locations:
            loc_norm = "".join(c if c.isalnum() or c == "_" else "_" for c in loc.lower()).strip("_")
            matched_env_id: Optional[str] = None
            for sb in state.storyboard:
                if (getattr(sb, "location_id", None) or "").strip() == loc:
                    for aid in sb.asset_ids:
                        asset = library_by_id.get(aid)
                        if asset and asset.category == "environment":
                            matched_env_id = aid
                            break
                if matched_env_id:
                    break
            if not matched_env_id and env_assets:
                for asset in env_assets:
                    aid_norm = asset.asset_id.lower()
                    lbl_norm = "".join(c if c.isalnum() or c == "_" else "_" for c in asset.label.lower()).strip("_")
                    if (
                        loc_norm in aid_norm
                        or aid_norm in loc_norm
                        or (lbl_norm and (loc_norm in lbl_norm or lbl_norm in loc_norm))
                    ):
                        matched_env_id = asset.asset_id
                        break
                if not matched_env_id and len(recurring_locations) == 1 and len(env_assets) == 1:
                    matched_env_id = env_assets[0].asset_id

            if matched_env_id:
                for sb in state.storyboard:
                    if (getattr(sb, "location_id", None) or "").strip() == loc:
                        if matched_env_id not in sb.asset_ids:
                            if len(sb.asset_ids) < MAX_OMNI_IMAGE_REFS:
                                sb.asset_ids.append(matched_env_id)
                            else:
                                sb.asset_ids[-1] = matched_env_id

    state.asset_library = list(library_by_id.values())
    # Keep state.reference_assets_b64 populated for backward compatibility with R2V helpers
    if not state.reference_assets_b64 and state.asset_library:
        state.reference_assets_b64 = [a.image_b64 for a in state.asset_library[:MAX_OMNI_IMAGE_REFS] if a.image_b64]

    plan_details = {
        "total_assets": len(state.asset_library),
        "assets": [
            {
                "asset_id": a.asset_id,
                "label": a.label,
                "category": a.category,
                "description": a.description,
                "source": a.source,
                "derived_from_asset_id": a.derived_from_asset_id,
                "preview_url": a.preview_url,
            }
            for a in state.asset_library
        ],
        "shot_assignments": [
            {"scene_number": sb.scene_number, "asset_ids": list(sb.asset_ids)}
            for sb in state.storyboard
        ],
    }
    if event_callback:
        event_callback({
            "stage": "pre_production",
            "agent": "AssetPlannerAgent",
            "action": "PLAN_SHOT_ASSETS",
            "details": plan_details,
        })
    return state.asset_library
