---
name: vidgen-long-video
description: >-
  Directs, plans, generates, audits, self-heals, upscales, and stitches continuity-locked
  multi-shot and multi-act commercials and short films (20s to 120s+) without ADK using
  Gemini 4 Hydrogen (orchestration, Script Supervisor blocking, EditorAgent, and Agentic Video
  Understanding), Gemini Omni 1.2 Flash, Gemini 3.8 Flash TTS (with Third-Party Voice Generation
  audio-reference lip-sync and allowlist auto-fallback), Nano Banana 2.1 canonical character &
  location plates, and Lyria (`lyria-002`) 3-stem `-14 LUFS` audio mastering, plus deterministic
  OpenCV/FFMPEG DI & seam tools. Use when producing multi-shot brand commercials, product videos,
  spoken spokesperson films, TPVG/TTS voice-conditioned videos, or long-form storyboards with
  Pre-Prod Greenlight gating, non-destructive Take Bins, and Offline 360p -> Online 1080p Conform.
  Don't use for audio-only podcast feeds without video output or Google Slides deck editing.
---

# Director-Grade Multi-Shot Long-Video Production (`vidgen-long-video`)

Self-contained, **zero-ADK** studio film and commercial production skill combining **Gemini 4 Hydrogen** (`gemini-4-hydrogen`) orchestration/AVU, **Project Style Bible**, **Pre-Prod Greenlight Gate**, **Canonical Location Plates & 180° Script Supervisor Blocking**, **Per-Shot Take Bin ("Dailies")**, **Offline 360p → Online 1080p Conform**, **DI Color-Match & Film Grain**, **J-Cut / L-Cut EDL**, **3-Stem `-14 LUFS` Audio Mastering (TTS + Ambience + `lyria-002`)**, and **Mode E (`tpvg_tts`) with TPVG allowlist auto-fallback**. Never add burned-in subtitles or on-screen captions unless explicitly requested.

## Reference Manuals (Read Before Designing Prompts or Specs)
- **[director_craft_guide.md](references/director_craft_guide.md):** Project Style Bible, Vision Profile calibration, focal-length psychology (`24mm–100mm macro`), `15°` & `180°` Script Supervisor blocking, DI color-match/film grain, J/L-cut pacing, 3-stem `-14 LUFS` mastering, silent-camera & no-subtitle prompt hygiene, and the **8-Layer Director Prompt Architecture**.
- **[genmedia_eval_rubric.md](references/genmedia_eval_rubric.md):** **10-Category GenMedia Defect Taxonomy**, observable `fails_if` rules, automatic retry remedies, `--check-spec` pre-flight validation, and HITL Gate 1 & Gate 2 escalation handling.
- **[storyboard_spec.md](references/storyboard_spec.md):** Full JSON schemas for `VisionProfileSpec`, `ShotSpec` (`StoryboardEntrySpec`), `SceneSpec`, `WorkflowManifest` (including `takes`, `active_take_id`, `location_plates`, `audio_offset_sec`), and Modes A–E (`reference`, `i2v_chaining`, `video_extend`, `hybrid`, `tpvg_tts`).

## Prerequisites & Authentication
1. **System binaries:** `ffmpeg` and `ffprobe` on `PATH`; Python `>= 3.10` (`uv` recommended for zero-setup PEP 723 execution).
2. **Vertex AI ADC (recommended — required for TPVG audio-reference input & Lyria `lyria-002`):**
   ```bash
   export GOOGLE_GENAI_USE_VERTEXAI=True
   export GOOGLE_CLOUD_PROJECT="{your_gcp_project}"
   export GOOGLE_CLOUD_LOCATION="global"
   # Set SKILL_DIR to the installed skill location (~/.gemini/config/..., /google/src/files/head/depot/..., or local .agents/skills/vidgen-long-video)
   SKILL_DIR="${SKILL_DIR:-$HOME/.gemini/config/skills/vidgen-long-video}"
   ```
   *(Gemini API `GEMINI_API_KEY` is also supported for Modes A–D. TPVG audio-reference input requires an allowlisted Vertex AI project and `VIDGEN_ENABLE_TPVG_AUDIO_INPUT=true`; if the backend returns `"does not support audio input"`, `omni_direct` automatically latches `_TPVG_AUDIO_UNSUPPORTED = True`, strips audio parts, and retries cleanly without failing the shot.)*

---

## The Studio Filmmaking Workflow (`PRE-PROD → GREENLIGHT → DAILIES → CONFORM & DI MASTER`)

Never jump straight from a vague one-liner to expensive multi-minute video generation. Follow the studio pipeline (pass `--auto-approve` only when the user explicitly requests an unattended end-to-end batch run):

### Stage 1: `PLAN` — Project Style Bible, Vision Profile & 180° Continuity Strategy
1. Read [director_craft_guide.md](references/director_craft_guide.md) and choose the continuity/voice mode:
   - **Mode A (`reference`):** Parallel `#FFFFFF` R2V shots (`3s–15s`, `0.0s` hard-cuts) for multi-location montages.
   - **Mode B (`i2v_chaining`):** Shot 1 R2V → Shots `2..N` `<FIRST_FRAME>` `task="image_to_video"` (`3s–15s`).
   - **Mode C (`video_extend`):** Shot 1 R2V → Shots `2..N` `5.0s` `<VIDEO_0>` tail `task="extend"` (`3s–10s`) in one room.
   - **Mode D (`hybrid`):** Per-shot `mode_override` mixing `reference` across act breaks + `video_extend` within acts.
   - **Mode E (`tpvg_tts`):** **`gemini-3.8-flash-tts`** (`--tts-model gemini-3.8-tts` / `gemini-3.8-flash-tts`, `--tts-voice Kore`) generates studio `24 kHz` WAV voice tracks first → **`on_camera`** shots pass `<= 3.0s × 5` WAV chunks as TPVG `type: "audio"` R2V references (with automatic allowlist fallback if TPVG audio is unsupported), while **`off_camera_vo`** shots render pure diegetic foley and mix `-14 LUFS` 3-stem mastered audio.
2. Lock a **Project Style Bible** (`--style-bible`) and generate the **Vision Profile + Director Plan + Initial Storyboard** (`gemini-4-hydrogen`):
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --stage plan \
     --prompt "30s luxury botanical serum commercial: morning sanctuary hook, 100mm product-only macro formula showcase, and radiant close" \
     --reference path/to/studio_white_anchor.png \
     --mode tpvg_tts \
     --tts-voice Kore \
     --shots 3 \
     --output-dir ./output/serum_spot
   ```
   Inspect `./output/serum_spot/director_plan.md` and `./output/serum_spot/storyboard_defined.json` (verifying `style_anchor` / `style_bible`, `screen_direction`, `lighting_lens_note`, `location_id`, `audio_mode`, and `fails_if`).

### Stage 2: `DEFINE & GREENLIGHT GATE` — Spec Validation, Canonical Location Plates & Pre-Prod Pause
1. Validate speech WPM budgets (`<= 2.4 words/s`, finishing `~2s` before clip end), GA duration bounds (`3–15s` vs. `3–10s`), `15°` hard-cut angle variety, and reference files:
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --storyboard-json ./output/serum_spot/storyboard_defined.json \
     --vision-json ./output/serum_spot/director_plan.json \
     --reference path/to/studio_white_anchor.png \
     --check-spec \
     --output-dir ./output/serum_spot
   ```
2. **Pre-Prod Greenlight Gate (`--pause-after-preprod` → `--greenlight`):** Synthesizes the locked `style_bible`, Storyboard, and **1 canonical Nano Banana 2.1 `16:9` Location Plate** per recurring `location_id` (rendered strictly in `style_bible`, assigned to all shots sharing that `location_id`), saves `status="awaiting_approval"` in `run_manifest.json`, and exits cleanly before rolling Omni cameras:
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --storyboard-json ./output/serum_spot/storyboard_defined.json \
     --style-bible "Shot on 35mm cinema prime glass, warm travertine and amber-gold palette, 4:1 morning window key, zero subtitles" \
     --reference path/to/studio_white_anchor.png \
     --pause-after-preprod \
     --output-dir ./output/serum_spot
   ```
   *(For multi-scene `--scenes-json` plates, `--stage plates --style-bible "..."` also builds `plates_contact_sheet.png` for Gate 1 review.)*
   Inspect `run_manifest.json` (and any generated `location_*.png` plates via `read_file`), optionally edit `style_bible`, `screen_direction`, `lighting_lens_note`, or shot durations inside `run_manifest.json`, then **roll cameras with `--greenlight`**:
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --greenlight \
     --draft-mode --draft-resolution 360p --resolution 720p \
     --output-dir ./output/serum_spot
   ```

### Stage 3: `EXECUTE, DAILIES TAKE BIN & CONFORM / DI MASTER`
1. **End-to-End Execute (Offline 360p Draft + DI Color-Match + Film Grain + Lyria 3-Stem `-14 LUFS` Master):**
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --stage execute \
     --storyboard-json ./output/serum_spot/storyboard_defined.json \
     --vision-json ./output/serum_spot/director_plan.json \
     --style-bible "Shot on 35mm cinema prime glass, warm travertine and amber-gold palette, zero subtitles" \
     --reference path/to/studio_white_anchor.png \
     --mode tpvg_tts \
     --tts-model gemini-3.8-tts \
     --tts-voice Kore \
     --draft-mode --draft-resolution 360p --resolution 720p \
     --enable-color-match --film-grain 3.0 \
     --music-prompt "Warm minimalist cello and soft ambient Rhodes piano underscore, no vocals" \
     --dialogue-gain 1.0 --ambience-gain 0.85 --music-gain 0.35 \
     --max-attempts 3 \
     --output-dir ./output/serum_spot
   ```
2. **Non-Destructive Per-Shot Take Bin ("Dailies") & `--select-take`:**
   - Every render, retry, interpolation heal, and conform writes a versioned `shot_{i}_take_{n}.mp4` without overwriting Take 1, records metadata in `shot.takes`, sets `active_take_id`, and copies the winning take to `shot_{i}.mp4`.
   - Switch any shot's active take non-destructively and re-stitch (preserving DI color-match, film grain, J/L-cut EDL offsets, and 3-stem `-14 LUFS` mastering):
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --select-take 2:take_1 \
     --enable-color-match --film-grain 3.0 \
     --output-dir ./output/serum_spot
   ```
3. **Offline 360p/720p → Online 1080p Conform (`--conform-1080p`):**
   - Once picture lock is approved at `360p` (or `720p`), upscale only kept EDL shots to `1080p`, record `source="conform"` takes in the Take Bin, and re-stitch the DI-matched master:
   ```bash
   uv run "$SKILL_DIR/scripts/run_vidgen_workflow.py" \
     --conform-1080p \
     --enable-color-match --film-grain 3.0 \
     --output-dir ./output/serum_spot
   ```
4. **Automated Verification & HITL Gate 2:**
   - Every candidate clip is audited by Auto-Rater v2 (`gemini-4-hydrogen` `MediaProcessing.AGENTIC`) across the **10-Category GenMedia Defect Taxonomy** ([genmedia_eval_rubric.md](references/genmedia_eval_rubric.md)), injecting targeted director remedies on retries and `<FIRST_FRAME>+<LAST_FRAME>` interpolation self-healing on `--scenes-json` runs.
   - Always inspect `qa_contact_sheet.png` and `run_manifest.json` via `read_file`. If any shot remains `< quality_threshold` (or master seam `< 0.75`), `escalation_report.json` is written and the runner exits with code **`2`** (`HUMAN_REVIEW_REQUIRED`, unless `--auto-approve` is set). Re-run with `--resume` after edits so approved shots are reused untouched.

---

## Granular Direct Model, TTS/TPVG, Lyria & OpenCV/FFMPEG Subcommands

### 1. Direct Model, TTS, TPVG & AVU CLI (`scripts/omni_direct.py`)
```bash
# Synthesize a 24kHz studio WAV voice track via gemini-3.8-flash-tts (alias: gemini-3.8-tts)
uv run "$SKILL_DIR/scripts/omni_direct.py" synthesize-tts \
  --text "Cold-pressed golden botanicals lock pure bio-active potency inside every drop." \
  --tts-model gemini-3.8-tts \
  --voice Kore \
  --style "Warm, poised luxury narrator" \
  --output ./output/vo_shot_1.wav

# Generate a single R2V clip with #FFFFFF image anchor + TPVG voice audio reference
uv run "$SKILL_DIR/scripts/omni_direct.py" generate-clip \
  --prompt "50mm medium close-up at eye level inside sunlit travertine bathroom. The camera movement itself is completely silent." \
  --reference path/to/anchor.png \
  --audio-ref ./output/vo_shot_1.wav \
  --dialogue "Every morning begins with one luminous golden drop." \
  --output ./output/shot_1_tpvg.mp4

# Re-voice / lip-sync an existing video clip via untasked TPVG V2V speech dubbing
uv run "$SKILL_DIR/scripts/omni_direct.py" dub-clip \
  --video ./output/shot_1.mp4 \
  --voice ./output/vo_shot_1.wav \
  --dialogue "Every morning begins with one luminous golden drop." \
  --output ./output/shot_1_dubbed.mp4

# Generate a 16:9/9:16 scene plate, audit a clip/master (gemini-4-hydrogen AVU), or standalone upscale (<= 15s, 0 input tokens)
uv run "$SKILL_DIR/scripts/omni_direct.py" generate-image --prompt "Sunlit travertine vanity, no people" --output ./output/plate.png
uv run "$SKILL_DIR/scripts/omni_direct.py" rate-clip --video ./output/shot_1_tpvg.mp4 --prompt "..." --dialogue "..." --reference path/to/anchor.png
uv run "$SKILL_DIR/scripts/omni_direct.py" rate-master --video ./output/master.mp4 --shots 3 --shot-durations 10 8 10 --crossfade 0.08
uv run "$SKILL_DIR/scripts/omni_direct.py" upscale-clip --video ./output/draft_360p.mp4 --source-resolution 360p --target-resolution 1080p --output ./output/up_1080p.mp4
```

### 2. Deterministic OpenCV, DI Color-Match, 3-Stem Audio Mastering & Seam CLI (`scripts/media_ops.py`)
```bash
# Mix 3-stem audio (TTS VO + Native Ambience + Lyria Music) with -14 LUFS loudness normalization & sidechain ducking
uv run "$SKILL_DIR/scripts/media_ops.py" mux-voiceover \
  --video ./output/macro_diegetic.mp4 \
  --voice ./output/vo_shot_2.wav \
  --output ./output/macro_voiced.mp4

# Build labeled plate or QA contact sheet (PNGs or MP4s)
uv run "$SKILL_DIR/scripts/media_ops.py" contact-sheet \
  --inputs ./output/shot_1.mp4 ./output/shot_2.mp4 ./output/shot_3.mp4 \
  --labels "S1 | 0.96 PASS" "S2 | 0.95 PASS" "S3 | 0.94 PASS" \
  --cols 3 \
  --output ./output/qa_contact_sheet.png

# Seam alignment, R2V/jump-cut checks, audio tail telemetry & 80ms xfade stitch
uv run "$SKILL_DIR/scripts/media_ops.py" extract-tail --video shot_1.mp4 --seconds 5.0 --output shot_1_tail.mp4
uv run "$SKILL_DIR/scripts/media_ops.py" trim-seam --video raw_ext.mp4 --trim-seconds 5.0 --ref-last-frame shot_1_last.png --output shot_2.mp4
uv run "$SKILL_DIR/scripts/media_ops.py" stitch --videos shot_1.mp4 shot_2.mp4 shot_3.mp4 --crossfade 0.08 --output master.mp4
```

---

## Top Empirical Guardrails
1. **Keep `#FFFFFF` R2V, `<FIRST_FRAME>` (`task="image_to_video"`), and `<VIDEO_0>` (`task="extend"`) Mutually Exclusive:** Combining `# References` with `<FIRST_FRAME>` overrides frame-locking (`MAE` jumps `~2.5 → 55–99`); attaching images or audio to `task="extend"` fails Vertex AI validation.
2. **TPVG Audio-Reference Chunking (`<= 3.0s × 5`) & Allowlist Auto-Fallback:** Omni's `task="reference_to_video"` audio conditioning accepts up to `5 × 3.0s` WAV reference chunks (`split_wav_reference_chunks`) on allowlisted Vertex AI projects (`VIDGEN_ENABLE_TPVG_AUDIO_INPUT=true`); if Omni rejects audio input, `_TPVG_AUDIO_UNSUPPORTED` latches automatically and retries cleanly without audio parts.
3. **Zero Burned-In Subtitles or On-Screen Captions:** Never request subtitles/captions in prompts, and avoid enclosing spoken dialogue in quotation marks inside raw Omni prompts (use `A woman says: ...` or TPVG/TTS muxing).
4. **OpenCV Pixel-MAE Prefix Trim Over Blind `-ss 5.0`:** 4-frame VAE chunking places the echoed `5.0s` tail boundary across frames `117..120`; always trim via `trim_video_prefix` (`select='gte(n,best_idx)'`).
5. **Upscale Trimmed Winners Only (`<= 15s`):** Standalone `task="upscale"` (`total_input_tokens: 0`) supports `360p → 720p|1080p` and `720p → 1080p|4k` (not single-hop `360p → 4k`). Always upscale prefix-trimmed clips (`3s–15s`).
