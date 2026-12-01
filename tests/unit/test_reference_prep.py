# Copyright 2026 Google LLC. Author:Hill YU(xcyu@)
"""Unit tests for automatic Nano Banana `#FFFFFF` reference isolation and multi-object splitting."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.tools.reference_prep import (
    DetectedReferenceObject,
    ReferenceInspectionResult,
    isolate_reference_object_with_nanobanana,
    preprocess_reference_assets_async,
)


# Minimal 1x1 PNG bytes for valid base64 image decoding
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)
_PNG_1X1_B64 = base64.b64encode(_PNG_1X1).decode("utf-8")


def _fake_image_response(img_bytes: bytes, include_thought: bool = True):
    parts = []
    if include_thought:
        parts.append(SimpleNamespace(thought=True, inline_data=SimpleNamespace(data=b"DRAFT_THOUGHT")))
    parts.append(SimpleNamespace(thought=False, inline_data=SimpleNamespace(data=img_bytes)))
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=parts))])


@pytest.mark.asyncio
async def test_keep_clean_white_background_single_object(tmp_path):
    fake_client = MagicMock()
    inspection = ReferenceInspectionResult(
        has_non_white_background=False,
        has_multiple_objects=False,
        has_text_or_watermark=False,
        needs_preprocessing=False,
        reason="Already isolated on pure white.",
        distinct_objects=[
            DetectedReferenceObject(label="serum_bottle", category="product", description="Amber glass serum bottle")
        ],
    )
    fake_client.models.generate_content.return_value = SimpleNamespace(text=inspection.model_dump_json())

    res = await preprocess_reference_assets_async(
        [_PNG_1X1_B64],
        output_dir=str(tmp_path),
        client=fake_client,
    )
    assert len(res) == 1
    assert res[0].action == "KEEP_AS_IS"
    assert res[0].object_label == "serum_bottle"
    assert res[0].image_b64 == _PNG_1X1_B64
    # Only 1 inspection call, 0 Nano Banana generation calls
    assert fake_client.models.generate_content.call_count == 1


@pytest.mark.asyncio
async def test_isolate_real_life_background_to_white_anchor(tmp_path):
    fake_client = MagicMock()
    inspection = ReferenceInspectionResult(
        has_non_white_background=True,
        has_multiple_objects=False,
        has_text_or_watermark=False,
        needs_preprocessing=True,
        reason="Outdoor park background detected.",
        distinct_objects=[
            DetectedReferenceObject(label="red_panda", category="animal", description="Fluffy red panda with scarf")
        ],
    )
    fake_client.models.generate_content.side_effect = [
        SimpleNamespace(text=inspection.model_dump_json()),
        _fake_image_response(_PNG_1X1),
    ]

    res = await preprocess_reference_assets_async(
        [_PNG_1X1_B64],
        output_dir=str(tmp_path),
        client=fake_client,
    )
    assert len(res) == 1
    assert res[0].action == "ISOLATE_WHITE_BG"
    assert res[0].object_label == "red_panda"
    assert res[0].preview_url and "prep_ref_1_1_red_panda.png" in res[0].preview_url
    assert fake_client.models.generate_content.call_count == 2


@pytest.mark.asyncio
async def test_split_multi_object_image_into_separate_anchors(tmp_path):
    fake_client = MagicMock()
    inspection = ReferenceInspectionResult(
        has_non_white_background=True,
        has_multiple_objects=True,
        has_text_or_watermark=False,
        needs_preprocessing=True,
        reason="Spokesperson holding serum bottle in sunlit room.",
        distinct_objects=[
            DetectedReferenceObject(label="spokesperson", category="character", description="Woman in linen blazer"),
            DetectedReferenceObject(label="serum_bottle", category="product", description="Golden glass dropper bottle"),
        ],
    )
    fake_client.models.generate_content.side_effect = [
        SimpleNamespace(text=inspection.model_dump_json()),
        _fake_image_response(_PNG_1X1),
        _fake_image_response(_PNG_1X1),
    ]

    events = []
    res = await preprocess_reference_assets_async(
        [_PNG_1X1_B64],
        output_dir=str(tmp_path),
        client=fake_client,
        event_callback=events.append,
    )
    assert len(res) == 2
    assert all(r.action == "SPLIT_MULTI_OBJECT" for r in res)
    assert {r.object_label for r in res} == {"spokesperson", "serum_bottle"}
    assert len(events) == 1
    assert events[0]["action"] == "PREPROCESS_REFERENCES"
    assert events[0]["details"]["output_count"] == 2


def test_isolate_skips_thought_parts_and_uses_fallback_on_404():
    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = [
        RuntimeError("404 NotFound"),
        _fake_image_response(_PNG_1X1, include_thought=True),
    ]
    out = isolate_reference_object_with_nanobanana(
        _PNG_1X1_B64,
        object_label="sneaker",
        object_description="White running shoe",
        client=fake_client,
    )
    assert out == _PNG_1X1
    assert fake_client.models.generate_content.call_count == 2
