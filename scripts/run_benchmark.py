# Copyright 2026 Google LLC. Author:Hill YU(xcyu@)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Resumable benchmark runner for Excel-manifest multi-shot video evaluation suites."""

import argparse
import asyncio
import base64
import json
import os
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Optional

from app.agents.pipeline import run_pipeline_async
from app.state import PipelineState


def load_xlsx_sheet_rows(xlsx_path: str, sheet_name: Optional[str] = None) -> List[Dict[str, str]]:
    """Parses an `.xlsx` sheet into a list of header-keyed dicts using Python stdlib only."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(xlsx_path) as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            shared_strings = [
                "".join(t.text or "" for t in si.findall(".//m:t", ns))
                for si in ss_root.findall("m:si", ns)
            ]

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheets = [
            (s.attrib.get("name", f"Sheet{i + 1}"), i + 1)
            for i, s in enumerate(wb_root.findall(".//m:sheet", ns))
        ]
        target_idx = sheets[0][1]
        if sheet_name:
            matched = next((idx for name, idx in sheets if name == sheet_name), None)
            if matched is None:
                raise ValueError(f"Sheet '{sheet_name}' not found. Available: {[n for n, _ in sheets]}")
            target_idx = matched

        sheet_xml = f"xl/worksheets/sheet{target_idx}.xml"
        s_root = ET.fromstring(zf.read(sheet_xml))
        raw_rows: List[List[str]] = []
        for row_el in s_root.findall(".//m:row", ns):
            vals: List[str] = []
            for cell in row_el.findall("m:c", ns):
                v_el = cell.find("m:v", ns)
                t_attr = cell.attrib.get("t")
                if v_el is None:
                    is_el = cell.find("m:is", ns)
                    vals.append("".join(x.text or "" for x in is_el.findall(".//m:t", ns)) if is_el is not None else "")
                elif t_attr == "s":
                    idx_s = int(v_el.text or 0)
                    vals.append(shared_strings[idx_s] if idx_s < len(shared_strings) else "")
                else:
                    vals.append(str(v_el.text or ""))
            raw_rows.append(vals)

    if not raw_rows:
        return []
    headers = [h.strip() for h in raw_rows[0]]
    records: List[Dict[str, str]] = []
    for row in raw_rows[1:]:
        if not any(cell.strip() for cell in row):
            continue
        rec = {headers[i]: (row[i].strip() if i < len(row) else "") for i in range(len(headers)) if headers[i]}
        records.append(rec)
    return records


def normalize_benchmark_case(row: Dict[str, str]) -> Dict[str, Any]:
    """Normalizes heterogeneous Chinese/English manifest columns into a unified benchmark case dict."""
    case_id = row.get("编号") or row.get("case_id") or row.get("id") or "case"
    category = row.get("场景类别") or row.get("类别标签") or row.get("category") or "general"
    prompt = row.get("prompt") or row.get("送到视频服务的 prompt") or row.get("用户原话") or ""
    raw_assets = row.get("素材文件") or row.get("assets") or ""
    asset_files = [p.strip() for p in raw_assets.replace("；", ";").split(";") if p.strip()]
    dur_raw = row.get("要求时长（秒）") or row.get("时长（秒）") or row.get("duration") or "10"
    try:
        target_duration = max(5, int(float(dur_raw)))
    except ValueError:
        target_duration = 10
    aspect = row.get("要求画幅") or row.get("画幅") or row.get("aspect_ratio") or "16:9"
    if aspect not in ("16:9", "9:16", "1:1"):
        aspect = "16:9"
    res = (row.get("分辨率") or row.get("resolution") or "720p").lower()
    if "1080" in res:
        res = "1080p"
    elif "360" in res:
        res = "360p"
    else:
        res = "720p"
    num_shots = max(1, min(6, (target_duration + 9) // 10))
    return {
        "case_id": case_id,
        "category": category,
        "prompt": prompt,
        "asset_files": asset_files,
        "target_duration": target_duration,
        "num_shots": num_shots,
        "aspect_ratio": aspect,
        "resolution": res,
    }


def _load_case_reference_images(case_id: str, asset_files: List[str], media_dir: Optional[str]) -> List[str]:
    """Loads matching image files from `media_dir` (checking `<media_dir>/<case_id>/` and `<media_dir>/`)."""
    if not media_dir or not os.path.isdir(media_dir):
        return []
    refs_b64: List[str] = []
    search_dirs = [os.path.join(media_dir, case_id), media_dir]
    # Also scan one level down in case zip extracted into a named root folder
    for sub in os.listdir(media_dir):
        sub_p = os.path.join(media_dir, sub)
        if os.path.isdir(sub_p):
            search_dirs.append(os.path.join(sub_p, case_id))

    image_exts = (".png", ".jpg", ".jpeg", ".webp")
    for fname in asset_files:
        clean_name = fname.split("（", 1)[0].strip()
        if not clean_name.lower().endswith(image_exts):
            continue
        for sdir in search_dirs:
            cand = os.path.join(sdir, clean_name)
            if os.path.isfile(cand):
                with open(cand, "rb") as fp:
                    refs_b64.append(base64.b64encode(fp.read()).decode("utf-8"))
                break
    return refs_b64[:6]


async def run_benchmark_suite(
    manifest_path: str,
    sheet_name: Optional[str],
    media_dir: Optional[str],
    output_root: str,
    case_ids: Optional[List[str]] = None,
    category_filter: Optional[str] = None,
    limit: Optional[int] = None,
    draft_mode: bool = True,
    max_attempts: int = 2,
    resume: bool = True,
) -> Dict[str, Any]:
    """Executes benchmark cases with per-case autosave checkpoints and writes summary reports."""
    rows = load_xlsx_sheet_rows(manifest_path, sheet_name=sheet_name)
    cases = [normalize_benchmark_case(r) for r in rows]
    if case_ids:
        wanted = {c.strip() for c in case_ids}
        cases = [c for c in cases if c["case_id"] in wanted]
    if category_filter:
        cases = [c for c in cases if category_filter.lower() in c["category"].lower()]
    if limit:
        cases = cases[:limit]

    os.makedirs(output_root, exist_ok=True)
    results: List[Dict[str, Any]] = []

    for idx, case in enumerate(cases, start=1):
        cid = case["case_id"]
        case_dir = os.path.join(output_root, cid)
        os.makedirs(case_dir, exist_ok=True)
        res_file = os.path.join(case_dir, "result.json")

        if resume and os.path.isfile(res_file):
            with open(res_file, "r", encoding="utf-8") as fp:
                cached = json.load(fp)
            if cached.get("status") == "completed":
                print(f"[{idx}/{len(cases)}] {cid}: SKIP (resumed cached result)")
                results.append(cached)
                continue

        print(f"[{idx}/{len(cases)}] Running {cid} ({case['category']}, {case['num_shots']} shots, {case['aspect_ratio']})...")
        t0 = time.time()
        refs_b64 = _load_case_reference_images(cid, case["asset_files"], media_dir)

        state = PipelineState(
            original_intent=case["prompt"],
            num_shots=case["num_shots"],
            mode="auto",
            aspect_ratio=case["aspect_ratio"],
            resolution=case["resolution"],
            draft_mode=draft_mode,
            max_attempts=max_attempts,
            reference_assets_b64=refs_b64,
            auto_preprocess_refs=True,
            auto_editor_cut=True,
            auto_director_review=True,
        )
        try:
            final_state = await run_pipeline_async(state=state, output_dir=case_dir)
            elapsed = round(time.time() - t0, 1)
            avg_shot_score = (
                round(
                    sum(s.quality_score for s in final_state.shots if s.quality_score is not None)
                    / max(1, sum(1 for s in final_state.shots if s.quality_score is not None)),
                    3,
                )
                if final_state.shots
                else None
            )
            entry = {
                "case_id": cid,
                "category": case["category"],
                "status": "completed" if final_state.stitched_video_path else "partial",
                "elapsed_sec": elapsed,
                "num_shots": len(final_state.shots),
                "anchors_count": len(final_state.asset_library),
                "avg_shot_score": avg_shot_score,
                "master_seam_score": (final_state.master_quality_report or {}).get("score"),
                "director_verdict": (final_state.director_review_report or {}).get("verdict"),
                "director_score": (final_state.director_review_report or {}).get("overall_score"),
                "stitched_video_path": final_state.stitched_video_path,
                "edl": [it.model_dump() for it in final_state.edl],
                "director_review_report": final_state.director_review_report,
            }
        except Exception as err:
            entry = {
                "case_id": cid,
                "category": case["category"],
                "status": "failed",
                "elapsed_sec": round(time.time() - t0, 1),
                "error": str(err),
            }

        with open(res_file, "w", encoding="utf-8") as fp:
            json.dump(entry, fp, indent=2, ensure_ascii=False)
        results.append(entry)

    summary = {
        "total_cases": len(results),
        "completed": sum(1 for r in results if r.get("status") == "completed"),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "results": results,
    }
    with open(os.path.join(output_root, "benchmark_summary.json"), "w", encoding="utf-8") as fp:
        json.dump(summary, fp, indent=2, ensure_ascii=False)

    md_lines = [
        "# vidgen-omni Benchmark Summary",
        "",
        f"- Total Cases: **{summary['total_cases']}** | Completed: **{summary['completed']}** | Failed: **{summary['failed']}**",
        "",
        "| Case | Category | Status | Shots | Anchors | Avg Shot | Director Verdict | Elapsed |",
        "|---|---|---|---:|---:|---:|---|---:|",
    ]
    for r in results:
        md_lines.append(
            f"| {r['case_id']} | {r['category']} | {r['status']} | {r.get('num_shots', '-')} | "
            f"{r.get('anchors_count', '-')} | {r.get('avg_shot_score', '-')} | "
            f"{r.get('director_verdict', '-')} ({r.get('director_score', '-')}) | {r.get('elapsed_sec', '-')}s |"
        )
    with open(os.path.join(output_root, "benchmark_summary.md"), "w", encoding="utf-8") as fp:
        fp.write("\n".join(md_lines) + "\n")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run vidgen-omni benchmark suite from an Excel manifest.")
    parser.add_argument("--manifest", required=True, help="Path to .xlsx benchmark manifest.")
    parser.add_argument("--sheet", default=None, help="Worksheet name (defaults to first sheet).")
    parser.add_argument("--media-dir", default=None, help="Directory with extracted reference images/videos.")
    parser.add_argument("--output-dir", default="benchmarks/private/output", help="Output directory for results.")
    parser.add_argument("--ids", default=None, help="Comma-separated case IDs to run (e.g. S002,S003).")
    parser.add_argument("--category", default=None, help="Filter by category substring (e.g. 电商, 短剧).")
    parser.add_argument("--limit", type=int, default=None, help="Max cases to run.")
    parser.add_argument("--no-draft", action="store_true", help="Disable 360p draft mode.")
    parser.add_argument("--max-attempts", type=int, default=2, help="Retry budget per shot.")
    parser.add_argument("--no-resume", action="store_true", help="Re-run even if result.json already exists.")
    args = parser.parse_args()

    ids = [x.strip() for x in args.ids.split(",") if x.strip()] if args.ids else None
    asyncio.run(
        run_benchmark_suite(
            manifest_path=args.manifest,
            sheet_name=args.sheet,
            media_dir=args.media_dir,
            output_root=args.output_dir,
            case_ids=ids,
            category_filter=args.category,
            limit=args.limit,
            draft_mode=not args.no_draft,
            max_attempts=args.max_attempts,
            resume=not args.no_resume,
        )
    )


if __name__ == "__main__":
    main()
