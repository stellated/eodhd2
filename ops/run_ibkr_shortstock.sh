#!/usr/bin/env bash
# Daily capture of IBKR's public shortstock files (Ian, 2026-12-28): per
# country, each stock's shares available to borrow and its borrow fee and
# rebate rates, plus IBKR Australia's stock margin file. IBKR keeps no past
# versions, so a day missed is lost. See doc/DESIGN_DECISIONS.md, "IBKR
# shortstock files, captured daily".
#
# Source: ftp://ftp2.interactivebrokers.com, user "shortstock", empty
# password. Every <country>.txt is kept (new countries are picked up from the
# listing), plus MARGIN_FILES. Each file is checked before it's kept:
#   - IBKR's <file>.md5 matches (it's the md5 of the file with LF line
#     endings; a binary download has CRLF, so CRs are stripped to compare);
#   - it starts "#BOF|" and its "#EOF|<n>" count equals its data rows.
# A mismatch is retried once (IBKR may regenerate a file mid-download).
#
# Kept unchanged, gzipped, in ${RAW_DIR}/<New York date>/, with a
# manifest.tsv (file, bytes, md5, BOF timestamp, rows). Copied to OneDrive
# (capture/ibkr_shortstock under DATA_ROOT; src/onedrive_paths.py)
# after each run and kept locally 14 days; a failed upload is logged, not
# fatal: the next run uploads again. Any file that fails its checks fails the
# run (after the others are kept and uploaded), so the alert fires.
#
# Weekly (Mondays, or whenever none was taken in the last 7 days), also IBKR
# Australia's full CFD list, from the feed behind IBKR's product search page
# (scripts/get_ibkr_cfd_list.py), as cfd_list_au.json.gz in the same folder.
# Its manifest row gives the gzipped file's bytes, the md5 of the JSON, the
# capture time (New York) and the record count.
#
# Rerunning on the same New York date keeps files already captured that day.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -f "${REPO_DIR}/ops/daily-update.env" ]; then
    # shellcheck disable=SC1091
    source "${REPO_DIR}/ops/daily-update.env"
fi
FTP_URL="${IBKR_FTP_URL:-ftp://ftp2.interactivebrokers.com}"
RAW_DIR="${IBKR_RAW_DIR:-${HOME}/data/ibkr_shortstock}"
if [ -n "${DATA_ROOT:-}" ]; then export DATA_ROOT; fi  # src/onedrive_paths.py
RAW_REMOTE="${IBKR_RAW_REMOTE:-$(python3 "${REPO_DIR}/src/onedrive_paths.py" ibkr_shortstock)}"
MARGIN_FILES="${IBKR_MARGIN_FILES:-stockmargin_final_dtls.IB-AU.dat}"
MIN_COUNTRIES="${IBKR_MIN_COUNTRIES:-15}"
MIN_USA_ROWS="${IBKR_MIN_USA_ROWS:-5000}"

log() { echo "[ibkr-shortstock] $*"; }
fetch() { curl -sS --fail --max-time 300 --retry 2 --user shortstock: "$@"; }

if command -v md5sum >/dev/null 2>&1; then
    md5_of() { md5sum | cut -d' ' -f1; }
else
    md5_of() { md5 -q; }
fi

DAY="$(TZ=America/New_York date +%F)"
OUT="${RAW_DIR}/${DAY}"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/ibkr-shortstock.XXXXXX")"
trap 'rm -rf "${TMP}"' EXIT
mkdir -p "${OUT}"
chmod 700 "${RAW_DIR}" 2>/dev/null || true

listing="$(fetch --list-only "${FTP_URL}/")"
countries="$(printf '%s\n' "${listing}" | tr -d '\r' | grep -E '^[a-z]+\.txt$' || true)"
n_countries="$(printf '%s\n' "${countries}" | grep -c . || true)"
if [ "${n_countries}" -lt "${MIN_COUNTRIES}" ] || ! printf '%s\n' "${countries}" | grep -qx usa.txt; then
    log "ERROR: listing has ${n_countries} country files (or no usa.txt); expected at least ${MIN_COUNTRIES}" >&2
    exit 1
fi

# Checks one downloaded file; prints "<bof timestamp>\t<rows>" if good.
check_file() {
    local f="$1" want="$2" got bof eof rows
    got="$(tr -d '\r' < "${f}" | md5_of)"
    [ "${got}" = "${want}" ] || { echo "md5 ${got} != published ${want}"; return 1; }
    bof="$(head -n 1 "${f}" | tr -d '\r')"
    case "${bof}" in "#BOF|"*) ;; *) echo "no #BOF line"; return 1;; esac
    eof="$(tail -n 1 "${f}" | tr -d '\r')"
    case "${eof}" in "#EOF|"*) ;; *) echo "no #EOF line"; return 1;; esac
    rows="$(tr -d '\r' < "${f}" | grep -cv '^#' || true)"
    [ "${rows}" = "${eof#\#EOF|}" ] || { echo "${rows} data rows, #EOF says ${eof#\#EOF|}"; return 1; }
    printf '%s\t%s\n' "${bof#\#BOF|}" "${rows}"
}

failed=0
manifest="${OUT}/manifest.tsv"
[ -f "${manifest}" ] || printf 'file\tbytes\tmd5\tbof\trows\n' > "${manifest}"
for name in ${countries} ${MARGIN_FILES}; do
    if [ -f "${OUT}/${name}.gz" ]; then
        log "${name}: already captured today"
        continue
    fi
    ok=""
    for attempt in 1 2; do
        if ! fetch -o "${TMP}/${name}" "${FTP_URL}/${name}" \
                || ! want="$(fetch "${FTP_URL}/${name}.md5" | tr -d '\r\n ')"; then
            reason="download failed"
        elif info="$(check_file "${TMP}/${name}" "${want}")"; then
            ok=1
            break
        else
            reason="${info}"
        fi
        log "${name}: attempt ${attempt}: ${reason}"
    done
    if [ -z "${ok}" ]; then
        log "ERROR: ${name} not kept: ${reason}" >&2
        failed=1
        continue
    fi
    rows="${info##*$'\t'}"
    if [ "${name}" = usa.txt ] && [ "${rows}" -lt "${MIN_USA_ROWS}" ]; then
        log "ERROR: usa.txt has only ${rows} rows (minimum ${MIN_USA_ROWS})" >&2
        failed=1
    fi
    bytes="$(wc -c < "${TMP}/${name}" | tr -d ' ')"
    gzip -9 -n -c "${TMP}/${name}" > "${OUT}/${name}.gz.part"
    mv "${OUT}/${name}.gz.part" "${OUT}/${name}.gz"
    printf '%s\t%s\t%s\t%s\n' "${name}" "${bytes}" "${want}" "${info}" >> "${manifest}"
    log "${name}: ${rows} rows, BOF ${info%%$'\t'*}"
done

# Weekly: IBKR Australia's full CFD list (scripts/get_ibkr_cfd_list.py), on
# Mondays (New York), or on any day if none was taken in the last 7 days.
CFD_FILE="cfd_list_au.json.gz"
if [ "$(TZ=America/New_York date +%u)" = 1 ] \
        || [ -z "$(find "${RAW_DIR}" -name "${CFD_FILE}" -mtime -7 2>/dev/null)" ]; then
    if [ -f "${OUT}/${CFD_FILE}" ]; then
        log "${CFD_FILE}: already captured today"
    elif info="$(python3 "${REPO_DIR}/scripts/get_ibkr_cfd_list.py" "${OUT}/${CFD_FILE}" 2>&1)"; then
        bytes="$(wc -c < "${OUT}/${CFD_FILE}" | tr -d ' ')"
        sum="$(gzip -dc "${OUT}/${CFD_FILE}" | md5_of)"
        printf '%s\t%s\t%s\t%s\t%s\n' "${CFD_FILE}" "${bytes}" "${sum}" \
            "$(TZ=America/New_York date '+%Y.%m.%d|%H:%M:%S')" "${info%% CFDs*}" >> "${manifest}"
        log "${CFD_FILE}: ${info}"
    else
        log "ERROR: CFD list not kept: ${info}" >&2
        failed=1
    fi
fi

if rclone copy "${RAW_DIR}" "${RAW_REMOTE}" \
        && rclone move "${RAW_DIR}" "${RAW_REMOTE}" --min-age 14d; then
    find "${RAW_DIR}" -mindepth 1 -type d -empty -delete
    log "copied to ${RAW_REMOTE}"
else
    log "WARNING: upload to ${RAW_REMOTE} failed; next run retries" >&2
fi
exit "${failed}"
