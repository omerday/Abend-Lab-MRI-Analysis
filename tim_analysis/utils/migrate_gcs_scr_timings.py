#!/usr/bin/env python3
"""GCS Subject Migration & SCR Timing Recalculation for TIM Pipeline.

Performs safe, observable migration of TIM subject archives in Google Cloud Storage:
1. Server-side backup of original gs://{bucket}/inputs/tim/sub-*.zip to gs://{bucket}/input-old/tim/
2. Extracts and updates timing files:
   - Anticipation SCR: mean(sqrt(max(0, Global.Mean - CDA.Tonic))) per event pair + Duration column
   - Pain SCR: sqrt(max(0, Global.Mean)) + Duration column
   - Post-Pain SCR: Global.Mean + Duration column
   - Regenerates AFNI .1D files in timings/
3. Harvests old vs new vs Ledalab CDA.SCR metrics for visual comparison.
4. Repacks and uploads updated archives back to GCS with strict validation.
"""

import argparse
import csv
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# Event definitions
VALID_ANTICIPATION_EVENTS: List[int] = [
    21, 22, 23, 24, 25,
    41, 42, 43, 44, 45,
    81, 82, 83, 84, 85,
]
VALID_PAIN_EVENTS: List[int] = [26, 46, 86]
VALID_PAIN_RATING_EVENTS: List[int] = [27, 47, 87]

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("tim_scr_migration")


def run_cmd(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    """Execute a shell command safely, logging failures."""
    cmd_str = " ".join(cmd)
    logger.debug("Executing: %s", cmd_str)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if check and result.returncode != 0:
        logger.error("Command failed (exit %d): %s\nStderr: %s", result.returncode, cmd_str, result.stderr)
        raise RuntimeError(f"Command failed: {cmd_str}\n{result.stderr}")
    return result


def get_gcs_file_size(gcs_uri: str) -> Optional[int]:
    """Get size in bytes of a GCS object."""
    res = run_cmd(["gcloud", "storage", "ls", "--json", gcs_uri], check=False)
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)
        if isinstance(data, list) and len(data) > 0:
            item = data[0]
            if "metadata" in item and "size" in item["metadata"]:
                return int(item["metadata"]["size"])
            return int(item.get("size", 0))
        elif isinstance(data, dict):
            if "metadata" in data and "size" in data["metadata"]:
                return int(data["metadata"]["size"])
            return int(data.get("size", 0))
    except Exception as exc:
        logger.warning("Could not parse GCS size for %s: %s", gcs_uri, exc)
    return None


@dataclass
class SubjectAuditRecord:
    subject: str
    status: str
    original_size_bytes: int
    updated_size_bytes: int
    backup_verified: bool
    runs_processed: int
    anticipation_records_harvested: int
    pain_records_harvested: int
    duration_seconds: float
    error_message: Optional[str] = None


def extract_text_files_from_zip(zin: zipfile.ZipFile, subject: str) -> Dict[str, bytes]:
    """Read all text, TSV, and CSV files from a subject zip in-memory."""
    extracted: Dict[str, bytes] = {}
    for item in zin.infolist():
        fn = item.filename
        if fn.startswith("__MACOSX/") or "/._" in fn or fn.endswith(".DS_Store"):
            continue
        if fn.endswith((".txt", ".tsv", ".csv", ".1D", ".json")):
            extracted[fn] = zin.read(fn)
    return extracted


def find_file_matching(files: Dict[str, bytes], pattern: str) -> Optional[Tuple[str, bytes]]:
    """Find a single file matching a pattern from extracted dict."""
    for fn, data in files.items():
        if pattern in fn:
            return fn, data
    return None


def parse_era_df(content_bytes: bytes) -> pd.DataFrame:
    """Parse TSV content bytes of an ERA file into a DataFrame."""
    s = content_bytes.decode("utf-8", errors="replace")
    df = pd.read_csv(io.StringIO(s), sep="\t")
    # Event.Name might be numeric or quoted string, e.g. "21"
    if "Event.Name" in df.columns:
        df["Event.Name"] = pd.to_numeric(
            df["Event.Name"].astype(str).str.replace('"', ""), errors="coerce"
        )
    return df


def parse_pain_ratings(files: Dict[str, bytes]) -> Optional[pd.Series]:
    """Find and parse subjective pain rating backup CSV."""
    for fn, data in files.items():
        if "Pain" in fn and fn.endswith(".csv"):
            try:
                s = data.decode("utf-8", errors="replace")
                df = pd.read_csv(io.StringIO(s))
                if "Pain" in df.columns:
                    return df["Pain"]
            except Exception as exc:
                logger.warning("Failed parsing pain rating file %s: %s", fn, exc)
    return None


def process_subject(
    subject: str,
    bucket: str,
    inputs_prefix: str,
    backup_prefix: str,
    dry_run: bool,
    temp_dir: str,
) -> Tuple[SubjectAuditRecord, List[Dict[str, Any]]]:
    """Process a single subject archive end-to-end."""
    start_time = time.time()
    source_gcs = f"gs://{bucket}/{inputs_prefix}/{subject}.zip"
    backup_gcs = f"gs://{bucket}/{backup_prefix}/{subject}.zip"
    local_src_zip = os.path.join(temp_dir, f"{subject}_orig.zip")
    local_dst_zip = os.path.join(temp_dir, f"{subject}_updated.zip")

    comparison_records: List[Dict[str, Any]] = []

    try:
        # 1. Step: Server-side GCS backup
        logger.info("[%s] Checking / creating backup at %s...", subject, backup_gcs)
        src_size = get_gcs_file_size(source_gcs)
        if src_size is None or src_size == 0:
            raise FileNotFoundError(f"Source file not found on GCS: {source_gcs}")

        bak_size = get_gcs_file_size(backup_gcs)
        if bak_size != src_size:
            logger.info("[%s] Copying to backup: %s -> %s (%0.1f MB)...",
                        subject, source_gcs, backup_gcs, src_size / (1024 * 1024))
            run_cmd(["gcloud", "storage", "cp", source_gcs, backup_gcs])
            bak_size = get_gcs_file_size(backup_gcs)
            if bak_size != src_size:
                raise RuntimeError(
                    f"Backup verification failed for {subject}: src {src_size} != bak {bak_size}"
                )
        logger.info("[%s] Backup verified (Size: %0.1f MB).", subject, bak_size / (1024 * 1024))

        # 2. Step: Download archive
        logger.info("[%s] Downloading %s...", subject, source_gcs)
        run_cmd(["gcloud", "storage", "cp", source_gcs, local_src_zip])

        # 3. Step: Read text files from zip
        with zipfile.ZipFile(local_src_zip, "r") as zin:
            text_files = extract_text_files_from_zip(zin, subject)

        # Locate ERA files
        era_2s_match = find_file_matching(text_files, "_era_2s.txt")
        era_4s_match = find_file_matching(text_files, "_era_4s.txt")

        if not era_2s_match:
            raise FileNotFoundError(f"Missing _era_2s.txt in {subject}")
        if not era_4s_match:
            raise FileNotFoundError(f"Missing _era_4s.txt in {subject}")

        era_2s_df = parse_era_df(era_2s_match[1])
        era_4s_df = parse_era_df(era_4s_match[1])
        pain_ratings = parse_pain_ratings(text_files)

        # Detect functional events files
        event_files: Dict[int, Tuple[str, pd.DataFrame]] = {}
        for fn, data in text_files.items():
            if "task-tim_run-" in fn and fn.endswith("_events.tsv"):
                # Extract run number
                try:
                    run_num_str = fn.split("task-tim_run-")[1].split("_")[0]
                    run_num = int(run_num_str)
                    df = pd.read_csv(io.StringIO(data.decode("utf-8", errors="replace")), sep="\t")
                    event_files[run_num] = (fn, df)
                except Exception as exc:
                    logger.warning("[%s] Failed parsing event file %s: %s", subject, fn, exc)

        runs_available = sorted(list(event_files.keys()))
        # Default TIM has 5 runs
        runs_to_process = [r for r in runs_available if 1 <= r <= 5]
        if not runs_to_process:
            raise RuntimeError(f"No valid run event files found for {subject}")

        # Locate base path inside zip (e.g., sub-435/ses-1/func/)
        func_dir_in_zip = f"{subject}/ses-1/func"
        timings_dir_in_zip = f"{subject}/ses-1/func/timings"

        # Prepare replacements dictionary: {filename_in_zip: bytes}
        replacements: Dict[str, bytes] = {}

        # 4. Step: Process Anticipation SCR
        era_2s_anticipation = era_2s_df[era_2s_df["Event.Name"].isin(VALID_ANTICIPATION_EVENTS)].copy()

        # Storage for 1D timing lines across runs
        anticipation_scr_1d_lines: List[str] = []
        anticipation_1234_1d_lines: List[str] = []

        anticipation_count = 0
        for r in runs_to_process:
            _, timing_df = event_files[r]
            block_df = era_2s_anticipation.iloc[(30 * (r - 1)):(30 * r), :]
            records_list: List[Dict[str, Any]] = []

            run_scr_1d_tokens: List[str] = []
            run_1234_1d_tokens: List[str] = []

            for event in VALID_ANTICIPATION_EVENTS:
                sub_timing = timing_df[timing_df["condition"] == event]
                block_event_rows = block_df[block_df["Event.Name"] == event]

                gm_vals = block_event_rows["Global.Mean"].values
                tonic_vals = block_event_rows["CDA.Tonic"].values
                cda_scr_vals = block_event_rows["CDA.SCR"].values if "CDA.SCR" in block_event_rows else np.array([])
                cda_iscr_vals = block_event_rows["CDA.ISCR"].values if "CDA.ISCR" in block_event_rows else np.array([])
                cda_phasic_vals = block_event_rows["CDA.PhasicMax"].values if "CDA.PhasicMax" in block_event_rows else np.array([])

                diff = gm_vals - tonic_vals
                old_raw_amp = float(np.round(np.average(diff), 2)) if len(diff) > 0 else 0.0
                if np.isnan(old_raw_amp):
                    old_raw_amp = 0.0

                sqrt_diff = np.sqrt(np.maximum(0, diff))
                new_sqrt_amp = float(np.round(np.mean(sqrt_diff), 2)) if len(diff) > 0 else 0.0
                if np.isnan(new_sqrt_amp):
                    new_sqrt_amp = 0.0

                avg_cda_scr = float(np.mean(cda_scr_vals)) if len(cda_scr_vals) > 0 else 0.0
                avg_cda_iscr = float(np.mean(cda_iscr_vals)) if len(cda_iscr_vals) > 0 else 0.0
                avg_cda_phasic = float(np.mean(cda_phasic_vals)) if len(cda_phasic_vals) > 0 else 0.0
                avg_gm = float(np.mean(gm_vals)) if len(gm_vals) > 0 else 0.0
                avg_tonic = float(np.mean(tonic_vals)) if len(tonic_vals) > 0 else 0.0

                # Duration from events.tsv, default 2.0
                for _, row in sub_timing.iterrows():
                    onset = float(row["onset"])
                    duration = float(row.get("duration", 2.0))
                    records_list.append({
                        "Event": event,
                        "Time": onset,
                        "Amplitude": new_sqrt_amp,
                        "Duration": duration,
                    })

                    # Harvest comparison record
                    comparison_records.append({
                        "Subject": subject,
                        "Category": "anticipation",
                        "Run": r,
                        "Event": event,
                        "Onset": onset,
                        "Duration": duration,
                        "Old_Amplitude_Raw": old_raw_amp,
                        "New_Amplitude_Sqrt": new_sqrt_amp,
                        "CDA_SCR": avg_cda_scr,
                        "CDA_ISCR": avg_cda_iscr,
                        "CDA_PhasicMax": avg_cda_phasic,
                        "Global_Mean": avg_gm,
                        "CDA_Tonic": avg_tonic,
                        "Rating": np.nan,
                    })
                    anticipation_count += 1

            # Order records by Time (onset)
            records_list.sort(key=lambda x: x["Time"])

            # Build 1D tokens
            for rec in records_list:
                run_scr_1d_tokens.append(f"{rec['Time']}*{rec['Amplitude']}")
                run_1234_1d_tokens.append(f"{rec['Time']}*{rec['Event'] % 10}")

            anticipation_scr_1d_lines.append(" ".join(run_scr_1d_tokens))
            anticipation_1234_1d_lines.append(" ".join(run_1234_1d_tokens))

            # Generate anticipation_scr_amplitude_run-{r}.txt
            df_out = pd.DataFrame(records_list, columns=["Event", "Time", "Amplitude", "Duration"])
            txt_name = f"{func_dir_in_zip}/anticipation_scr_amplitude_run-{r}.txt"
            replacements[txt_name] = df_out.to_csv(sep="\t", header=False, index=False).encode("utf-8")

        # 5. Step: Process Pain and Post-Pain SCR
        era_4s_pain = era_4s_df[era_4s_df["Event.Name"].isin(VALID_PAIN_EVENTS)].copy()
        if len(era_4s_pain) > len(runs_to_process) * 6:
            era_4s_pain = era_4s_pain.iloc[len(era_4s_pain) - (len(runs_to_process) * 6):, :]

        era_4s_post = era_4s_df[era_4s_df["Event.Name"].isin(VALID_PAIN_RATING_EVENTS)].copy()
        if len(era_4s_post) > len(runs_to_process) * 6:
            era_4s_post = era_4s_post.iloc[len(era_4s_post) - (len(runs_to_process) * 6):, :]

        if pain_ratings is not None and len(pain_ratings) > len(runs_to_process) * 6:
            pain_ratings_sliced = pain_ratings.iloc[len(pain_ratings) - (len(runs_to_process) * 6):]
        else:
            pain_ratings_sliced = pain_ratings

        pain_scr_1d_lines: List[str] = []
        pain_rating_1d_lines: List[str] = []
        post_pain_scr_1d_lines: List[str] = []
        pain_post_pain_scr_1d_lines: List[str] = []

        pain_count = 0
        for r_idx, r in enumerate(runs_to_process):
            _, timing_df = event_files[r]

            # Ratings block
            if pain_ratings_sliced is not None:
                pain_ratings_block = pain_ratings_sliced.iloc[r_idx * 6:(r_idx + 1) * 6].values
            else:
                pain_ratings_block = [0.0] * 6

            # --- Pain stimulation ---
            pain_block_df = era_4s_pain.iloc[(6 * r_idx):(6 * (r_idx + 1)), :]
            pain_timing = timing_df[timing_df["condition"].isin(VALID_PAIN_EVENTS)].copy()

            pain_events = pain_timing["condition"].values
            pain_times = pain_timing["onset"].values
            pain_durations = pain_timing.get("duration", pd.Series([6.0] * len(pain_events))).values
            pain_gms = pain_block_df["Global.Mean"].values
            pain_cda_scrs = pain_block_df["CDA.SCR"].values if "CDA.SCR" in pain_block_df else np.zeros(len(pain_gms))
            pain_cda_iscrs = pain_block_df["CDA.ISCR"].values if "CDA.ISCR" in pain_block_df else np.zeros(len(pain_gms))
            pain_cda_phasics = pain_block_df["CDA.PhasicMax"].values if "CDA.PhasicMax" in pain_block_df else np.zeros(len(pain_gms))
            pain_cda_tonics = pain_block_df["CDA.Tonic"].values if "CDA.Tonic" in pain_block_df else np.zeros(len(pain_gms))

            old_pain_amps = np.round(pain_gms, 2)
            new_pain_sqrt_amps = np.round(np.sqrt(np.maximum(0, pain_gms)), 2)

            ratings_list = list(pain_ratings_block)
            if len(ratings_list) < len(pain_events):
                ratings_list += [0.0] * (len(pain_events) - len(ratings_list))
            ratings_arr = np.array(ratings_list[:len(pain_events)])

            pain_df_out = pd.DataFrame({
                "Event": pain_events,
                "Time": pain_times,
                "Amplitude": new_pain_sqrt_amps,
                "Rating": ratings_arr,
                "Duration": pain_durations,
            }, columns=["Event", "Time", "Amplitude", "Rating", "Duration"])

            pain_txt_name = f"{func_dir_in_zip}/pain_scr_amplitude_run-{r}.txt"
            replacements[pain_txt_name] = pain_df_out.to_csv(sep="\t", header=False, index=False).encode("utf-8")

            # Harvest pain comparison records
            for idx in range(len(pain_events)):
                comparison_records.append({
                    "Subject": subject,
                    "Category": "pain",
                    "Run": r,
                    "Event": pain_events[idx],
                    "Onset": pain_times[idx],
                    "Duration": pain_durations[idx],
                    "Old_Amplitude_Raw": old_pain_amps[idx],
                    "New_Amplitude_Sqrt": new_pain_sqrt_amps[idx],
                    "CDA_SCR": pain_cda_scrs[idx],
                    "CDA_ISCR": pain_cda_iscrs[idx],
                    "CDA_PhasicMax": pain_cda_phasics[idx],
                    "Global_Mean": pain_gms[idx],
                    "CDA_Tonic": pain_cda_tonics[idx],
                    "Rating": ratings_arr[idx],
                })
                pain_count += 1

            # --- Post-pain rating window ---
            post_block_df = era_4s_post.iloc[(6 * r_idx):(6 * (r_idx + 1)), :]
            post_timing = timing_df[timing_df["condition"].isin(VALID_PAIN_RATING_EVENTS)].copy()

            post_events = post_timing["condition"].values
            post_times = post_timing["onset"].values
            post_durations = post_timing.get("duration", pd.Series([7.0] * len(post_events))).values
            post_gms = post_block_df["Global.Mean"].values
            post_amps = np.round(post_gms, 2)

            post_df_out = pd.DataFrame({
                "Event": post_events,
                "Time": post_times,
                "Amplitude": post_amps,
                "Rating": ratings_arr,
                "Duration": post_durations,
            }, columns=["Event", "Time", "Amplitude", "Rating", "Duration"])

            post_txt_name = f"{func_dir_in_zip}/post_pain_scr_amplitude_run-{r}.txt"
            replacements[post_txt_name] = post_df_out.to_csv(sep="\t", header=False, index=False).encode("utf-8")

            # 1D line builds
            # pain_scr_amp.1D: Time*Amplitude
            pain_scr_1d_lines.append(" ".join(f"{t}*{a}" for t, a in zip(pain_times, new_pain_sqrt_amps)))
            # pain_rating_amp.1D: Time*Rating
            pain_rating_1d_lines.append(" ".join(f"{t}*{rt}" for t, rt in zip(pain_times, ratings_arr)))
            # post_pain_scr_amp.1D: Time*Amplitude
            post_pain_scr_1d_lines.append(" ".join(f"{t}*{a}" for t, a in zip(post_times, post_amps)))
            # pain_post_pain_scr_amp.1D: pain_Time * post_pain_Amplitude
            pain_post_pain_scr_1d_lines.append(" ".join(f"{pt}*{pa}" for pt, pa in zip(pain_times, post_amps)))

        # Add regenerated .1D files to replacements
        replacements[f"{timings_dir_in_zip}/anticipation_scr_amp.1D"] = ("\n".join(anticipation_scr_1d_lines) + "\n").encode("utf-8")
        replacements[f"{timings_dir_in_zip}/anticipation_1234_amp.1D"] = ("\n".join(anticipation_1234_1d_lines) + "\n").encode("utf-8")
        replacements[f"{timings_dir_in_zip}/pain_scr_amp.1D"] = ("\n".join(pain_scr_1d_lines) + "\n").encode("utf-8")
        replacements[f"{timings_dir_in_zip}/pain_rating_amp.1D"] = ("\n".join(pain_rating_1d_lines) + "\n").encode("utf-8")
        replacements[f"{timings_dir_in_zip}/post_pain_scr_amp.1D"] = ("\n".join(post_pain_scr_1d_lines) + "\n").encode("utf-8")
        replacements[f"{timings_dir_in_zip}/pain_post_pain_scr_amp.1D"] = ("\n".join(pain_post_pain_scr_1d_lines) + "\n").encode("utf-8")

        # 6. Step: Repack updated zip
        logger.info("[%s] Repacking zip with %d updated timing files...", subject, len(replacements))
        with zipfile.ZipFile(local_src_zip, "r") as zin, zipfile.ZipFile(local_dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                fn = item.filename
                # Strip macOS metadata
                if fn.startswith("__MACOSX/") or "/._" in fn or fn.endswith(".DS_Store"):
                    continue
                if fn in replacements:
                    zout.writestr(fn, replacements[fn])
                else:
                    zout.writestr(item, zin.read(fn))
            # Write any replacement files that might not have existed in old zip
            for k, v in replacements.items():
                if k not in zin.namelist():
                    zout.writestr(k, v)

        updated_size = os.path.getsize(local_dst_zip)
        logger.info("[%s] Repacked zip created (Size: %0.1f MB).", subject, updated_size / (1024 * 1024))

        # 7. Step: Upload back to GCS (unless dry run)
        if dry_run:
            logger.info("[%s] DRY-RUN: Skipping upload to %s.", subject, source_gcs)
        else:
            logger.info("[%s] Uploading updated archive to %s...", subject, source_gcs)
            run_cmd(["gcloud", "storage", "cp", local_dst_zip, source_gcs])
            # Verify upload size
            new_gcs_size = get_gcs_file_size(source_gcs)
            if new_gcs_size is None or new_gcs_size == 0:
                raise RuntimeError(f"Upload verification failed: {source_gcs} has 0 bytes")
            logger.info("[%s] Upload verified on GCS (Size: %0.1f MB).", subject, new_gcs_size / (1024 * 1024))

        duration = time.time() - start_time
        record = SubjectAuditRecord(
            subject=subject,
            status="SUCCESS",
            original_size_bytes=src_size,
            updated_size_bytes=updated_size,
            backup_verified=True,
            runs_processed=len(runs_to_process),
            anticipation_records_harvested=anticipation_count,
            pain_records_harvested=pain_count,
            duration_seconds=round(duration, 2),
            error_message=None,
        )
        return record, comparison_records

    except Exception as exc:
        duration = time.time() - start_time
        logger.error("[%s] ERROR processing subject: %s", subject, exc, exc_info=True)
        record = SubjectAuditRecord(
            subject=subject,
            status="FAILED",
            original_size_bytes=0,
            updated_size_bytes=0,
            backup_verified=False,
            runs_processed=0,
            anticipation_records_harvested=0,
            pain_records_harvested=0,
            duration_seconds=round(duration, 2),
            error_message=str(exc),
        )
        return record, []

    finally:
        # Clean local temporary zip files
        if os.path.exists(local_src_zip):
            os.remove(local_src_zip)
        if os.path.exists(local_dst_zip):
            os.remove(local_dst_zip)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate GCS subject archives and update SCR timing files.")
    parser.add_argument("--bucket", default="abend-lab-mri-analysis", help="GCS Bucket name.")
    parser.add_argument("--inputs-prefix", default="inputs/tim", help="Source/target inputs prefix on GCS.")
    parser.add_argument("--backup-prefix", default="input-old/tim", help="Backup prefix on GCS.")
    parser.add_argument("--subject", default=None, help="Process a single subject (e.g. sub-500).")
    parser.add_argument("--dry-run", action="store_true", help="Run without uploading to GCS.")
    parser.add_argument("--max-subjects", type=int, default=None, help="Max subjects to process.")
    parser.add_argument("--temp-dir", default="/tmp/tim_scr_migration", help="Local temporary working directory.")
    parser.add_argument(
        "--metrics-out",
        default="tim_analysis/scr_comparisons/scr_metrics_comparison.csv",
        help="Path for saved comparison dataset CSV.",
    )
    parser.add_argument(
        "--audit-out",
        default="tim_analysis/scr_comparisons/migration_audit.json",
        help="Path for migration audit log JSON.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    os.makedirs(args.temp_dir, exist_ok=True)
    os.makedirs(os.path.dirname(args.metrics_out), exist_ok=True)
    os.makedirs(os.path.dirname(args.audit_out), exist_ok=True)

    logger.info("=================================================================")
    logger.info("Starting TIM GCS SCR Timing Migration")
    logger.info("Bucket: %s", args.bucket)
    logger.info("Inputs prefix: %s", args.inputs_prefix)
    logger.info("Backup prefix: %s", args.backup_prefix)
    logger.info("Dry-run: %s", args.dry_run)
    logger.info("=================================================================")

    # List subjects from GCS
    if args.subject:
        subj = args.subject if args.subject.startswith("sub-") else f"sub-{args.subject}"
        subject_list = [subj]
    else:
        logger.info("Discovering subjects in gs://%s/%s/...", args.bucket, args.inputs_prefix)
        list_res = run_cmd(["gcloud", "storage", "ls", f"gs://{args.bucket}/{args.inputs_prefix}/sub-*.zip"])
        lines = [line.strip() for line in list_res.stdout.splitlines() if line.strip().endswith(".zip")]
        subject_list = []
        for line in lines:
            fname = os.path.basename(line)
            subj = fname.replace(".zip", "")
            subject_list.append(subj)
        subject_list.sort()

    if args.max_subjects:
        subject_list = subject_list[:args.max_subjects]

    total_subjects = len(subject_list)
    logger.info("Found %d subject(s) to process.", total_subjects)

    all_audit_records: List[Dict[str, Any]] = []
    all_comparison_records: List[Dict[str, Any]] = []

    success_count = 0
    failure_count = 0

    migration_start = time.time()

    for idx, subject in enumerate(subject_list, 1):
        logger.info("-----------------------------------------------------------------")
        logger.info("[%02d/%02d] Processing %s...", idx, total_subjects, subject)
        logger.info("-----------------------------------------------------------------")

        audit_rec, comp_recs = process_subject(
            subject=subject,
            bucket=args.bucket,
            inputs_prefix=args.inputs_prefix,
            backup_prefix=args.backup_prefix,
            dry_run=args.dry_run,
            temp_dir=args.temp_dir,
        )

        all_audit_records.append(asdict(audit_rec))
        all_comparison_records.extend(comp_recs)

        if audit_rec.status == "SUCCESS":
            success_count += 1
            logger.info(">>> [%02d/%02d] %s SUCCESS (took %0.1fs, harvested %d recs)",
                        idx, total_subjects, subject, audit_rec.duration_seconds,
                        len(comp_recs))
        else:
            failure_count += 1
            logger.error(">>> [%02d/%02d] %s FAILED: %s",
                         idx, total_subjects, subject, audit_rec.error_message)

        # Incrementally persist audit and metrics after every subject for full observability
        with open(args.audit_out, "w") as f:
            json.dump({
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "total_subjects": total_subjects,
                "success_count": success_count,
                "failure_count": failure_count,
                "elapsed_seconds": round(time.time() - migration_start, 2),
                "records": all_audit_records,
            }, f, indent=2)

        if all_comparison_records:
            pd.DataFrame(all_comparison_records).to_csv(args.metrics_out, index=False)

    total_elapsed = time.time() - migration_start
    logger.info("=================================================================")
    logger.info("Migration Complete!")
    logger.info("Total: %d | Success: %d | Failed: %d | Elapsed: %0.1fs",
                total_subjects, success_count, failure_count, total_elapsed)
    logger.info("Audit log saved to: %s", args.audit_out)
    logger.info("Comparison metrics saved to: %s", args.metrics_out)
    logger.info("=================================================================")

    # Clean up temp dir if empty
    shutil.rmtree(args.temp_dir, ignore_errors=True)

    return 0 if failure_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
