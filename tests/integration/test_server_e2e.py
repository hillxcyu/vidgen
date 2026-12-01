import pytest
from fastapi.testclient import TestClient
from app.fast_api_app import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_root_endpoint(client):
    response = client.get("/")
    assert response.status_code == 200


def test_start_and_stop_pipeline(client):
    response = client.post("/api/pipeline/start", json={
        "prompt": "Test prompt for server e2e",
        "num_shots": 2,
        "mode": "i2v_chaining"
    })
    assert response.status_code == 200
    data = response.json()
    assert "session_id" in data
    session_id = data["session_id"]

    # Check session status
    status_resp = client.get(f"/api/pipeline/session/{session_id}")
    assert status_resp.status_code == 200
    assert status_resp.json()["session_id"] == session_id

    # Stop pipeline
    stop_resp = client.post(f"/api/pipeline/stop/{session_id}")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["status"] == "stopped"


def test_runs_endpoint(client):
    response = client.get("/api/runs")
    assert response.status_code == 200
    assert "runs" in response.json()


def test_ui_exposes_new_studio_controls(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    for elem_id in (
        "mode-tpvg",
        "draftModeCheckbox",
        "ttsVoiceSelect",
        "storyboardEditorDetails",
        "masterAuditCard",
        "shotEditModal",
        "agentChatDrawer",
        "liveScreenplayBox",
        "applyLiveShotEvent",
        "shot-mini-steps",
        "rater-comment-box",
        "autoPreprocessRefsCheckbox",
        "prepRefsBtn",
    ):
        assert elem_id in html, f"Missing UI element: {elem_id}"


def test_tpvg_tts_and_draft_mode_start(client):
    response = client.post("/api/pipeline/start", json={
        "prompt": "Luxury serum spot",
        "num_shots": 2,
        "mode": "tpvg_tts",
        "draft_mode": True,
        "draft_resolution": "360p",
        "resolution": "720p",
        "tts_voice": "Kore",
        "tts_style": "Warm narrator",
        "max_attempts": 3,
    })
    assert response.status_code == 200
    sid = response.json()["session_id"]
    status_resp = client.get(f"/api/pipeline/session/{sid}")
    assert status_resp.status_code == 200
    req_data = status_resp.json()["request_data"]
    assert req_data["mode"] == "tpvg_tts"
    assert req_data["draft_mode"] is True
    client.post(f"/api/pipeline/stop/{sid}")


def test_shot_regenerate_endpoint_and_orphaned_session(client):
    resp = client.post("/api/pipeline/shot/regenerate", json={
        "shot_index": 2,
        "goal": "Warmer sunlight and slower camera push-in",
        "max_attempts": 3,
        "draft_mode": True,
        "shots": [
            {"shot_index": 1, "prompt": "Shot 1"},
            {"shot_index": 2, "prompt": "Shot 2"},
        ],
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["shot_index"] == 2
    sid = data["session_id"]
    client.post(f"/api/pipeline/stop/{sid}")


def test_upscale_omni_clip_validation_and_mock():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from app.tools.omni_client import upscale_omni_clip, validate_upscale_transition

    assert validate_upscale_transition("360p", "720p") == ("360p", "720p")
    assert validate_upscale_transition("360p", "1080p") == ("360p", "1080p")
    assert validate_upscale_transition("720p", "4K") == ("720p", "4k")
    with pytest.raises(ValueError):
        validate_upscale_transition("360p", "4k")

    fake_client = MagicMock()
    fake_client.interactions.create.return_value = SimpleNamespace(output=b"FAKE_UPSCALED_MP4")
    out = upscale_omni_clip(b"FAKE_360P_MP4", target_resolution="720p", source_resolution="360p", client=fake_client)
    assert out == b"FAKE_UPSCALED_MP4"
    call_kw = fake_client.interactions.create.call_args.kwargs
    assert call_kw["generation_config"]["video_config"]["task"] == "upscale"
    assert call_kw["response_format"]["resolution"] == "720p"


def test_agent_chat_endpoint_mocked(client, monkeypatch):
    from types import SimpleNamespace
    from google.adk.runners import Runner

    async def _fake_run_async(self, user_id, session_id, new_message):
        yield SimpleNamespace(
            author="vidgen_orchestrator",
            content=SimpleNamespace(parts=[
                SimpleNamespace(function_call=SimpleNamespace(name="screenwriter_agent"), text=None),
                SimpleNamespace(function_call=None, text="Here is your 3-shot storyboard plan."),
            ]),
        )

    monkeypatch.setattr(Runner, "run_async", _fake_run_async)
    resp = client.post("/api/agent/chat", json={"message": "Plan a 3-shot spot"})
    assert resp.status_code == 200
    data = resp.json()
    assert "session_id" in data
    assert "storyboard plan" in data["reply"]
    assert data["tool_calls"] == [{"agent": "vidgen_orchestrator", "tool": "screenwriter_agent"}]


def test_preprocess_references_endpoint_mocked(client, monkeypatch):
    from app.tools import reference_prep

    async def _fake_prep(reference_assets_b64, output_dir=None, max_refs=6, client=None, event_callback=None):
        return [
            reference_prep.PreparedReferenceAsset(
                original_index=0,
                action="SPLIT_MULTI_OBJECT",
                object_label="spokesperson",
                category="character",
                reason="Split composite reference.",
                image_b64=reference_assets_b64[0],
                preview_url="/output/prep_ref_1_1_spokesperson.png",
            ),
            reference_prep.PreparedReferenceAsset(
                original_index=0,
                action="SPLIT_MULTI_OBJECT",
                object_label="serum_bottle",
                category="product",
                reason="Split composite reference.",
                image_b64=reference_assets_b64[0],
                preview_url="/output/prep_ref_1_2_serum_bottle.png",
            ),
        ]

    monkeypatch.setattr(reference_prep, "preprocess_reference_assets_async", _fake_prep)
    resp = client.post("/api/references/preprocess", json={"reference_assets_b64": ["ZmFrZQ=="], "max_refs": 6})
    assert resp.status_code == 200
    data = resp.json()
    assert data["output_count"] == 2
    assert [it["object_label"] for it in data["items"]] == ["spokesperson", "serum_bottle"]
