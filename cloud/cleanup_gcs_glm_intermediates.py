#!/usr/bin/env python3
"""
One-time GCS cleanup utility for redundant first-level GLM intermediate files.

Scans `gs://<bucket>/outputs/.../glm/<analysis>/*.results/` and identifies heavy
redundant AFNI intermediates:
  - pb00.*
  - all_runs.*
  - fitts.*
  - *_blur_for_qc.nii.gz
  - rm.*

Preserves:
  - errts.* and errts.*_REML*
  - stats.*, stats.*_REML*, and masked_stats.*
  - Design matrices (X.*) and QC reports

Defaults to DRY RUN (no deletions) and STANDARD storage class only (to avoid
Coldline/Nearline/Archive early-deletion fees unless --include-coldline is passed).

Examples:
  # Dry run across all TIM & WAR outputs (STANDARD objects only):
  python3 cloud/cleanup_gcs_glm_intermediates.py

  # Execute deletion on TIM outputs only (STANDARD objects):
  python3 cloud/cleanup_gcs_glm_intermediates.py \\
      --prefix gs://abend-lab-mri-analysis/outputs/tim \\
      --execute
"""

import argparse
from collections import defaultdict
import fnmatch
import json
import re
import subprocess
import sys
from typing import Dict, List, Tuple

GLM_RESULTS_RE = re.compile(r"/glm/[^/]+/[^/]+\.results/([^/]+)$")

BASE_PATTERNS = (
    "pb00.*",
    "all_runs.*",
    "fitts.*",
    "*_blur_for_qc.nii.gz",
    "rm.*",
)


def is_redundant_glm_file(object_name: str) -> bool:
    """Return True if object_name is a redundant intermediate inside a GLM .results dir."""
    match = GLM_RESULTS_RE.search("/" + object_name.lstrip("/"))
    if not match:
        return False
    basename = match.group(1)
    return any(fnmatch.fnmatch(basename, pat) for pat in BASE_PATTERNS)


def list_gcs_objects(prefix: str) -> List[Tuple[str, int, str]]:
    """List (gs_url, size_bytes, storage_class) under prefix using `gcloud storage ls --json`."""
    prefix_clean = prefix.rstrip("/") + "/**"
    cmd = ["gcloud", "storage", "ls", "--json", prefix_clean]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        sys.stderr.write(f"ERROR listing {prefix_clean}:\n{res.stderr}\n")
        sys.exit(res.returncode)

    entries = json.loads(res.stdout or "[]")
    objects: List[Tuple[str, int, str]] = []
    for entry in entries:
        if entry.get("type") != "cloud_object":
            continue
        meta = entry.get("metadata") or {}
        name = meta.get("name", "")
        bucket = meta.get("bucket", "")
        if not name or not bucket or name.endswith("/"):
            continue
        size = int(meta.get("size", 0))
        storage_class = meta.get("storageClass", "UNKNOWN")
        objects.append((f"gs://{bucket}/{name}", size, storage_class))
    return objects


def format_gib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 ** 3):.2f} GiB"


def delete_gcs_objects(urls: List[str], chunk_size: int = 500) -> None:
    """Delete GCS URLs in parallel batches using `gcloud storage rm -I`."""
    for i in range(0, len(urls), chunk_size):
        batch = urls[i : i + chunk_size]
        print(f"Deleting batch {i // chunk_size + 1} ({len(batch)} objects)...", flush=True)
        res = subprocess.run(
            ["gcloud", "storage", "rm", "-I"],
            input="\n".join(batch) + "\n",
            text=True,
        )
        if res.returncode != 0:
            sys.stderr.write(f"ERROR deleting batch starting at index {i}\n")
            sys.exit(res.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="One-time GCS cleanup of redundant AFNI GLM intermediate files."
    )
    parser.add_argument(
        "--prefix",
        default="gs://abend-lab-mri-analysis/outputs",
        help="GCS prefix to scan (default: gs://abend-lab-mri-analysis/outputs).",
    )
    parser.add_argument(
        "--include-coldline",
        action="store_true",
        help="Also delete non-STANDARD objects (NEARLINE/COLDLINE/ARCHIVE). May incur early-deletion fees.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually delete matched objects. Without this flag, runs in dry-run mode.",
    )
    args = parser.parse_args()

    print(f"Scanning {args.prefix} ...")
    all_objects = list_gcs_objects(args.prefix)
    print(f"Scanned {len(all_objects):,} total objects.\n")

    matched_by_class: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
    for url, size, storage_class in all_objects:
        # Extract object name after gs://<bucket>/
        object_name = url.split("/", 3)[3]
        if is_redundant_glm_file(object_name):
            matched_by_class[storage_class].append((url, size))

    if not matched_by_class:
        print("No redundant GLM intermediate objects found.")
        return 0

    print("Matched redundant GLM objects by storage class:")
    to_delete: List[str] = []
    delete_bytes = 0
    for sclass, items in sorted(matched_by_class.items()):
        total_b = sum(sz for _, sz in items)
        will_delete = args.include_coldline or sclass == "STANDARD"
        status = "WILL DELETE" if will_delete else "SKIPPED (use --include-coldline to include)"
        print(f"  - {sclass:<10}: {len(items):>6,} objects | {format_gib(total_b):>11} | {status}")
        if will_delete:
            to_delete.extend(u for u, _ in items)
            delete_bytes += total_b

    print(f"\nSelected for deletion: {len(to_delete):,} objects ({format_gib(delete_bytes)})")
    if to_delete:
        print("Sample matched objects:")
        for sample in to_delete[:10]:
            print(f"  {sample}")
        if len(to_delete) > 10:
            print(f"  ... and {len(to_delete) - 10:,} more")

    if not args.execute:
        print("\n[DRY RUN] No objects were deleted. Re-run with --execute to delete.")
        return 0

    if not to_delete:
        print("\nNothing to delete.")
        return 0

    delete_gcs_objects(to_delete)
    print(f"\nDone. Deleted {len(to_delete):,} objects ({format_gib(delete_bytes)}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
