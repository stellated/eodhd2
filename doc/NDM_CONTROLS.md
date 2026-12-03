# ndm matched controls add-on: schema and caveats

For the ndm analysis project. Answers the 2026-12-03 follow-up in
`ndm/proposals/eodhd2-ndm-orb.md` (request items 5a and 5b; reply
`eodhd2-ndm-orb.reply.md`).
- **The file:** `ndm_controls_2026-12-02.db`, read-only, an add-on to
  `ndm_insample_2026-12-01.db`.
- **The builder:** eodhd2's `scripts/build_ndm_controls.py`.
- **Provenance:** `extract_info` records the commit, each source file's
  sha1 and origin, and the rule.

## In-sample and hold-out

- **Same period as the main extract:** pick dates 2024-01-31 to
  2024-10-30, trade days to 2024-10-31.
- **Nothing in the file is dated after 2024-10-31.** The same
  exceptions as the main extract apply: build metadata
  (`fetch_status.fetched_at`, `extract_info`).
- **Only data up to each pick date's close** goes into the selection:
  the Optionable Tickers snapshot, the bars for ATR% and dollar volume,
  and the exclusion window. The exclusion window looks back only.
- **Company names are as of the cut-off** (`edgar_company.entity_at_cutoff`).

## The rule, as applied

ndm's rule of 2026-12-03, unchanged:
1. **Candidates:** the latest Optionable Tickers snapshot on or before
   D. Ten snapshots are used, 2024-01-02 to 2024-10-01, at most 30 days
   old.
   - Kept: EODHD type `Common Stock` (ADRs included).
   - Excluded: D's picks and the picks of the 5 sessions before.
2. **ATR%:** 14 true ranges on split-adjusted high, low and close
   (scaled by `ac`/`cl`), divided by D's adjusted close. It needs 15
   sessions with bars, ending with D.
3. **Dollar volume:** the median of unadjusted `vo` × `cl` over the 20
   sessions ending on D.
4. **Distance:** Euclidean on z-scores of ln(ATR%) and ln(dollar
   volume). The z-scores use the mean and population SD over that
   date's eligible candidates plus its 5 picks.
5. **Matching:** picks are taken in ascending order of their nearest
   distance. Each takes its 2 nearest candidates not already taken on
   D. Ties go to the alphabetically first ticker. Controls are never
   replaced.

**Bars for the selection:**
- Candidates' bars come from the bars behind qgmi's in-sample extract
  (`universe.db`).
- Where qgmi's reused-symbol add-on (`qgmi_reuse_2026-12-01.db`) has a
  corrected series, that series replaces them.
- Picks' bars come from the main extract.
- A candidate whose symbol EODHD gave to another company keeps its
  `_old` series, named in `eodhd_symbol`.

## Tables

| Table | Key | Contents |
|---|---|---|
| `controls` | `pick_date, ticker` | 1,900 controls, 10 per date on all 190 dates, 292 tickers. Columns as requested: `trade_date`, `code`, `matched_ticker`, `match_rank` (1 or 2), `distance`, `atr_pct`, `dollar_volume`, `matched_atr_pct`, `matched_dollar_volume`, `snapshot_date`; also `eodhd_symbol` and `earnings_8k_session` (as for the picks). |
| `pick_inputs` | `pick_date, ticker` | The 950 picks' ATR% and dollar volume, eligibility, nearest distance and matching order. |
| `match_pool` | `pick_date` | Per date: snapshot and its size, how many were excluded (recent picks, not common stock, short window), eligible candidates (3,651 to 3,823) and picks, and the means and SDs of ln(ATR%) and ln(dollar volume) used for the z-scores. |
| `candidates` | `pick_date, ticker` | Every snapshot ticker on every date: type, ATR%, dollar volume, `eligible`, and the `reason` when not. 714,619 rows. |
| `balance` | `measure` | Picks against controls: means, SMD, `flagged` (\|SMD\| > 0.1), medians. |
| `recompute_check` | `role, pick_date, ticker` | 5 picks and 5 controls, ATR% and dollar volume recomputed from `daily`. |
| `intraday_5m` | `code, timestamp` | 5m bars for each control's trade day and the 20 sessions before it. 982,658 rows, 289 codes, 2024-01-03 to 2024-10-31; 26,197 bars have no volume (padding). |
| `daily` | `code, timestamp` | Daily bars incl. `ac`, 250 sessions before the first trade day to 2024-10-31 (from 2023-02-02). 108,291 rows, 292 codes. |
| `splits` | `code, date` | 22, derived from the daily bars as in the main extract. |
| `volume_ratio` | `code, date` | 5m volume over daily volume, for the controls' 5m days. 12,465 rows. |
| `ig` | `trade_date, code` | IG's row from the latest file before the trade day, with `snapshot_age_days`. 1,802 rows. |
| `earnings_8k`, `periodic_reports` | `ticker, accession` | As in the main extract: 2,075 Item 2.02 8-Ks for 275 tickers, and 1,952 periodic reports, 2023-01-01 to 2024-10-31. |
| `edgar_company` | `ticker` | Each control ticker's EDGAR company (CIK), name at the cut-off, `status`, and filing counts. |
| `coverage_gaps` | `pick_date, ticker, reason` | Controls with 5m bars missing on the trade day or in its lookback. |
| `fetch_status` | `code, interval` | One row per fetch. |
| `extract_info` | `key` | Build details. |

The request's `match_inputs` is `pick_inputs` (the picks' values) plus
`match_pool` (the counts, means and SDs).

## Checks run before delivery

- **Counts:** all 950 picks are eligible, so there are 10 controls on
  every one of the 190 dates and 1,900 in all. There are no shortfalls.
- **Exclusions:** no control is a pick of its date or of the 5 sessions
  before. No control appears twice on one date.
- **Timing:**
  - every snapshot date is on or before its pick date;
  - every ATR and dollar-volume window ends on D;
  - every trade date is after its pick date;
  - nothing in the file is dated after 2024-10-31 (every date and text
    column was scanned).
- **Balance (flagged):** the controls are less volatile and less traded
  than the picks.

  | Measure | SMD (ln) | Median, picks | Median, controls |
  |---|---|---|---|
  | ATR% | 0.268 | 10.75 | 9.86 |
  | Dollar volume | 0.229 | $101.4m | $69.9m |

- **Recomputation:** 9 of the 10 sampled values match exactly. CLSK
  2024-02-06 differs by 0.001%. EODHD revised CLSK's daily volumes
  slightly between the fetch behind the selection (2026-10-29: rounded
  to hundreds) and this extract's (exact), and its highs and lows by up
  to 0.0003.
- **5m coverage:**
  - 42 controls have no 5m bars with volume on the trade day. All are
    listed in `coverage_gaps`; none is replaced.
    - NOVA: 33. EODHD returns no 5m bars for it over the period.
    - DJT: 4. The same gap as for the picks, to 2024-06-12.
    - WW: 2. Its `_old` series has no intraday data.
    - INBX, HLTH and WULF: 1 each.
  - 45 more have lookback sessions missing.

## Caveats

- **Why the balance is off.**
  - NDM's picks sit in the high-volatility, high-volume tail. With 2
    controls per pick and no reuse within a date, close neighbours run
    out.
  - Distances: median 0.21, 90th percentile 0.81, maximum 2.07.
    121 controls are more than 1.0 away.
  - The worst pairs are GME's June 2024 picks (ATR% about 30, dollar
    volume about $2.2bn). Nothing in the universe is like it, and its
    controls include DELL, MARA and BMEA.
  - The rule is ndm's, so this is flagged, not fixed.
- **Frequent controls:** CLSK is a control 103 times, then SMR 50,
  SEDG 48 and IREN 45. A ticker may repeat across dates, as the rule
  allows.
- **Reused symbols:** 18 controls (7 tickers: AKTS, HLTH, LIFE, PARA,
  SPWR, WOLF, WW) are another company at EODHD now. Their bars come from
  the `_old` series named in `eodhd_symbol`.
- **Earnings:**
  - 31 control tickers that EDGAR's search no longer lists were matched
    to their company by EODHD's name (`status = 'ok_by_name'`).
  - 14 more were matched by hand from EDGAR's full-text search of
    their 2024 filings (`ok`).
  - 17 companies file no Item 2.02 8-Ks, mostly foreign issuers, so 119
    controls have `earnings_8k_session` NULL.
  - 21 controls trade on an earnings day.
- **IG:**
  - 98 controls (13 tickers) have no IG row.
  - Files at most a week old exist only for trade days to 2024-04-17,
    as for the picks.
  - Ages: 489 rows are at most 7 days old, 200 are 8-31 days, 582 are
    32-120 days and 531 are older.
- **5m volume** has the same caveats as in the main extract (eodhd2
  `doc/LIMITATIONS.md` §7). Use `daily.vo` for liquidity.
