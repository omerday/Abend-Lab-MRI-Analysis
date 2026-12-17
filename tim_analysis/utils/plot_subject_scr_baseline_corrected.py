#!/usr/bin/env python3
"""Subject-level baseline-corrected SCR visualization for the TIM experiment.

Reads Ledalab ERA exports (`*_era.txt`) from `output_ledalab_2s`, computes
`SCR = Global.Mean - CDA.Tonic` for each trial event (codes 20-28, 40-48,
60-68, 80-88), subtracts each trial's event 0 (`ITIpre`) value from every
event in that trial, averages across trials per subject / heat level / event,
and plots a multi-subject facet grid matching the lab's ggplot2 style.
"""

import argparse
import glob
import math
import os
import sys
from typing import Dict, List, Tuple

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# Heat level mapping from first digit of Event.NID (2=Low, 4 or 6=Medium, 8=High)
HEAT_LEVEL_MAP: Dict[int, str] = {
    2: "Low",
    4: "Medium",
    6: "Medium",
    8: "High",
}

HEAT_ORDER: List[str] = ["Low", "Medium", "High"]

HEAT_COLORS: Dict[str, str] = {
    "Low": "#2ca02c",     # Green
    "Medium": "#f5a623",  # Orange/Amber
    "High": "#c0292b",    # Red
}

EVENT_LABELS: Dict[int, str] = {
    0: "ITIpre",
    1: "T_0",
    2: "T_2",
    3: "T_4",
    4: "T_6",
    5: "T_8",
    6: "Heat",
    7: "Rating",
    8: "ITIpost",
}

VALID_EVENT_NIDS = set(
    list(range(20, 29))
    + list(range(40, 49))
    + list(range(60, 69))
    + list(range(80, 89))
)


def load_subject_baseline_corrected_scr(
    era_path: str,
    subject_id: str,
) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """Load one subject's Ledalab ERA file and compute trial-baseline-corrected SCR.

    For each trial starting at event 0 (ITIpre), computes:
        scr_bc(event) = (Global.Mean - CDA.Tonic)_event - (Global.Mean - CDA.Tonic)_event0

    Returns:
        Tuple of (trial-level DataFrame, stats dict with trial/anomaly counts).
    """
    df = pd.read_csv(era_path, sep="\t")
    df["nid"] = pd.to_numeric(df["Event.NID"], errors="coerce")
    tdf = df[df["nid"].isin(VALID_EVENT_NIDS)].copy()
    tdf["nid"] = tdf["nid"].astype(int)
    tdf["heat_code"] = tdf["nid"] // 10
    tdf["event"] = tdf["nid"] % 10
    tdf["scr_raw"] = tdf["Global.Mean"] - tdf["CDA.Tonic"]

    records: List[dict] = []
    cur_trial = -1
    cur_heat_code = None
    cur_baseline = np.nan
    orphan_events = 0
    heat_mismatches = 0

    for _, row in tdf.iterrows():
        ev = int(row["event"])
        hc = int(row["heat_code"])
        val = float(row["scr_raw"])

        if ev == 0:
            cur_trial += 1
            cur_heat_code = hc
            cur_baseline = val
            records.append(
                {
                    "subject": subject_id,
                    "trial": cur_trial,
                    "heat_level": HEAT_LEVEL_MAP[hc],
                    "event": ev,
                    "scr_raw": val,
                    "scr_event0": cur_baseline,
                    "scr_bc": 0.0 if np.isfinite(val) else np.nan,
                }
            )
        else:
            if cur_trial < 0:
                orphan_events += 1
                continue
            if hc != cur_heat_code:
                heat_mismatches += 1
                continue
            records.append(
                {
                    "subject": subject_id,
                    "trial": cur_trial,
                    "heat_level": HEAT_LEVEL_MAP[hc],
                    "event": ev,
                    "scr_raw": val,
                    "scr_event0": cur_baseline,
                    "scr_bc": val - cur_baseline,
                }
            )

    stats = {
        "n_trials": cur_trial + 1,
        "n_events": len(records),
        "orphan_events": orphan_events,
        "heat_mismatches": heat_mismatches,
    }
    return pd.DataFrame(records), stats


def collect_all_subjects(
    ledalab_dir: str,
) -> Tuple[pd.DataFrame, List[str]]:
    """Collect baseline-corrected SCR across all subject directories."""
    sub_dirs = sorted(
        [
            d
            for d in os.listdir(ledalab_dir)
            if os.path.isdir(os.path.join(ledalab_dir, d))
        ],
        key=lambda x: (int(x) if x.isdigit() else float("inf"), x),
    )

    all_dfs: List[pd.DataFrame] = []
    skipped_subjects: List[str] = []

    for sub in sub_dirs:
        era_files = sorted(
            glob.glob(os.path.join(ledalab_dir, sub, "**", "*_era.txt"), recursive=True)
        )
        if not era_files:
            skipped_subjects.append(sub)
            continue

        sub_df, _ = load_subject_baseline_corrected_scr(era_files[0], sub)
        if not sub_df.empty:
            all_dfs.append(sub_df)
        else:
            skipped_subjects.append(sub)

    if not all_dfs:
        raise RuntimeError(f"No valid *_era.txt files found under {ledalab_dir}")

    return pd.concat(all_dfs, ignore_index=True), skipped_subjects


def plot_facet_grid(
    agg_df: pd.DataFrame,
    out_path: str,
    ncols: int = 8,
) -> None:
    """Plot ggplot2-style subject facet grid of baseline-corrected SCR."""
    subjects = sorted(
        agg_df["subject"].unique(),
        key=lambda x: (int(x) if str(x).isdigit() else float("inf"), str(x)),
    )
    n_subjects = len(subjects)
    nrows = math.ceil(n_subjects / ncols)

    # Shared y-limits across all panels with comfortable padding
    y_min = agg_df["scr_bc"].min()
    y_max = agg_df["scr_bc"].max()
    y_pad = (y_max - y_min) * 0.06
    ylim = (min(-0.32, y_min - y_pad), max(1.32, y_max + y_pad))

    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["DejaVu Sans", "Helvetica", "Arial"],
            "axes.edgecolor": "#cccccc",
            "axes.linewidth": 0.6,
        }
    )

    fig, axes = plt.subplots(
        nrows,
        ncols,
        figsize=(ncols * 1.95 + 1.4, nrows * 1.85 + 0.9),
        sharex=True,
        sharey=True,
        facecolor="white",
    )
    axes_flat = np.array(axes).reshape(-1)

    for idx, ax in enumerate(axes_flat):
        if idx >= n_subjects:
            ax.set_visible(False)
            continue

        sub = subjects[idx]
        sub_data = agg_df[agg_df["subject"] == sub]

        # Subtle zero reference line (Event 0 baseline)
        ax.axhline(0.0, color="#999999", linestyle="--", linewidth=0.7, zorder=1)

        for heat in HEAT_ORDER:
            hdf = sub_data[sub_data["heat_level"] == heat].sort_values("event")
            if hdf.empty:
                continue
            ax.plot(
                hdf["event"].values,
                hdf["scr_bc"].values,
                color=HEAT_COLORS[heat],
                linewidth=1.35,
                label=heat,
                zorder=3,
            )

        ax.set_title(str(sub), fontsize=9.5, fontweight="normal", color="#333333", pad=4)
        ax.set_xlim(-0.3, 8.3)
        ax.set_ylim(ylim)
        ax.set_xticks([0, 2, 4, 6, 8])
        ax.set_yticks([0.0, 0.5, 1.0])
        ax.set_xticks([1, 3, 5, 7], minor=True)
        ax.set_yticks([-0.25, 0.25, 0.75, 1.25], minor=True)

        # Clean ggplot2 theme_minimal gridlines & frameless spines
        ax.grid(True, which="major", color="#e5e5e5", linewidth=0.65, zorder=0)
        ax.grid(True, which="minor", color="#f2f2f2", linewidth=0.45, zorder=0)
        for spine in ax.spines.values():
            spine.set_visible(False)

        ax.tick_params(
            axis="both",
            which="both",
            length=0,
            labelsize=8,
            colors="#555555",
            pad=3,
        )

        # Show x tick labels on the bottom-most populated panel of each column
        has_below = (idx + ncols) < n_subjects
        ax.tick_params(labelbottom=not has_below)

        # Show y tick labels only on the leftmost column
        is_left = (idx % ncols) == 0
        ax.tick_params(labelleft=is_left)

    # Shared axis labels
    fig.supxlabel("Outcome.imminence", fontsize=11.5, color="#222222", y=0.015)
    fig.supylabel(
        "Baseline-Corrected SCR  [(Global.Mean - CDA.Tonic) - Event 0]",
        fontsize=11.5,
        color="#222222",
        x=0.012,
    )

    # Right-side legend matching reference plot
    handles = [
        plt.Line2D([0], [0], color=HEAT_COLORS[h], lw=1.8, label=h)
        for h in HEAT_ORDER
    ]
    fig.legend(
        handles=handles,
        title="Heat.level",
        title_fontsize=10,
        fontsize=9,
        loc="center left",
        bbox_to_anchor=(0.915, 0.5),
        frameon=False,
        labelspacing=0.9,
        handlelength=1.6,
    )

    fig.subplots_adjust(
        left=0.055,
        right=0.905,
        top=0.96,
        bottom=0.055,
        wspace=0.14,
        hspace=0.28,
    )

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    fig.savefig(out_path, dpi=220, facecolor="white")
    plt.close(fig)


def parse_args(argv: List[str] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Plot subject-level baseline-corrected SCR across heat levels and trial events."
    )
    parser.add_argument(
        "--ledalab_dir",
        default="/Users/omerdayan/Documents/Abend-Lab-MRI-Analysis/tim_analysis/output_ledalab_2s",
        help="Path to output_ledalab_2s directory.",
    )
    parser.add_argument(
        "--output_dir",
        default="/Users/omerdayan/Documents/Abend-Lab-MRI-Analysis/tim_analysis/scr_subject_plots",
        help="Directory for output figure and summary CSV.",
    )
    parser.add_argument(
        "--ncols",
        type=int,
        default=8,
        help="Number of columns in the subject facet grid (default: 8).",
    )
    return parser.parse_args(argv)


def main(argv: List[str] = None) -> int:
    args = parse_args(argv)
    os.makedirs(args.output_dir, exist_ok=True)

    trial_df, skipped = collect_all_subjects(args.ledalab_dir)
    agg_df = (
        trial_df.groupby(["subject", "heat_level", "event"], as_index=False)["scr_bc"]
        .mean()
    )

    csv_path = os.path.join(args.output_dir, "subject_scr_baseline_corrected.csv")
    agg_df.to_csv(csv_path, index=False)

    fig_path = os.path.join(args.output_dir, "all_subjects_scr_baseline_corrected.png")
    plot_facet_grid(agg_df, fig_path, ncols=args.ncols)

    n_subs = agg_df["subject"].nunique()
    print(f"Processed {n_subs} subjects ({len(trial_df)} trial-events).")
    if skipped:
        print(f"Skipped subjects (missing *_era.txt): {', '.join(skipped)}")
    print(f"Saved figure: {fig_path}")
    print(f"Saved summary CSV: {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
