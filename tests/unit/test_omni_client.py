from unittest.mock import MagicMock
from app.tools.omni_client import generate_omni_clip, build_omni_control_string


def test_build_omni_control_string_i2v():
    ctrl = build_omni_control_string(
        prompt="A red panda jumps onto a snowbank",
        input_image_b64="fake_base64_png",
        aspect_ratio="16:9",
        resolution="720p",
        duration=10
    )
    assert "# Sources <FIRST_FRAME>image_0.png" in ctrl
    assert "[aspect_ratio=16:9]" in ctrl
    assert "[resolution=720p]" in ctrl
    assert "[duration=10s]" in ctrl
    assert "A red panda jumps onto a snowbank" in ctrl


def test_build_omni_control_string_dual_anchor():
    ctrl = build_omni_control_string(
        prompt="A red panda adjusts goggles between shots",
        input_image_b64="fake_first_frame",
        end_image_b64="fake_last_frame",
        aspect_ratio="16:9",
        resolution="720p",
        duration=10
    )
    assert "# Sources <FIRST_FRAME>image_0.png <LAST_FRAME>image_1.png" in ctrl
    assert "[aspect_ratio=16:9]" in ctrl
    assert "A red panda adjusts goggles between shots" in ctrl


def test_build_omni_control_string_reference():
    ctrl = build_omni_control_string(
        prompt="skis down the mountain",
        reference_images_b64=["fake_ref_1", "fake_ref_2"],
        aspect_ratio="16:9",
        resolution="720p",
        duration=10
    )
    assert "# References <IMAGE_REF_0>[Character A]image_0.png <IMAGE_REF_1>[no_character]image_1.png" in ctrl
    assert "Character A, skis down the mountain" in ctrl


def test_build_omni_control_string_first_frame_precedence_over_reference():
    ctrl = build_omni_control_string(
        prompt="The runner accelerates across the bridge",
        input_image_b64="extracted_last_frame_b64",
        reference_images_b64=["original_studio_anchor_b64"],
        aspect_ratio="16:9",
        resolution="720p",
        duration=10
    )
    assert "# Sources <FIRST_FRAME>image_0.png" in ctrl
    assert "# References" not in ctrl
    assert "<IMAGE_REF_0>" not in ctrl
    assert "Character A" not in ctrl



def test_generate_omni_clip_mock_client():
    mock_client = MagicMock()
    mock_interaction = MagicMock()
    mock_interaction.output = b"fake_mp4_bytes"
    mock_client.interactions.create.return_value = mock_interaction

    clip_bytes = generate_omni_clip(
        prompt="Red panda skiing",
        client=mock_client
    )
    assert clip_bytes == b"fake_mp4_bytes"
    assert mock_client.interactions.create.called


def test_build_omni_control_string_video_extend():
    ctrl = build_omni_control_string(
        prompt="Character A sprints across the wet asphalt track",
        input_video_b64="fake_tail_video_b64",
        task="extend",
        reference_images_b64=["studio_white_anchor_b64"],
        voice_transcript="Built for race day speed.",
        aspect_ratio="16:9",
        resolution="720p",
        duration=10,
    )
    assert "# Sources <VIDEO_0>video_0.mp4" in ctrl
    assert "# References" not in ctrl
    assert "[aspect_ratio=" not in ctrl
    assert "[resolution=720p]" in ctrl
    assert "[duration=10s]" in ctrl
    assert "Extend this video:" in ctrl
    assert "Character A" not in ctrl
    assert "Built for race day speed." in ctrl


def test_generate_omni_clip_video_extend_fallback():
    import base64 as _b64

    mock_client = MagicMock()
    mock_interaction = MagicMock()
    mock_interaction.output = None
    mock_interaction.outputs = None
    mock_interaction.output_video = {
        "type": "video",
        "mime_type": "video/mp4",
        "data": _b64.b64encode(b"extended_mp4_bytes").decode("utf-8"),
    }
    mock_client.interactions.create.side_effect = [
        RuntimeError("404 Publisher model gemini-omni-1.2-flash not_found"),
        mock_interaction,
    ]

    clip_bytes = generate_omni_clip(
        prompt="Continue walking forward",
        input_video_b64="fake_tail_b64",
        task="extend",
        client=mock_client,
    )
    assert clip_bytes == b"extended_mp4_bytes"
    assert mock_client.interactions.create.call_count == 2
    first_call_kwargs = mock_client.interactions.create.call_args_list[0].kwargs
    second_call_kwargs = mock_client.interactions.create.call_args_list[1].kwargs
    assert first_call_kwargs["generation_config"] == {"video_config": {"task": "extend"}}
    assert first_call_kwargs["response_format"] == {"type": "video"}
    assert second_call_kwargs["model"] != first_call_kwargs["model"]


def test_split_voice_transcript_across_shots():
    from app.agents.pipeline import split_voice_transcript_across_shots

    parts = split_voice_transcript_across_shots(
        "Engineered for cold mornings. Responsive cushion on wet pavement. Finish strong in the city.",
        3,
    )
    assert len(parts) == 3
    assert parts[0] == "Engineered for cold mornings."
    assert parts[1] == "Responsive cushion on wet pavement."
    assert parts[2] == "Finish strong in the city."


def test_generate_omni_clip_speech_edit_fallback():
    import base64 as _b64

    mock_client = MagicMock()
    mock_interaction = MagicMock()
    mock_interaction.output = None
    mock_interaction.outputs = None
    mock_interaction.output_video = {
        "type": "video",
        "mime_type": "video/mp4",
        "data": _b64.b64encode(b"speech_safe_extended_mp4").decode("utf-8"),
    }
    mock_client.interactions.create.side_effect = [
        RuntimeError("400 The model is currently unable to process speech edits."),
        mock_interaction,
    ]

    clip_bytes = generate_omni_clip(
        prompt="Continue walking forward",
        input_video_b64=_b64.b64encode(b"not_a_real_mp4_so_returns_orig").decode("utf-8"),
        task="extend",
        voice_transcript="Warm in winter wind.",
        model_override="gemini-omni-flash-preview",
        client=mock_client,
    )
    assert clip_bytes == b"speech_safe_extended_mp4"
    assert mock_client.interactions.create.call_count == 2


def test_generate_omni_clip_r2v_uses_native_task_parameter():
    mock_client = MagicMock()
    mock_interaction = MagicMock()
    mock_interaction.output = b"r2v_scene_mp4_bytes"
    mock_client.interactions.create.return_value = mock_interaction

    clip_bytes = generate_omni_clip(
        prompt="walks out of a warm urban boutique cafe onto a misty winter sidewalk",
        reference_images_b64=["studio_white_anchor_b64"],
        voice_transcript="Engineered for the city street.",
        aspect_ratio="16:9",
        resolution="720p",
        duration=10,
        client=mock_client,
    )
    assert clip_bytes == b"r2v_scene_mp4_bytes"
    call_kwargs = mock_client.interactions.create.call_args.kwargs
    assert call_kwargs["generation_config"] == {
        "video_config": {"task": "reference_to_video"}
    }
    assert call_kwargs["response_format"] == {
        "type": "video",
        "aspect_ratio": "16:9",
        "duration": "10s",
        "resolution": "720p",
    }
    sent_text = call_kwargs["input"][0]["text"]
    assert "Character A" in sent_text
    assert "Engineered for the city street." in sent_text
    assert "<FIRST_FRAME>" not in sent_text
    assert "# References" not in sent_text
    assert "[aspect_ratio=" not in sent_text


def test_generate_omni_clip_i2v_shot2_omits_r2v_task_and_refs():
    mock_client = MagicMock()
    mock_interaction = MagicMock()
    mock_interaction.output = b"i2v_shot2_mp4_bytes"
    mock_client.interactions.create.return_value = mock_interaction

    clip_bytes = generate_omni_clip(
        prompt="Continuing seamlessly, the model stands inside an ascending mountain gondola",
        input_image_b64="shot1_last_frame_b64",
        reference_images_b64=["studio_white_anchor_b64"],
        aspect_ratio="16:9",
        resolution="720p",
        duration=10,
        client=mock_client,
    )
    assert clip_bytes == b"i2v_shot2_mp4_bytes"
    call_kwargs = mock_client.interactions.create.call_args.kwargs
    assert call_kwargs["generation_config"] == {"video_config": {"task": "image_to_video"}}
    assert call_kwargs["response_format"] == {
        "type": "video",
        "aspect_ratio": "16:9",
        "duration": "10s",
        "resolution": "720p",
    }
    sent_text = call_kwargs["input"][0]["text"]
    assert "# Sources <FIRST_FRAME>image_0.png" in sent_text
    assert "Use this image as the starting frame." in sent_text
    assert "# References" not in sent_text


def test_generate_omni_clip_extend_shot2_omits_ref_images_and_sets_extend_task():
    mock_client = MagicMock()
    mock_interaction = MagicMock()
    mock_interaction.output = b"extend_shot2_mp4_bytes"
    mock_client.interactions.create.return_value = mock_interaction

    clip_bytes = generate_omni_clip(
        prompt="Continue walking forward smoothly inside the boutique cafe",
        input_video_b64="c2hvdDFfdGFpbF81c19iNjQ=",
        task="extend",
        reference_images_b64=["c3R1ZGlvX3doaXRlX2FuY2hvcl9iNjQ="],
        model_override="gemini-omni-flash-preview",
        aspect_ratio="16:9",
        resolution="720p",
        duration=10,
        client=mock_client,
    )
    assert clip_bytes == b"extend_shot2_mp4_bytes"
    call_kwargs = mock_client.interactions.create.call_args.kwargs
    assert call_kwargs["generation_config"] == {"video_config": {"task": "extend"}}
    assert len(call_kwargs["input"]) == 2
    assert [p["type"] for p in call_kwargs["input"]] == ["text", "video"]
    sent_text = call_kwargs["input"][0]["text"]
    assert "# Sources <VIDEO_0>video_0.mp4" in sent_text
    assert "# References" not in sent_text


def test_app_tts_client_and_tpvg_audio_attachment():
    from app.tools.tts_client import normalize_tts_model_name, split_wav_reference_chunks, synthesize_tts_wav

    assert normalize_tts_model_name("gemini-3.8-tts") == "gemini-3.8-flash-tts"
    pcm = b"\x00\x01" * 24000 * 4  # 4 seconds at 24kHz 16-bit mono
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(
        candidates=[MagicMock(content=MagicMock(parts=[MagicMock(inline_data=MagicMock(data=pcm))]))]
    )
    wav_bytes, meta = synthesize_tts_wav("Hello world.", voice_name="Kore", model_name="gemini-3.8-tts", client=mock_client)
    assert wav_bytes.startswith(b"RIFF")
    assert meta["model"] == "gemini-3.8-flash-tts"
    assert len(split_wav_reference_chunks(wav_bytes, chunk_sec=3.0, max_chunks=5)) == 2

    # Verify generate_omni_clip attaches audio parts on R2V and omits on extend
    omni_client = MagicMock()
    omni_client.interactions.create.return_value = MagicMock(output=b"tpvg_r2v_bytes")
    out = generate_omni_clip(
        prompt="walks in loft",
        task="reference_to_video",
        reference_images_b64=["aW1nX2I2NA=="],
        reference_audio_b64=["YXVkX2I2NF8x", "YXVkX2I2NF8y"],
        client=omni_client,
    )
    assert out == b"tpvg_r2v_bytes"
    sent_types = [p["type"] for p in omni_client.interactions.create.call_args.kwargs["input"]]
    assert sent_types == ["text", "image", "audio", "audio"]


def test_generate_omni_clip_sanitizes_data_uri_and_rejects_corrupt_or_urls():
    import base64

    fake_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    jpeg_b64 = base64.b64encode(fake_jpeg).decode("ascii")
    # Wrap with data URI prefix + embedded newlines (as produced by FileReader / frontend)
    data_uri_jpeg = f"data:image/jpeg;base64,{jpeg_b64[:8]}\n{jpeg_b64[8:]} "
    wav_b64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVE").decode("ascii")
    data_uri_wav = f"data:audio/wav;base64,{wav_b64}"

    omni_client = MagicMock()
    omni_client.interactions.create.return_value = MagicMock(output=b"clean_r2v_bytes")

    out = generate_omni_clip(
        prompt="product showcase",
        task="reference_to_video",
        reference_images_b64=[
            data_uri_jpeg,
            "https://example.com/not_base64.png",
            "/api/gcs/showcase/run1/asset.png",
            "corrupt!!!not_b64",
        ],
        reference_audio_b64=[data_uri_wav],
        client=omni_client,
    )
    assert out == b"clean_r2v_bytes"
    sent_parts = omni_client.interactions.create.call_args.kwargs["input"]
    assert [p["type"] for p in sent_parts] == ["text", "image", "audio"]
    assert sent_parts[1]["data"] == jpeg_b64
    assert sent_parts[1]["mime_type"] == "image/jpeg"
    assert sent_parts[2]["data"] == wav_b64
    assert sent_parts[2]["mime_type"] == "audio/wav"


def test_generate_omni_clip_auto_disables_tpvg_when_audio_input_unsupported():
    import base64
    from app.tools.omni_client import is_tpvg_audio_available, reset_tpvg_audio_availability

    reset_tpvg_audio_availability()
    img_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    wav_b64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVE").decode("ascii")

    omni_client = MagicMock()
    omni_client.interactions.create.side_effect = [
        RuntimeError("Error code: 400 - {'error': {'message': 'Unable to submit request because This model does not support audio input.', 'code': 'invalid_request'}}"),
        MagicMock(output=b"fallback_no_audio_bytes"),
    ]
    try:
        out = generate_omni_clip(
            prompt="walks in loft",
            task="reference_to_video",
            reference_images_b64=[img_b64],
            reference_audio_b64=[wav_b64],
            client=omni_client,
        )
        assert out == b"fallback_no_audio_bytes"
        assert omni_client.interactions.create.call_count == 2
        retry_types = [p["type"] for p in omni_client.interactions.create.call_args_list[1].kwargs["input"]]
        assert retry_types == ["text", "image"]
        assert is_tpvg_audio_available() is False
    finally:
        reset_tpvg_audio_availability()


def test_upscale_omni_clip_skips_when_already_at_target_resolution():
    from unittest.mock import patch
    from app.tools.omni_client import upscale_omni_clip

    mock_client = MagicMock()
    orig_bytes = b"already_720p_mp4_bytes" * 10
    with patch("app.tools.omni_client._probe_video_resolution_tier", return_value="720p"):
        out = upscale_omni_clip(orig_bytes, target_resolution="720p", source_resolution="360p", client=mock_client)
    assert out == orig_bytes
    mock_client.interactions.create.assert_not_called()

    # Also verify graceful fallback if backend rejects same-resolution upsampling
    mock_client2 = MagicMock()
    mock_client2.interactions.create.side_effect = RuntimeError(
        "Error code: 400 - {'error': {'message': 'Upsampling from source resolution 720p to target resolution 720p is not supported.', 'code': 'invalid_request'}}"
    )
    with patch("app.tools.omni_client._probe_video_resolution_tier", return_value=None):
        out2 = upscale_omni_clip(orig_bytes, target_resolution="720p", source_resolution="360p", client=mock_client2)
    assert out2 == orig_bytes


