#!/bin/bash

# --- Script: 00_create_timings.sh ---
# Description: Converts event .tsv files into AFNI-compatible .1D timing files for TIM paradigm.

set -euo pipefail

# Get script directory and source unified logging helpers
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &> /dev/null && pwd)"
# shellcheck source=./utils_colors.sh
source "${SCRIPT_DIR}/utils_colors.sh"

# Default configuration values
SUBJECT=""
SESSION="1"
INPUT_DIR=""
RUNS=5
LAG=0

# Parse command-line arguments
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --subject)
            SUBJECT="$2"
            shift 2
            ;;
        --session)
            SESSION="$2"
            shift 2
            ;;
        --input)
            INPUT_DIR="$2"
            shift 2
            ;;
        --runs)
            RUNS="$2"
            shift 2
            ;;
        --lag)
            LAG="$2"
            shift 2
            ;;
        *)
            log_error "Unknown option: $1"
            exit 1
            ;;
    esac
done

# Validate required arguments
if [[ -z "${SUBJECT}" ]] || [[ -z "${SESSION}" ]] || [[ -z "${INPUT_DIR}" ]]; then
    log_error "Usage: $0 --subject <ID> --session <N> --input <dir> [--runs <N>] [--lag <N>]"
    exit 1
fi

SESSION_PREFIX="ses-${SESSION}"
FUNC_DIR="${INPUT_DIR}/${SUBJECT}/${SESSION_PREFIX}/func"

print_header "Starting Onset Conversion for ${SUBJECT}, ${SESSION_PREFIX}"
log_info "Runs: ${RUNS}"
log_info "Lag: ${LAG} seconds"

if [[ ! -d "${FUNC_DIR}" ]]; then
    log_error "Func directory not found at ${FUNC_DIR}"
    exit 1
fi

cd "${FUNC_DIR}"
if [[ -d "./timings" ]]; then
    log_warn "Removing existing timings directory."
    rm -rf ./timings
fi
mkdir -p timings

for i in $(seq 1 "${RUNS}"); do
    TSV_FILE="${SUBJECT}_${SESSION_PREFIX}_task-tim_run-${i}_events.tsv"
    if [[ ! -f "${TSV_FILE}" ]]; then
        log_warn "Event file not found, skipping: ${TSV_FILE}"
        continue
    fi

    # Timed events - square onset
    awk -v lag_val="${LAG}" '{if ($3=="21") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/green_square_onset_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="41") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/yellow_square_onset_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="81") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/red_square_onset_run${i}.txt"

    # Amplitude events - square onset
    awk -v lag_val="${LAG}" '{if ($3=="21") {printf $1 - lag_val"*2 "}}' "${TSV_FILE}" >> "timings/amp_square_onset_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="41") {printf $1 - lag_val"*6 "}}' "${TSV_FILE}" >> "timings/amp_square_onset_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="81") {printf $1 - lag_val"*8 "}}' "${TSV_FILE}" >> "timings/amp_square_onset_run${i}.txt"
    if [[ -f "timings/amp_square_onset_run${i}.txt" ]]; then
        echo $(cat "timings/amp_square_onset_run${i}.txt") >> timings/amp_square_onset.1D
        rm -f "timings/amp_square_onset_run${i}.txt"
    fi

    # Timed events - pre heat
    awk -v lag_val="${LAG}" '{if ($3=="25") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/low_temp_pre_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="45") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/med_temp_pre_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="85") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/high_temp_pre_pain_run${i}.txt"

    # Amplitude events - pre heat
    awk -v lag_val="${LAG}" '{if ($3=="25") {printf $1 - lag_val"*2 "}}' "${TSV_FILE}" >> "timings/amp_pre_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="45") {printf $1 - lag_val"*6 "}}' "${TSV_FILE}" >> "timings/amp_pre_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="85") {printf $1 - lag_val"*8 "}}' "${TSV_FILE}" >> "timings/amp_pre_pain_run${i}.txt"
    if [[ -f "timings/amp_pre_pain_run${i}.txt" ]]; then
        echo $(cat "timings/amp_pre_pain_run${i}.txt") >> timings/amp_pre_pain.1D
        rm -f "timings/amp_pre_pain_run${i}.txt"
    fi

    # Timed events - heat
    awk -v lag_val="${LAG}" '{if ($3=="26") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/low_temp_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="46") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/med_temp_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="86") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/high_temp_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="26" || $3=="46" || $3=="86") {print $1 - lag_val, $2, 1}}' "${TSV_FILE}" > "timings/all_pain_run${i}.txt"

    # Timed events - post-pain ITI and pain rating combined (9s block starting 2s before rating event [2/4/8]7)
    awk -v lag_val="${LAG}" '{if ($3=="27" || $3=="47" || $3=="87") {print $1 - 2 - lag_val, 9, 1}}' "${TSV_FILE}" > "timings/post_pain_run${i}.txt"

    # Duration-modulated anticipation events (cue onset [2/4/8]1 until pain onset [2/4/8]6)
    awk -v lag_val="${LAG}" '
        $3=="21" || $3=="41" || $3=="81" { cue_onset = $1 - lag_val; raw_cue = $1 }
        ($3=="26" || $3=="46" || $3=="86") && raw_cue != "" {
            tok = sprintf("%s:%g", cue_onset, $1 - raw_cue)
            all_dm = (all_dm ? all_dm " " : "") tok
            if ($3=="26") low_dm = (low_dm ? low_dm " " : "") tok
            if ($3=="46") med_dm = (med_dm ? med_dm " " : "") tok
            if ($3=="86") high_dm = (high_dm ? high_dm " " : "") tok
            raw_cue = ""
        }
        END {
            if (low_dm != "")  print low_dm  >> "timings/low_antic_dm.1D"
            if (med_dm != "")  print med_dm  >> "timings/med_antic_dm.1D"
            if (high_dm != "") print high_dm >> "timings/high_antic_dm.1D"
            if (all_dm != "")  print all_dm  >> "timings/all_antic_dm.1D"
        }
    ' "${TSV_FILE}"

    # Amplitude events - heat
    awk -v lag_val="${LAG}" '{if ($3=="26") {printf $1 - lag_val"*2 "}}' "${TSV_FILE}" >> "timings/amp_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="46") {printf $1 - lag_val"*6 "}}' "${TSV_FILE}" >> "timings/amp_pain_run${i}.txt"
    awk -v lag_val="${LAG}" '{if ($3=="86") {printf $1 - lag_val"*8 "}}' "${TSV_FILE}" >> "timings/amp_pain_run${i}.txt"
    if [[ -f "timings/amp_pain_run${i}.txt" ]]; then
        echo $(cat "timings/amp_pain_run${i}.txt") >> timings/amp_pain.1D
        rm -f "timings/amp_pain_run${i}.txt"
    fi

    # SCR and Rating amplitude files
    if [[ -f "anticipation_scr_amplitude_run-${i}.txt" ]]; then
        awk -v lag_val="${LAG}" '{print $2 - lag_val"*"$3}' "anticipation_scr_amplitude_run-${i}.txt" > "timings/anticipation_scr_amp_run-${i}.txt"
        echo $(cat "timings/anticipation_scr_amp_run-${i}.txt") >> timings/anticipation_scr_amp.1D
        rm -f timings/anticipation_scr_amp_run-*.txt

        awk -v lag_val="${LAG}" '($1 % 10) >= 1 && ($1 % 10) <= 4 { line = (line ? line " " : "") ($2 - lag_val) "*" $3 } END { print (line != "" ? line : "*") }' "anticipation_scr_amplitude_run-${i}.txt" >> timings/anticipation_scr_amp_4bins.1D

        awk -v lag_val="${LAG}" '{print ($2 - lag_val) "*" ($1 % 10)}' "anticipation_scr_amplitude_run-${i}.txt" > "timings/anticipation_1234_amp_run-${i}.txt"
        echo $(cat "timings/anticipation_1234_amp_run-${i}.txt") >> timings/anticipation_1234_amp.1D
        rm -f timings/anticipation_1234*.txt
    fi

    if [[ -f "pain_scr_amplitude_run-${i}.txt" ]]; then
        awk -v lag_val="${LAG}" '{print $2 - lag_val"*"$3}' "pain_scr_amplitude_run-${i}.txt" > "timings/pain_scr_amp_run-${i}.txt"
        echo $(cat "timings/pain_scr_amp_run-${i}.txt") >> timings/pain_scr_amp.1D
        rm -f timings/pain_scr_amp_run-*.txt

        awk -v lag_val="${LAG}" '{print $2 - lag_val"*"$4}' "pain_scr_amplitude_run-${i}.txt" > "timings/pain_rating_amp_run-${i}.txt"
        echo $(cat "timings/pain_rating_amp_run-${i}.txt") >> timings/pain_rating_amp.1D
        rm -f timings/pain_rating_amp_run-*.txt
    fi

    if [[ -f "post_pain_scr_amplitude_run-${i}.txt" ]]; then
        awk -v lag_val="${LAG}" '{print $2 - lag_val"*"$3}' "post_pain_scr_amplitude_run-${i}.txt" > "timings/post_pain_scr_amp_run-${i}.txt"
        echo $(cat "timings/post_pain_scr_amp_run-${i}.txt") >> timings/post_pain_scr_amp.1D
        rm -f timings/post_pain_scr_amp_run-*.txt
    fi

    if [[ -f "pain_scr_amplitude_run-${i}.txt" ]] && [[ -f "post_pain_scr_amplitude_run-${i}.txt" ]]; then
        paste "pain_scr_amplitude_run-${i}.txt" "post_pain_scr_amplitude_run-${i}.txt" | awk -v lag_val="${LAG}" '{ if (NF >= 10) print $2 - lag_val"*"$8; else print $2 - lag_val"*"$7 }' > "timings/pain_post_pain_scr_amp_run-${i}.txt"
        echo $(cat "timings/pain_post_pain_scr_amp_run-${i}.txt") >> timings/pain_post_pain_scr_amp.1D
        rm -f timings/pain_post_pain_scr_amp_run-*.txt
    fi
done

# Convert to AFNI format using timing_tool.py
cd timings
for prefix in low_temp_pre_pain med_temp_pre_pain high_temp_pre_pain low_temp_pain med_temp_pain high_temp_pain all_pain post_pain green_square_onset yellow_square_onset red_square_onset; do
    if compgen -G "${prefix}*.txt" > /dev/null; then
        timing_tool.py -fsl_timing_files ${prefix}*.txt -write_timing "${prefix}.1D"
        rm -f ${prefix}*.txt
    fi
done

log_success "Onset Conversion for ${SUBJECT} Complete"
