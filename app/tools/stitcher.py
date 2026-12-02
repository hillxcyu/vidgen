import os
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import cv2
import numpy as np


def _video_stream_duration(path: str) -> float:
    """Returns the video stream duration in seconds via OpenCV."""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return 0.0
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return 0.0
    fps = cap.get(cv2.CAP_PROP_FPS)
    frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
    cap.release()
    if fps <= 0 or frames <= 0:
        return 0.0
    return float(frames / fps)


def _has_audio_stream(path: str) -> bool:
    """Checks whether an MP4 file contains at least one audio stream."""
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=index", "-of", "csv=p=0", path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return bool(res.stdout.decode("utf-8", errors="ignore").strip())
    except Exception:
        return False


def _stitch_filter_complex(
    video_paths: List[str],
    output_path: str,
    crossfade_seconds: float = 0.08,
) -> None:
    """Normalizes heterogeneous clips and applies seamless boundary xfade + equal-power acrossfade."""
    n = len(video_paths)
    has_audio_flags = [_has_audio_stream(p) for p in video_paths]
    any_have_audio = any(has_audio_flags)
    durations = [max(0.1, _video_stream_duration(p)) for p in video_paths]

    # Probe target dimensions from clip 0
    cap = cv2.VideoCapture(video_paths[0])
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    cap.release()
    w = max(2, w - (w % 2))
    h = max(2, h - (h % 2))
    fps_int = max(1, int(round(fps)))

    use_crossfade = (
        n > 1
        and crossfade_seconds > 0.0
        and all(d >= max(0.5, crossfade_seconds * 4.0) for d in durations)
    )
    xf_dur = round(crossfade_seconds, 4) if use_crossfade else 0.0

    cmd = ["ffmpeg", "-y"]
    for p in video_paths:
        cmd.extend(["-i", os.path.abspath(p)])

    filter_parts = []
    for idx in range(n):
        d_idx = durations[idx]
        filter_parts.append(
            f"[{idx}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
            f"trim=duration={d_idx:.6f},setpts=PTS-STARTPTS,"
            f"fps={fps_int},settb=1/{fps_int},format=yuv420p,setsar=1[v{idx}]"
        )
        if any_have_audio:
            if has_audio_flags[idx]:
                filter_parts.append(
                    f"[{idx}:a:0]aresample=48000,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad=whole_dur={d_idx:.6f},atrim=0:{d_idx:.6f},asetpts=PTS-STARTPTS[a{idx}]"
                )
            else:
                filter_parts.append(
                    f"anullsrc=r=48000:cl=stereo,atrim=0:{d_idx:.6f},asetpts=PTS-STARTPTS[a{idx}]"
                )

    if use_crossfade:
        prev_v = "[v0]"
        cum_dur = durations[0]
        for idx in range(1, n):
            offset = max(0.0, cum_dur - xf_dur)
            is_last = idx == n - 1
            out_v = "[outv]" if is_last else f"[vx{idx}]"
            cfr_suffix = "" if is_last else f",fps={fps_int},settb=1/{fps_int}"
            filter_parts.append(
                f"{prev_v}[v{idx}]xfade=transition=fade:duration={xf_dur:.4f}:offset={offset:.4f}{cfr_suffix}{out_v}"
            )
            cum_dur = offset + durations[idx]
            prev_v = out_v

        if any_have_audio:
            prev_a = "[a0]"
            for idx in range(1, n):
                out_a = "[outa]" if idx == n - 1 else f"[ax{idx}]"
                filter_parts.append(
                    f"{prev_a}[a{idx}]acrossfade=d={xf_dur:.4f}:c1=qsin:c2=qsin{out_a}"
                )
                prev_a = out_a
    else:
        if any_have_audio:
            concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(n))
            filter_parts.append(f"{concat_inputs}concat=n={n}:v=1:a=1[outv][outa]")
        else:
            concat_inputs = "".join(f"[v{i}]" for i in range(n))
            filter_parts.append(f"{concat_inputs}concat=n={n}:v=1:a=0[outv]")

    filter_complex = ";".join(filter_parts)
    if any_have_audio:
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[outv]", "-map", "[outa]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18",
            "-video_track_timescale", "90000",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart",
            os.path.abspath(output_path),
        ])
    else:
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[outv]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18",
            "-video_track_timescale", "90000",
            "-movflags", "+faststart",
            os.path.abspath(output_path),
        ])

    subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def stitch_videos(
    video_paths: List[str],
    output_path: str,
    crossfade_seconds: float = 0.08,
) -> str:
    """Stitches multiple MP4 video files together into a single MP4 video file.

    When multi-clip inputs carry audio tracks, normalizes streams via `filter_complex`
    and applies a synchronized micro-crossfade (`xfade` + equal-power `acrossfade`) to
    prevent 10s boundary audio clicks/cutoffs and container timescale mismatches.
    """
    if not video_paths:
        raise ValueError("video_paths list cannot be empty")

    for path in video_paths:
        if not os.path.exists(path):
            raise FileNotFoundError(f"Input video file not found: {path}")

    abs_out = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(abs_out), exist_ok=True)
    expected_dur = sum(_video_stream_duration(p) for p in video_paths)
    any_have_audio = len(video_paths) > 1 and any(_has_audio_stream(p) for p in video_paths)

    if any_have_audio:
        try:
            _stitch_filter_complex(video_paths, abs_out, crossfade_seconds=crossfade_seconds)
            return abs_out
        except subprocess.CalledProcessError as re_err:
            if crossfade_seconds > 0.0:
                try:
                    _stitch_filter_complex(video_paths, abs_out, crossfade_seconds=0.0)
                    return abs_out
                except subprocess.CalledProcessError as concat_err:
                    raise RuntimeError(
                        f"FFMPEG audio-crossfade and concat fallback stitching failed: "
                        f"{concat_err.stderr.decode('utf-8', errors='ignore')}"
                    ) from concat_err
            raise RuntimeError(
                f"FFMPEG audio-crossfade stitching failed: {re_err.stderr.decode('utf-8', errors='ignore')}"
            ) from re_err

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        manifest_path = f.name
        for path in video_paths:
            f.write(f"file '{os.path.abspath(path)}'\n")

    cmd = [
        "ffmpeg",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", manifest_path,
        "-c", "copy",
        abs_out,
    ]

    try:
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        actual_dur = _video_stream_duration(abs_out)
        if expected_dur > 0 and abs(actual_dur - expected_dur) > max(1.0, 0.1 * expected_dur):
            print(
                f"[FFMPEG Stitcher Notice] Stream-copy duration mismatch "
                f"(expected {expected_dur:.2f}s, got {actual_dur:.2f}s); re-stitching via filter_complex."
            )
            _stitch_filter_complex(video_paths, abs_out, crossfade_seconds=0.0)
    except subprocess.CalledProcessError as e:
        try:
            _stitch_filter_complex(video_paths, abs_out, crossfade_seconds=0.0)
        except subprocess.CalledProcessError as re_err:
            raise RuntimeError(f"FFMPEG stitching failed: {re_err.stderr.decode('utf-8')}") from e
    finally:
        if os.path.exists(manifest_path):
            os.remove(manifest_path)

    return abs_out


def compute_clip_lab_stats(
    video_path: str,
    sample_frames: int = 8,
) -> Optional[Tuple[np.ndarray, np.ndarray]]:
    """Computes per-channel CIE LAB (mean, std) statistics across evenly sampled frames."""
    if not video_path or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
        return None
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None

    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        n_samples = max(1, int(sample_frames or 8))
        frames: List[np.ndarray] = []

        if total_frames > 0:
            if total_frames <= n_samples:
                indices = list(range(total_frames))
            else:
                indices = sorted({int(round(i * (total_frames - 1) / (n_samples - 1))) for i in range(n_samples)})
            for idx in indices:
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ok, frame = cap.read()
                if ok and frame is not None and frame.size > 0:
                    frames.append(frame)

        if not frames:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            while len(frames) < n_samples:
                ok, frame = cap.read()
                if not ok or frame is None or frame.size == 0:
                    break
                frames.append(frame)

        if not frames:
            return None

        means = []
        stds = []
        for frame in frames:
            lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB).astype(np.float32)
            mean, std = cv2.meanStdDev(lab)
            means.append(mean.reshape(3))
            stds.append(std.reshape(3))

        means_arr = np.stack(means, axis=0)
        stds_arr = np.stack(stds, axis=0)
        global_mean = np.mean(means_arr, axis=0).astype(np.float32)
        global_var = np.mean(stds_arr ** 2 + (means_arr - global_mean) ** 2, axis=0)
        global_std = np.maximum(np.sqrt(global_var), 1e-3).astype(np.float32)
        return global_mean, global_std
    finally:
        cap.release()


def color_match_clip_to_reference(
    src_path: str,
    ref_stats: Tuple[np.ndarray, np.ndarray],
    dst_path: str,
    strength: float = 0.65,
) -> str:
    """Applies Reinhard LAB mean/std color transfer from `ref_stats` onto `src_path`, preserving audio."""
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"Source clip not found: {src_path}")

    abs_src = os.path.abspath(src_path)
    abs_dst = os.path.abspath(dst_path)
    os.makedirs(os.path.dirname(abs_dst), exist_ok=True)

    blend = max(0.0, min(1.0, float(strength)))
    if ref_stats is None or blend <= 0.0:
        if abs_src != abs_dst:
            shutil.copy2(abs_src, abs_dst)
        return abs_dst

    src_stats = compute_clip_lab_stats(abs_src)
    if src_stats is None:
        if abs_src != abs_dst:
            shutil.copy2(abs_src, abs_dst)
        return abs_dst

    src_mean, src_std = src_stats
    ref_mean, ref_std = ref_stats
    src_mean = np.asarray(src_mean, dtype=np.float32).reshape(3)
    src_std = np.maximum(np.asarray(src_std, dtype=np.float32).reshape(3), 1e-3)
    ref_mean = np.asarray(ref_mean, dtype=np.float32).reshape(3)
    ref_std = np.maximum(np.asarray(ref_std, dtype=np.float32).reshape(3), 1e-3)

    ratio = np.clip(ref_std / src_std, 0.5, 2.0).astype(np.float32)
    alpha = ((1.0 - blend) + blend * ratio).astype(np.float32)
    beta = (blend * (ref_mean - src_mean * ratio)).astype(np.float32)

    cap = cv2.VideoCapture(abs_src)
    if not cap.isOpened():
        if abs_src != abs_dst:
            shutil.copy2(abs_src, abs_dst)
        return abs_dst

    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
    if fps <= 0.0 or fps > 240.0:
        fps = 24.0

    ok, first_frame = cap.read()
    if not ok or first_frame is None or first_frame.size == 0:
        cap.release()
        if abs_src != abs_dst:
            shutil.copy2(abs_src, abs_dst)
        return abs_dst

    h, w = first_frame.shape[:2]
    has_audio = _has_audio_stream(abs_src)
    fd, tmp_out = tempfile.mkstemp(suffix=".mp4", dir=os.path.dirname(abs_dst))
    os.close(fd)

    cmd: List[str] = [
        "ffmpeg", "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{w}x{h}",
        "-r", f"{fps:.6f}",
        "-i", "-",
    ]
    if has_audio:
        cmd.extend([
            "-i", abs_src,
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18",
            "-video_track_timescale", "90000",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart",
            tmp_out,
        ])
    else:
        cmd.extend([
            "-map", "0:v:0",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18",
            "-video_track_timescale", "90000",
            "-movflags", "+faststart",
            tmp_out,
        ])

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        frame = first_frame
        while True:
            lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB).astype(np.float32)
            matched_lab = np.clip(lab * alpha + beta, 0.0, 255.0).astype(np.uint8)
            matched_bgr = cv2.cvtColor(matched_lab, cv2.COLOR_LAB2BGR)
            if proc.stdin is not None:
                proc.stdin.write(matched_bgr.tobytes())
            ok, frame = cap.read()
            if not ok or frame is None or frame.size == 0:
                break
        if proc.stdin is not None:
            proc.stdin.close()
        _, stderr_bytes = proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(
                f"FFMPEG color-match pass failed: {stderr_bytes.decode('utf-8', errors='ignore')}"
            )
        os.replace(tmp_out, abs_dst)
    except Exception:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        raise
    finally:
        cap.release()

    return abs_dst


def stitch_videos_with_edl(
    clip_map: Dict[int, str],
    edl_items: List[Dict[str, Any]],
    output_path: str,
    enable_color_match: bool = False,
    film_grain: float = 0.0,
) -> str:
    """Stitches clips according to an Edit Decision List (trim In/Out, reorder, J/L cuts, DI color match & grain).

    Args:
        clip_map: Mapping of 1-based `shot_index` -> local MP4 file path.
        edl_items: Ordered list of EDL dicts (`shot_index`, `order`, `trim_start_sec`,
            `trim_end_sec`, `transition_out`, optional `audio_offset_sec`).
        output_path: Target MP4 output path.
        enable_color_match: When True and 2+ clips are present, Reinhard-matches subsequent clips
            to the first kept clip's CIE LAB palette.
        film_grain: Optional unified film grain strength (`0.0` to `15.0`).

    Returns:
        Absolute path to the rendered master MP4.
    """
    if not edl_items:
        raise ValueError("edl_items cannot be empty")

    sorted_items = sorted(edl_items, key=lambda x: int(x.get("order", 0)))
    resolved: List[Dict[str, Any]] = []
    for item in sorted_items:
        s_idx = int(item["shot_index"])
        path = clip_map.get(s_idx)
        if not path or not os.path.exists(path):
            raise FileNotFoundError(f"EDL shot #{s_idx} video not found: {path}")
        raw_dur = max(0.5, _video_stream_duration(path))
        t_start = max(0.0, float(item.get("trim_start_sec") or 0.0))
        t_end_raw = item.get("trim_end_sec")
        t_end = raw_dur if t_end_raw is None else min(raw_dur, float(t_end_raw))
        if t_end <= t_start + 0.25:
            t_start = 0.0
            t_end = raw_dur
        trans = str(item.get("transition_out") or "hard_cut").strip().lower()
        raw_audio_off = float(item.get("audio_offset_sec") or 0.0)
        audio_off = round(max(-1.5, min(1.5, raw_audio_off)), 3)
        resolved.append({
            "shot_index": s_idx,
            "path": os.path.abspath(path),
            "raw_dur": raw_dur,
            "trim_start": round(t_start, 3),
            "trim_end": round(t_end, 3),
            "kept_dur": max(0.25, round(t_end - t_start, 3)),
            "transition_out": trans,
            "audio_offset_sec": audio_off,
        })

    if resolved:
        resolved[-1]["audio_offset_sec"] = 0.0

    abs_out = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(abs_out), exist_ok=True)
    grain = max(0.0, min(15.0, float(film_grain or 0.0)))

    with tempfile.TemporaryDirectory() as cm_tmpdir:
        if enable_color_match and len(resolved) >= 2:
            ref_stats = compute_clip_lab_stats(resolved[0]["path"])
            if ref_stats is not None:
                for idx in range(1, len(resolved)):
                    matched_path = os.path.join(cm_tmpdir, f"cm_{idx}_{resolved[idx]['shot_index']}.mp4")
                    resolved[idx]["path"] = color_match_clip_to_reference(
                        resolved[idx]["path"],
                        ref_stats,
                        matched_path,
                    )

        # Probe target dimensions from first resolved clip
        cap = cv2.VideoCapture(resolved[0]["path"])
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
        fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
        cap.release()
        w = max(2, w - (w % 2))
        h = max(2, h - (h % 2))
        fps_int = max(1, int(round(fps)))

        n = len(resolved)
        has_audio_flags = [_has_audio_stream(r["path"]) for r in resolved]
        any_have_audio = any(has_audio_flags)
        any_audio_offset = (
            any_have_audio
            and n > 1
            and any(abs(r["audio_offset_sec"]) > 0.01 for r in resolved[:-1])
        )
        any_xfade = n > 1 and any(
            r["transition_out"] == "crossfade_80ms" and r["kept_dur"] >= 0.5
            for r in resolved[:-1]
        )

        cmd = ["ffmpeg", "-y"]
        for r in resolved:
            cmd.extend(["-i", r["path"]])

        filter_parts: List[str] = []
        for idx, r in enumerate(resolved):
            t0 = r["trim_start"]
            t1 = r["trim_end"]
            d_kept = r["kept_dur"]
            filter_parts.append(
                f"[{idx}:v:0]trim=start={t0:.4f}:end={t1:.4f},setpts=PTS-STARTPTS,"
                f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
                f"fps={fps_int},settb=1/{fps_int},format=yuv420p,setsar=1[v{idx}]"
            )
            if any_have_audio and not any_audio_offset:
                if has_audio_flags[idx]:
                    filter_parts.append(
                        f"[{idx}:a:0]atrim=start={t0:.4f}:end={t1:.4f},asetpts=PTS-STARTPTS,"
                        f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                        f"apad=whole_dur={d_kept:.4f},atrim=0:{d_kept:.4f},asetpts=PTS-STARTPTS[a{idx}]"
                    )
                else:
                    filter_parts.append(
                        f"anullsrc=r=48000:cl=stereo,atrim=0:{d_kept:.4f},asetpts=PTS-STARTPTS[a{idx}]"
                    )

        v_out_label = "[v_pre]" if grain > 0.0 else "[outv]"

        if n == 1:
            filter_parts.append(f"[v0]copy{v_out_label}")
            if any_have_audio:
                filter_parts.append("[a0]acopy[outa]")
        else:
            v_starts: List[float] = [0.0]
            v_ends: List[float] = [resolved[0]["kept_dur"]]

            if any_xfade:
                prev_v = "[v0]"
                cum_dur = resolved[0]["kept_dur"]
                for idx in range(1, n):
                    prev_trans = resolved[idx - 1]["transition_out"]
                    xf_dur = 0.08 if (prev_trans == "crossfade_80ms" and resolved[idx]["kept_dur"] >= 0.5) else 0.001
                    offset = max(0.0, cum_dur - xf_dur)
                    v_starts.append(offset)
                    v_ends.append(offset + resolved[idx]["kept_dur"])
                    is_last = idx == n - 1
                    out_v = v_out_label if is_last else f"[vx{idx}]"
                    cfr_suffix = "" if is_last else f",fps={fps_int},settb=1/{fps_int}"
                    filter_parts.append(
                        f"{prev_v}[v{idx}]xfade=transition=fade:duration={xf_dur:.4f}:offset={offset:.4f}{cfr_suffix}{out_v}"
                    )
                    cum_dur = offset + resolved[idx]["kept_dur"]
                    prev_v = out_v

                if any_have_audio and not any_audio_offset:
                    prev_a = "[a0]"
                    for idx in range(1, n):
                        prev_trans = resolved[idx - 1]["transition_out"]
                        xf_dur = 0.08 if prev_trans == "crossfade_80ms" else 0.001
                        out_a = "[outa]" if idx == n - 1 else f"[ax{idx}]"
                        filter_parts.append(
                            f"{prev_a}[a{idx}]acrossfade=d={xf_dur:.4f}:c1=qsin:c2=qsin{out_a}"
                        )
                        prev_a = out_a
            else:
                cur_t = resolved[0]["kept_dur"]
                for idx in range(1, n):
                    v_starts.append(cur_t)
                    cur_t += resolved[idx]["kept_dur"]
                    v_ends.append(cur_t)

                if any_have_audio and not any_audio_offset:
                    concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(n))
                    filter_parts.append(f"{concat_inputs}concat=n={n}:v=1:a=1{v_out_label}[outa]")
                else:
                    concat_inputs = "".join(f"[v{i}]" for i in range(n))
                    filter_parts.append(f"{concat_inputs}concat=n={n}:v=1:a=0{v_out_label}")

            if any_audio_offset:
                total_dur = max(0.25, v_ends[-1])
                for idx, r in enumerate(resolved):
                    t0 = r["trim_start"]
                    t1 = r["trim_end"]
                    raw_d = r["raw_dur"]
                    in_off = resolved[idx - 1]["audio_offset_sec"] if idx > 0 else 0.0
                    out_off = r["audio_offset_sec"] if idx < n - 1 else 0.0

                    in_j_lead = min(abs(in_off), max(0.1, resolved[idx - 1]["kept_dur"] * 0.75), 1.5) if in_off < -0.01 else 0.0
                    in_l_trail = min(in_off, max(0.1, r["kept_dur"] * 0.75), 1.5) if in_off > 0.01 else 0.0
                    out_j_lead = min(abs(out_off), max(0.1, r["kept_dur"] * 0.75), 1.5) if out_off < -0.01 else 0.0
                    out_l_trail = min(out_off, max(0.1, resolved[idx + 1]["kept_dur"] * 0.75), 1.5) if out_off > 0.01 else 0.0

                    a_t0 = max(0.0, t0 - min(t0, in_j_lead))
                    a_start = max(0.0, v_starts[idx] - in_j_lead)

                    if out_l_trail > 0.0:
                        avail_post = max(0.0, raw_d - t1)
                        post_used = min(avail_post, out_l_trail)
                        a_t1 = t1 + post_used
                        need_synth_tail = max(0.0, out_l_trail - post_used)
                    else:
                        a_t1 = t1
                        need_synth_tail = 0.0

                    base_a_dur = max(0.25, a_t1 - a_t0)
                    clip_a_dur = base_a_dur + need_synth_tail

                    if has_audio_flags[idx]:
                        chain = (
                            f"[{idx}:a:0]atrim=start={a_t0:.4f}:end={a_t1:.4f},asetpts=PTS-STARTPTS,"
                            f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                            f"apad=whole_dur={base_a_dur:.4f},atrim=0:{base_a_dur:.4f},asetpts=PTS-STARTPTS"
                        )
                        if need_synth_tail > 0.02:
                            chain += (
                                f",aecho=0.75:0.65:85:0.35,"
                                f"apad=whole_dur={clip_a_dur:.4f},atrim=0:{clip_a_dur:.4f},asetpts=PTS-STARTPTS"
                            )
                    else:
                        chain = f"anullsrc=r=48000:cl=stereo,atrim=0:{clip_a_dur:.4f},asetpts=PTS-STARTPTS"

                    if in_j_lead > 0.0 or in_l_trail > 0.0:
                        fi_dur = min(0.35, max(0.08, in_j_lead if in_j_lead > 0.0 else in_l_trail * 0.7), clip_a_dur * 0.4)
                        chain += f",afade=t=in:st=0:d={fi_dur:.4f}"

                    if out_l_trail > 0.0 or out_j_lead > 0.0:
                        fo_dur = min(clip_a_dur * 0.5, max(0.12, out_l_trail if out_l_trail > 0.0 else min(0.35, out_j_lead)))
                        fo_st = max(0.0, clip_a_dur - fo_dur - 0.005)
                        chain += f",afade=t=out:st={fo_st:.4f}:d={fo_dur:.4f}"

                    delay_ms = int(round(a_start * 1000.0))
                    if delay_ms > 0:
                        chain += f",adelay={delay_ms}|{delay_ms}"

                    chain += f"[a{idx}]"
                    filter_parts.append(chain)

                mix_inputs = "".join(f"[a{i}]" for i in range(n))
                filter_parts.append(
                    f"{mix_inputs}amix=inputs={n}:duration=longest:dropout_transition=0:normalize=0,"
                    f"apad=whole_dur={total_dur:.4f},atrim=0:{total_dur:.4f},asetpts=PTS-STARTPTS,"
                    f"alimiter=limit=0.95[outa]"
                )

        if grain > 0.0:
            filter_parts.append(f"[v_pre]noise=alls={grain:.2f}:allf=t+u[outv]")

        filter_complex = ";".join(filter_parts)
        if any_have_audio:
            cmd.extend([
                "-filter_complex", filter_complex,
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18",
                "-video_track_timescale", "90000",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                "-movflags", "+faststart",
                abs_out,
            ])
        else:
            cmd.extend([
                "-filter_complex", filter_complex,
                "-map", "[outv]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "18",
                "-video_track_timescale", "90000",
                "-movflags", "+faststart",
                abs_out,
            ])

        try:
            subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        except subprocess.CalledProcessError as err:
            raise RuntimeError(
                f"FFMPEG EDL stitching failed: {err.stderr.decode('utf-8', errors='ignore')}"
            ) from err
    return abs_out
