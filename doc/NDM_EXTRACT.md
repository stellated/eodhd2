# ndm in-sample extract: schema and caveats

For the ndm analysis project. Answers `ndm/proposals/eodhd2-ndm-orb.md`
(reply `eodhd2-ndm-orb.reply.md`). The file is
`ndm_insample_2026-12-01.db`, read-only, built by eodhd2's
`scripts/build_ndm_extract.py`. `extract_info` records the build: commit,
the three source files with their sha1 and origin, and the in-sample
period.

The matched controls (request items 5a and 5b) aren't in this file. They
come as an add-on once ndm has fixed the matching rule (reply §5).

## In-sample and hold-out

- **In-sample** (Ian, 2026-12-01, matching orb's hold-out): NDM picks
  dated 2024-01-31 to 2024-10-30, so trade days 2024-02-01 to 2024-10-31.
  That's 950 picks on 190 pick dates, 5 a day, 62 tickers.
- **Hold-out:** picks dated 2024-10-31 onward (trade days from
  2024-11-01).
- **Nothing in the file is dated after 2024-10-31.** The builder checks
  every date column and stops if one is later. The exceptions are build
  metadata (`fetch_status.fetched_at`, `extract_info`), and UTC times
  that fall on 2024-11-01 for an evening event on 10-31 in New York.
- **Company names are as of the cut-off.** `edgar_company.entity_at_cutoff`
  is the name the company had on 2024-10-31. `symbol_override` says only
  that EODHD keeps the series under another symbol, not why.

## Tables

| Table | Key | Contents |
|---|---|---|
| `picks` | `pick_date, ticker` | 950 picks (below). |
| `intraday_5m` | `code, timestamp` | EODHD 5m bars, regular hours, for each pick's trade day and the 20 sessions before it; SPY over every pick's window. 269,231 rows, 63 codes, 2024-01-03 to 2024-10-31. 4,956 bars have no volume (padding, below). Columns as in eodhd2's `intraday_5m`: `local_date`, `local_time` (New York), op/hi/lo/cl/vo. |
| `daily` | `code, timestamp` | EODHD daily bars incl. `ac`, the 62 tickers and SPY, from 2023-02-02 (250 sessions before the first trade day) to 2024-10-31. 27,079 rows. |
| `sessions` | `date` | NYSE sessions from 2024-01-03 to 2024-10-31 with open and close (UTC); `early_close` = 1 on half-days (2024-07-03 only, close 13:00 New York). 210 rows. |
| `risk_regime` | `date` | Alphanume's S&P 500 Risk Regime, 2023-01-03 to 2024-10-31 (461 labels), with `available_at`. |
| `earnings_8k` | `ticker, accession` | SEC 8-K filings with Item 2.02 (results of operations), 2023-01-01 to 2024-10-31: 435 filings for 58 tickers. |
| `periodic_reports` | `ticker, accession` | 10-Q, 10-K, 20-F and 40-F filings, same span: 415. |
| `edgar_company` | `ticker` | Each ticker's EDGAR company (CIK), its name at the cut-off, and its counts of the two kinds of filing. |
| `ig` | `trade_date, code` | IG's row for each pick's ticker from the latest file IG generated before the trade day, through `ticker_aliases`, with `snapshot_age_days`. 940 rows. |
| `splits` | `code, date` | Splits and spin-offs read from daily `ac` against `cl` (12). |
| `volume_ratio` | `code, date` | Each 5m day's summed 5m volume against the daily bar's volume, with its bar counts (3,415). |
| `return_check` | `pick_date, ticker` | NDM's `return` against EODHD's (below). |
| `coverage_gaps` | | Trade days and lookback windows short of 5m bars (25 rows, all DJT). |
| `fetch_status` | `code, interval` | Each EODHD request: symbol used, span, rows, error. |
| `symbol_override` | `ticker` | The 3 tickers fetched under another EODHD symbol (below). |
| `extract_info` | `key` | Build details. |

### `picks`

| Column | Meaning |
|---|---|
| `pick_date` | Alphanume's `date`: the day the pick was published. |
| `trade_date` | The next NYSE session, the day the pick is for. |
| `ticker`, `code` | As published; `code` is EODHD form (`AAPL.US`) and is the key into the bar tables. |
| `ret`, `absolute_move` | Alphanume's `return` and `absolute_move` (%), close-to-close from `pick_date` to `trade_date`. |
| `pick_available_at` | 15:30 New York on `pick_date` (UTC). Alphanume says about 15:30; the trial's captures saw picks between 15:15 and 15:53. |
| `result_available_at` | The trade day's close (UTC). `ret` and `absolute_move` aren't known before it, so they can't be a signal for the trade day itself. |
| `earnings_8k_session` | 1 if an Item 2.02 8-K's first session after acceptance is the trade day, 0 if not, NULL for the 4 companies with no such 8-Ks at all (below). 35 ones, 869 zeros, 46 NULLs. |

## Available times

- **Picks:** `pick_available_at`. **Results:** `result_available_at`.
- **Risk Regime:** a session's label publishes at 10:10 New York during
  that session (`available_at`), after a 10:00 entry. Use the previous
  session's label.
- **EDGAR filings:** `accepted_utc` / `accepted_ny` is when the SEC
  accepted the filing. EDGAR's `acceptanceDateTime` is UTC: AAPL's 16:30
  New York releases show as 20:30Z in summer and 21:30Z in winter.
  `first_session_after` is the first session whose open is after
  acceptance: a filing at 07:00 applies to that day, one at 16:05 to the
  next session. It's NULL for one filing accepted after the close on
  2024-10-31, since its session is in the hold-out.
- **IG:** the file generated before the trade day. IG generates the file
  for a day at about 23:00 UTC, after the close, so the trade day's own
  file isn't used.

## Checks run before delivery

- **NDM's `return` against EODHD's** close-to-close (`ac` on the trade day
  over `ac` on the pick date), for all 950 picks: median absolute
  difference 0.095 points; 62 differ by more than 0.5, 11 by more than 1,
  2 by more than 2 (FFIE, under $1, 2024-06-20 and 06-21). The largest
  counts are low-priced or very volatile names (TLRY 12, FFIE 10, NYCB
  6). No pick lacks an EODHD return. This is also what confirms the three
  symbol overrides: before them, SPWR and PARA were other companies'
  series.
- **5m coverage:** every trade day has 5m bars with volume except 6 DJT
  trade days (2024-05-03 to 05-14). EODHD has no DJT 5m bars with
  volume from the 2024-03-26 listing to 2024-06-12: 2024-04-05 to 04-24
  are all zero-volume bars, then nothing. A fresh request returns the
  same, and DWAC (its predecessor) has no 5m data. 19 DJT picks (the 6
  above among them) have 1 to 14 of their 20 lookback sessions without
  5m bars. All in `coverage_gaps`; nothing is dropped.
- **Hold-out:** no date after 2024-10-31 (above).

## Caveats

- **Symbol overrides.** EODHD's current WOLF, SPWR and PARA are other
  securities. Their series for the period are WOLF_old2, SPWR_old and
  PARA_old2, fetched under those and labelled with the picked ticker.
- **SPWR's series ends 2024-08-15** (last day with volume); its last
  trade day is 2024-07-02.
- **Earnings dates from EDGAR, not a calendar.** EODHD's earnings
  calendar isn't on eodhd2's plan.
  - An earnings 8-K is usually filed with the press release, but may come
    later.
  - Some US companies announce results without an Item 2.02 8-K: SRPT (2
    in the period), IBRX (1), DJT (1); CORZ, HUT, MARA have 3-4. Use
    `periodic_reports` (10-Q/10-K acceptance) for these, or treat their
    earnings flag as incomplete.
  - Foreign issuers (ACB, BITF, IREN, MANU) file 6-Ks without item codes,
    so they have no earnings 8-Ks and `earnings_8k_session` is NULL.
    TEM listed in 2024-06 and has one.
  - Tickers were mapped to companies by EDGAR's ticker search, or, where
    that no longer lists them or lists another company (SPWR, PARA, FFIE,
    NYCB, RDFN, SAVA, BITF, GE), by name, each checked against the
    company's own filing index.
- **IG is stale for most of the period.** IG's file exists daily to
  2024-04-10, then not until after the cut-off. Trade days to 2024-04-17
  have a file at most 7 days old (245 rows); later ones use the
  2024-04-10 file, up to 204 days old (`snapshot_age_days`). TEM (10
  picks) listed after that file and has no IG row. `shortable`: Yes 572,
  No 137, Call In 231.
- **5m volume is unreliable as a quantity** (eodhd2
  `doc/LIMITATIONS.md` §7). `volume_ratio` gives each day's 5m total
  against daily: 383 days above 1.25x, 177 below 0.5x. Use daily `vo` x
  `cl` for liquidity. Ratios within the 5m feed are safer, but check
  `volume_ratio` for the day.
- **Bars with no volume** (`vo = 0`) are padding, prices carried forward
  from the last trade, never real trades.
- **Unadjusted prices:** 5m and daily op/hi/lo/cl are as traded; only
  daily `ac` is adjusted. A split inside a 20-session lookback (`splits`:
  e.g. SMCI 10-for-1 2024-10-01, MSTR 10-for-1 2024-08-08, NYCB 1-for-3
  2024-07-12) distorts 5m ranges and volumes across it. GE's 1.253 on
  2024-04-02 is the GE Vernova spin-off, SIRI's 0.1 on 2024-09-10 the
  Liberty Sirius XM merger.
- **Half-days:** 2024-07-03 is the only one in range (`sessions`, close
  13:00). EODHD has bars at and after the close that day: a 13:00 bar
  (often with volume, likely the closing print) and, for some codes,
  zero-volume padding to 16:00. Use bars that start before
  `sessions.close_utc`; the last is 12:55. SPY's 12:50 and 12:55 bars
  that day have no volume.
