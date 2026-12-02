# Film & Art Director Craft Guide (`vidgen-long-video`)

Process discipline produces a technically valid video. Art direction and cinematographic craft produce a film viewers remember. Read this guide during **Stage 1 (`PLAN`)** and **Stage 2 (`DEFINE` / Greenlight Gate)** before generating scene plates or rolling Omni cameras.

---

## 1. Calibrating the Vision Profile (`VisionProfileSpec`) & Project Style Bible

Every multi-shot commercial or short film requires a shared `VisionProfileSpec` (`director_plan.json` / `--vision-json`) and a **locked Project Style Bible** (`--style-bible` / `style_bible`) so parallel scenes, Nano Banana 2.1 character & location plates, and retries speak one visual language without medium drift:

| Dimension | Director Decision | Concrete Example |
| :--- | :--- | :--- |
| **Project Style Bible** | Locked visual medium, rendering aesthetic, texture, and palette enforced verbatim on every shot & Nano Banana plate | `"1980s Japanese cel sakuga 2D animation, hand-inked outlines, gouache backgrounds, 35mm cel grain"` or `"Shot on large-format digital cinema sensor, vintage primes, warm travertine & amber palette, zero subtitles"` |
| **Emotional Arc** | Visual emotion per act (*how the frame feels*, not just plot) | `Act 1 Hook`: crisp morning clarity → `Act 2 SKU Hero`: tactile sculptural intimacy → `Act 3 Proof`: effortless warmth → `Act 4 CTA`: luminous confidence |
| **Camera Philosophy** | Relationship of lens to subject (`observer`, `companion`, `macro_showcase`) | `"Companion camera at eye-level that glides with the subject's breath, shifting to 100mm macro stillness on product hero beats."` |
| **Primary Focal Lengths** | 2–3 disciplined focal lengths across the entire film (avoid random zoom jumps) | `[35, 85, 100]` (`35mm` environmental context, `85mm` shallow-DOF portrait, `100mm` macro product detail) |
| **Motivated Lighting** | Every key light has an in-world physical source + fixed contrast ratio | `"Soft directional morning sunlight through tall architectural linen curtains (key-to-fill 2:1, 5200K daylight, subtle warm 3400K rim bounce)."` |
| **3-Color Palette (`60/30/10`)** | Dominant (`60%`), secondary (`30%`), accent (`10%`) + **forbidden colors** | Palette: `["warm travertine ivory", "sage botanical green", "burnished amber gold"]`; Forbidden: `["neon cyan", "harsh magenta", "pure studio white"]` |
| **Audio & Voice Route** | `on_camera`, `off_camera_vo`, `diegetic_only`, or `tpvg_tts` (`gemini-3.8-flash-tts`) + `lyria-002` underscore | `"Mode E tpvg_tts with Kore voice + subtle Lyria cello underscore, mastered to -14 LUFS across 3 stems."` |
| **Verbatim `style_anchor`** | 1-paragraph visual signature appended verbatim to every image & video prompt | `"Shot on large-format digital cinema sensor with vintage prime glass, natural skin micro-texture, soft highlight roll-off, warm travertine and amber-gold palette, zero artificial text overlays."` |

---

## 2. Lens Psychology & Focal-Length Grammar

Choose focal lengths for emotional intent—never leave lens perspective to chance:

| Focal Length | Optical & Emotional Character | Best Use in Multi-Shot Production |
| :--- | :--- | :--- |
| **`24mm`** | Expansive spatial depth, dynamic perspective, architectural scale | Establishing shots, full-body athletic motion, modern retail interiors |
| **`35mm`** | Natural human field of view; places subject organically inside environment | Walk-and-talk hooks, lifestyle context, medium-wide storytelling (`MWS` / `MS`) |
| **`50mm`** | Neutral, composed, honest proportion with zero facial distortion | Balanced waist-up dialogue coverage (`MS` / `MCU`), tabletop demonstrations |
| **`85mm`** | Flattering compression, creamy shallow depth-of-field isolation | Intimate beauty/apparel close-ups (`MCU` / `CU`), emotional reaction beats |
| **`100mm` Macro** | Extreme tactile surface detail, specular micro-highlights, compressed backdrop | Zero-human product SKU hero acts (`CU` / `ECU`), fabric weave, serum droplets, watch/footwear craft |

---

## 3. Script Supervisor Blocking, Location Plates & Editorial Rules

1. **The 15-Degree Rule (Hard Cuts in Mode A / Scene Breaks):**
   - Consecutive shots joined by a `0.0s` hard cut **must** shift camera angle by at least `15°` or step framing by at least one shot size (e.g., `35mm MS` → `85mm CU`). Cutting between two near-identical `MS` eye-level angles reads as an accidental jump-cut glitch (`--check-spec` flags duplicate adjacent angles on hard cuts).
2. **The 180-Degree Axis of Action (`screen_direction` & `lighting_lens_note`):**
   - Establish a consistent left-to-right screen axis within each scene (`screen_direction`, e.g., `"moving left-to-right, facing camera-right"`) and consistent key-light/lens continuity (`lighting_lens_note`, e.g., `"5200K morning sun from frame-left, 35mm shallow DOF"`). Reversing light direction or eyeline mid-scene disorients the viewer.
3. **Canonical Location Plates (`location_id`):**
   - Tag every shot in a recurring space with the same snake_case `location_id` (e.g., `rainy_rooftop`). Nano Banana 2.1 (`gemini-nano-banana-2.1`) generates **1 canonical `16:9` environment plate** rendered strictly in `style_bible`, and every shot sharing that `location_id` conditions on that plate so architectural geometry never mutates across cuts.
4. **Motivated Camera Movement Only:**
   - Move the camera because the subject or story beat moves:
     - **Dolly-in (`push-in`):** Focusing attention, quiet realization, hero reveal.
     - **Lateral tracking:** Paralleling stride energy (footwear, apparel lookbooks).
     - **Locked-off tripod (`static`):** Composed luxury stillness; explicitly write `"locked-off tripod, stationary frame"` so the model does not drift.
5. **Non-Literal Idiom Staging:**
   - Never turn figures of speech in dialogue into literal props (e.g., if VO says *"unlocking radiant mornings"*, do **not** render a physical brass key). Stage only grounded physical props that belong naturally in the scene and produce coherent foley.

---

## 4. The 8-Layer Director Prompt Architecture

`optimize_shot_prompt_direct` (`gemini-4-hydrogen`) compiles every shot into an 8-layer temporal prompt under ~75 words while enforcing strict GenMedia prompt hygiene and `_ensure_style_bible_in_prompt`:

```text
[1. SHOT SIZE, LENS & ANGLE]  35mm medium close-up at eye level,
[2. FRAME ROLE ANCHOR]        ("Use this image as the starting frame." | "Extend this video: continue seamlessly..." | R2V immediate scene-opening)
[3. ENVIRONMENT & DEPTH]      inside a sunlit travertine sanctuary with soft linen curtains in the background,
[4. 180° BLOCKING & ACTION]   moving left-to-right, the subject holds the closed amber dropper bottle at chest height and turns toward the window light,
[5. TEMPORAL PROGRESSION]     gradually raising the bottle as morning sunbeams catch the glass collar over the shot,
[6. MOTIVATED LIGHTING]       lit by 5200K directional window key light from frame-left (2:1 soft fill, warm amber rim),
[7. AUDIO / VOICE ROUTE]      (On-camera dialogue | TPVG voice ref | Off-camera VO -> closed lips + diegetic foley only) + "The camera movement itself is completely silent."
[8. VERBATIM STYLE BIBLE]     <style_bible / VisionProfileSpec.style_anchor>
```

### Prompt Hygiene Guardrails
- **Avoid Letterbox Triggers & Burned-In Subtitles:** Never write `"widescreen"`, `"2.39:1"`, `"anamorphic black bars"`, `"cinema letterbox"`, `"subtitles"`, or `"captions"` inside video prompts—those tokens cause video models to burn black bars or gibberish text into frames. Avoid quotation marks around dialogue in raw prompts (use `Subject says: ...` or TPVG/TTS muxing).
- **Silent Camera Mechanics:** Always include `"The camera movement itself is completely silent."` on dolly/crane/tracking shots so the audio decoder does not hallucinate mechanical servo whirring or wind whooshes.
- **Separate On-Camera Speech vs. Off-Camera VO:**
  - When `audio_mode="off_camera_vo"`, **omit spoken dialogue from the Omni prompt** and explicitly state `"subject's lips remain naturally closed; subtle diegetic room tone and natural foley only, zero background music"`, then master the `gemini-3.8-flash-tts` WAV via `mix_soundtrack_into_video`.
  - When `audio_mode="on_camera"` in `--mode tpvg_tts`, attach the `gemini-3.8-flash-tts` `<= 3.0s` WAV reference chunks (`type: "audio"`) under `task="reference_to_video"` so Omni lip-syncs the actor natively in that exact TTS voice timbre (automatically falling back without audio parts if the project lacks TPVG allowlisting).

---

## 5. Studio Post-Production: Dailies, Conform, DI Grading & 3-Stem `-14 LUFS` Mastering

1. **Pre-Prod Greenlight Gate (`--pause-after-preprod` → `--greenlight`):** Freeze Style Bible, Storyboard, and Nano Banana Location Plates (`status="awaiting_approval"`), review/refine in `run_manifest.json`, then roll cameras with `--greenlight`.
2. **Per-Shot Take Bin ("Dailies") & Offline → Online Conform:** Every render/retry writes `shot_{i}_take_{n}.mp4` non-destructively (`--select-take <shot_index>:<take_id>` switches winners without re-rendering). Iterate fast in `--draft-mode --draft-resolution 360p`, then run `--conform-1080p` to promote only kept EDL shots to `1080p`.
3. **DI Color-Match & Film Grain (`stitch_videos_with_edl`):** Enable `--enable-color-match` (Reinhard CIE LAB mean/std transfer anchored to Shot 1) and subtle `--film-grain` (`0.0–15.0`, e.g., `2.5–4.0`) to unify per-shot Omni renders into one coherent film stock.
4. **J-Cut / L-Cut EDL Pacing (`audio_offset_sec`):** Use negative `audio_offset_sec` (`-0.3` to `-0.8s`) for **J-cuts** (next speaker's voice leads before the visual cut) and positive `audio_offset_sec` (`+0.3` to `+0.8s`) for **L-cuts** (current voice or room tone trails cleanly across the cut).
5. **3-Stem `-14 LUFS` Audio Mastering (`mix_soundtrack_into_video` + `lyria-002`):** Balance Dialogue/VO (`--dialogue-gain 1.0`), Native Ambience (`--ambience-gain 0.85`), and Vertex AI Lyria instrumental score (`--music-prompt`, `--music-gain 0.35`) with automatic sidechain ducking and EBU R128 `-14 LUFS` loudness normalization (`--no-normalize-lufs` to bypass).
