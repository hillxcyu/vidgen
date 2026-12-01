# Gemini Omni 1.2 / 1.5 Model Preferences & Production Workarounds

This local knowledge base codifies official Google Cloud Gemini Omni best practices, API constraints, and empirical benchmark workarounds used by the `vidgen-omni` ADK agents and auto-preprocessing pipeline.

## 1. Reference Image Preferences (Auto-Prep via Nano Banana)
- **Pure `#FFFFFF` Studio-White Isolation:** Real-life, outdoor, or cluttered backgrounds in R2V reference images cause relighting halos and drop character/SKU consistency (`~0.45`). Isolating each subject onto a pure `#FFFFFF` studio-white backdrop via `gemini-nano-banana-2.1` (fallback `gemini-3.1-flash-image-preview`) lifts consistency to **`~0.95`**.
- **One Subject/Object per Reference Image (Max 6 Sweet Spot):** Omni 1.2 Flash supports up to **6 reference images** (e.g., up to 2 characters with 3 refs each, or 1 clean anchor per distinct character/product/prop). When multiple subjects/objects appear in a single photo (e.g., a model holding a product, or multiple SKUs side-by-side), split them into **separate `#FFFFFF` isolated anchors**—one per object—capped at 6 total.
- **No Watermarks, Text Overlays, or Letterbox Bars:** Clean out overlaid logos, price tags, watermarks, and black letterbox bars before passing reference images to Omni, as they propagate into generated frames.

## 2. Explicit `video_config.task` & Input Mutual Exclusivity
- **Always pass explicit `task` + `response_format`:** Omitting `generation_config={"video_config": {"task": "reference_to_video"}}` when attaching a single `#FFFFFF` image causes Omni to default to I2V, locking Frame 0 to the literal white studio backdrop (`MAE < 12.0`).
- **Mutual Exclusivity:**
  - Never combine `# References` (`reference_images_b64`) with `<FIRST_FRAME>` (`input_image_b64`) on `task="image_to_video"` — `# References` overrides Frame-0 locking (`MAE` jumps `~2.5 -> 55-99`).
  - Never attach image or audio references to `task="extend"` — Vertex AI validation rejects them or returns empty outputs. Use hybrid `Shot 1 = reference_to_video` -> `Shots 2..N = extend` (`5.0s` video tail only).

## 3. Prompting & Dialogue Hygiene
- **Avoid Quotation Marks Around Speech:** Per Google Cloud Omni Best Practices, use a colon (`:`) instead of quotation marks (`"`) to denote speech so Omni does not render literal subtitle text onto the video:
  - *Avoid:* `A woman says: "My name is Clara."`
  - *Preferred:* `A woman says: My name is Clara.`
- **Explicit Single-Shot Phrasing:** Omni defaults to multi-cut narrative montages unless explicitly constrained. Include `"In a single unbroken continuous shot, no scene cuts"` for single-take shots.
- **Simple Edit Prompts:** When editing an existing clip, keep instructions concise and append `"Keep everything else the same."`
- **Speech Pacing Budget:** Keep spoken dialogue `<= 12` words per `10s` shot (`<= 2.2 words/sec`, finishing `~2s` before clip end) to prevent trailing speech cutoffs (`trailing_rms_db > -26 dBFS`).

## 4. Audio, Upscale, Duration & Seam Workarounds
- **Audio Preservation vs. Regeneration:** Any audio track on an input video causes Omni to preserve/adapt it. Strip audio (`-an`) to regenerate audio from scratch. If `video_extend` hits `speech_edit` errors on a talking tail, sanitize the `5.0s` tail to its trailing `1.4s` room-tone bed before falling back to `-an`.
- **TPVG Voice Reference (`reference_to_video` / untasked dubbing):** Slice `gemini-3.8-flash-tts` WAV tracks into `<= 3.0s x 5` RIFF WAV chunks on Vertex AI (`GOOGLE_CLOUD_LOCATION="global"`).
- **Duration & Resolution Bounds:** `3s-15s` for T2V/I2V/R2V/Edit; `3s-10s` for `video_extend` and `<FIRST_FRAME>+<LAST_FRAME>` interpolation.
- **Standalone `task="upscale"` (`<= 15s`, `0` input tokens):** Supported hops are `360p -> 720p/1080p` and `720p -> 1080p/4k` (never single-hop `360p -> 4k`).
- **4-Frame VAE Seam Alignment:** On `video_extend` (`5.0s` tail), align prefix trim via OpenCV pixel-MAE across `frames 117..120` rather than blind `-ss 5.0`.
