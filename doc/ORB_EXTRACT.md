# orb 5m extract: schema and caveats

For the orb analysis project. Answers `orb/proposals/eodhd2-orb-5m.md`
(reply `eodhd2-orb-5m.reply.md`). The file is `orb_5m_2026-12-09.db`,
read-only, built by eodhd2's `scripts/build_orb_extract.py`.
`extract_info` records the build: the eodhd2 commit, and each source's
sha1 and origin. The sources are orb's `tickers.csv`, the dated work db
`orb.2026-12-09b.db`, the `refdata.db` snapshot, and the qgmi in-sample
extract orb selected from.

Schema and conventions follow ndm's extract (`NDM_EXTRACT.md`).

## In-sample and hold-out

- **In-sample:** orb's 48 rebalances, 2020-11-02 to 2024-10-01, with
  sessions to 2024-10-31.
- **Hold-out:** from 2024-11-01, for orb and qgmi alike.
- **Nothing in the file is dated after 2024-10-31.** The builder scans
  every text value that starts with a date, in every column of every
  table, and stops if one is later. Exempt:
  - build metadata (`fetch_status.fetched_at`, `extract_info`);
  - UTC times on 2024-11-01 that fall on the evening of 10-31 in New
    York.
- **Two filings are left out** because EDGAR dated them 2024-11-01:
  AMZN's and INTC's 10-Qs, accepted after 18:00 New York on 10-31.
  Their first session is in the hold-out anyway.

## Tables

| Table | Key | Contents |
|---|---|---|
| `baskets` | `date, role, code` | orb's `tickers.csv`, unchanged: 3,840 rows, 3,437 distinct (date, code), 478 codes. Roles: `rank` 1,920 rows (312 codes), `control_exante` 960 (299), `control_hindsight` 960 (386). |
| `intraday_5m` | `code, timestamp` | EODHD 5m bars, regular hours, as traded. Each ticker-month's sessions from `first_session` to `last_session`, plus the 20 sessions before. SPY every session from 2020-10-12. 8,234,783 rows, 479 codes. Columns as in ndm's: `local_date`, `local_time` (New York), op/hi/lo/cl/vo. |
| `daily` | `code, timestamp` | EODHD daily bars incl. `ac`, from 250 sessions before each code's first `first_session` to 2024-10-31 (earliest 2019-11-06). 440,333 rows. |
| `sessions` | `date` | NYSE sessions 2020-10-01 to 2024-10-31: open and close (UTC), `early_close`, `last_bar_ny` (`15:55`, or `12:55` on the 7 half-days). |
| `splits` | `code, date` | Splits, spin-offs and large special dividends, read from daily `ac` against `cl` (33). |
| `volume_ratio` | `code, date` | Each 5m day's summed 5m volume against the daily bar's volume, with its bar counts (104,720). |
| `ig` | `date, code` | IG's row for each (code, in-force session): the latest file IG generated before the session's date, through `ticker_aliases`, with `snapshot_age_days`. 71,022 rows (below). |
| `earnings_8k` | `ticker, accession` | SEC 8-Ks with Item 2.02 (results of operations), 2020-09-01 to 2024-10-31: 7,538. `first_session_after` is the first session whose open is after acceptance. |
| `periodic_reports` | `ticker, accession` | 10-Q, 10-K, 20-F and 40-F filings, same span: 7,254. |
| `edgar_company` | `ticker` | Each ticker's EDGAR company (CIK), its name at the cut-off, and its counts of the two kinds of filing. |
| `symbol_override` | `code` | The 8 codes fetched under another EODHD symbol (below). |
| `reuse_flags` | `date, role, code` | Every basket row fetched under an override (61), with a note on whether orb's selection bars were the same company's. |
| `price_check` | `code, date` | 5m against daily for each in-force session, in % (below). |
| `selection_check` | `code, date` | Each in-force session's daily `cl` and `ac` here against the qgmi in-sample extract's, which orb selected on (below). |
| `coverage_gaps` | | Sessions short of 5m bars with volume, or of a daily bar with volume (`kind`: `in_force` or `lookback`). |
| `fetch_status` | `code, interval, from_date` | Each EODHD request: symbol used, span, rows, error. |
| `extract_info` | `key` | Build details. |

## Time stamps

- `timestamp` is the bar's **start**, in UTC (Unix seconds).
  `local_date`/`local_time` are New York time.
- Checked across both DST changes in 2021 on SPY:
  - the 09:30 bar is 14:30Z on 2021-03-12 (EST) and 13:30Z on
    2021-03-15 (EDT);
  - it's 13:30Z on 2021-11-05 and 14:30Z on 2021-11-08.
  - The last regular bar is 15:55 throughout.
- **Half-days** (7; `sessions.early_close` = 1) end with the 12:55 bar.
  EODHD may also have a 13:00 bar (the closing print) and zero-volume
  padding after it. Use bars that start before `sessions.close_utc`.

## Reused and renamed symbols (`symbol_override`, `reuse_flags`)

EODHD keeps these companies' series for the period under another symbol.
Their bars are fetched under that symbol and labelled with orb's code:

| Code | Fetched as | Why |
|---|---|---|
| BBBY | BBBY_old | Bed Bath & Beyond. EODHD's BBBY is a later security that took the symbol. |
| SDC | SDC_old | SmileDirectClub. EODHD's SDC is now an ETF and serves nothing for the period. |
| SQ | XYZ | Square/Block, renamed 2025. SQ has daily bars but no 5m. |
| FISV | FISV_old | Fiserv. FISV has no 5m for 2022-05 to 2023-03. |
| HFC | DINO | HollyFrontier, now HF Sinclair. HFC has no 5m for the period. |
| VIAC | PARA_old2 | ViacomCBS, renamed Paramount Global 2022-02-16. VIAC's 5m starts 2022-01-19. |
| ANTM | ELV | Anthem, renamed Elevance Health 2022-06-28. ANTM's 5m starts 2022-05-31. |
| GPS | GAP from 2024-08-22 (5m); GAP for daily | Gap Inc's ticker change. GAP's 5m starts that day; GPS's stops. |

For all but BBBY, the daily bars here match the extract orb selected on
(`selection_check`), so orb's ranks and matches stand.

**BBBY doesn't.** In the qgmi in-sample extract, plain BBBY in 2020-21 is
the later holder of the symbol. EDGAR shows that company as Overstock.com
(later Beyond, Inc.): a close of 58.38 on 2020-11-02 against Bed Bath & Beyond's 20.20. So
orb's 12 BBBY rows (`reuse_flags`) were ranked or matched on another
company's prices. The bars delivered here are Bed Bath & Beyond's: the
stock that traded as BBBY then. Whether to keep, drop or re-select those
rows is orb's call. qgmi's frozen in-sample ranking has the same issue.
qgmi's hold-out run used the reuse fix.

## Checks run before delivery

- **Coverage:** 71,947 in-force (code, session) pairs.
  - 71,719 have 5m bars: all 78 on a full day, all 42 on a half-day.
    95.7% of full days have volume in all 78 bars.
  - `coverage_gaps` lists the rest, nothing dropped:
    - **FSR** (Fisker): no 5m at EODHD from 2021-01 to 2022-03, under
      any symbol (206 in-force sessions).
    - **DJT:** no 5m bars with volume from its listing to 2024-06-12
      (22 in-force sessions; as in ndm's extract).
    - **XLNX** after 2022-02-14 and **CLR** after 2022-11-22: taken
      over during the month. There are no trades after those dates,
      and daily bars are padding.
    - **2020-11-10:** 5m bars with no volume all day for about 20
      codes. EODHD's data for that day.
    - 13 single days elsewhere (one with no daily bar: LUMN 2023-04-06).
  - **Lookback:** EODHD's 5m starts on 2020-10-12, so the 2020-11
    month's lookback is 16 sessions, not 20.
- **5m against daily** (`price_check`, unadjusted, bars with volume):
  - **Open:** the first 5m open against the daily open. The median
    difference is 0.00%, and 2,321 sessions (3%) differ by more than
    0.5%. The daily open is the opening auction; the 5m bar is the
    first trades.
  - **High and low:** the median difference is 0.00%; 409 each differ
    by more than 0.5%. Mostly the 5m range sits inside the daily range,
    since the daily bar includes prints outside regular hours (352
    highs below, 311 lows above). These cluster on a few dates
    (2020-11-04, 2020-11-23) and names (RCL, AEO, TSLA).
  - **Close:** the last 5m close against the daily close. The median
    difference is 0.02%; 212 sessions differ by more than 0.5%, most
    of them half-days, where the daily close is the 13:00 print.
  - **ENVX:** 44 of the flags. See the caveat below.
- **Against orb's selection data** (`selection_check`): 71,923 sessions;
  232 closes differ by more than 0.5%. They're BBBY (188, above) and
  ENVX (44, below).
- **IG:** 98.7% of in-force (code, session) pairs have a row. The
  median `snapshot_age_days` by year (negative = the earliest file, from
  after the session):

  | Year | 2020 | 2021 | 2022 | 2023 | 2024 |
  |---|---|---|---|---|---|
  | Median age (days) | -411 | -188 | 164 | 1 | 56 |
  | Pairs with a row | 99.3% | 98.7% | 99.3% | 97.2% | 99.8% |

- **Hold-out:** passed (above).

## Caveats

- **ENVX's daily op/hi/lo/cl are 1.25 times the as-traded prices.**
  EODHD has rescaled them since the qgmi extract was fetched
  (2026-10-29), likely for a later corporate action. For example, on
  2024-09-03:
  - daily `cl` here is 10.78;
  - `ac`, the qgmi extract's `cl` and the last 5m close are all 8.63.

  `ac` and the 5m bars are right. Divide ENVX's daily op/hi/lo/cl by
  1.25, or use `ac`.
- **IG is a point-in-time file only where a day's file exists:**
  - 2022-01-17;
  - daily from 2023-03-06 to 2024-04-10;
  - after that, the 2024-04-10 file.

  So 2020-21 sessions use the 2022-01-17 file (negative age), and
  mid-2022 to early 2023 a file up to a year old. Rows are missing
  where:
  - **IG's own files lack the stock:** NVDA from 2023-05 to 2023-12-12;
    RIOT, ELF, ANF, ALB, VRT, SPOT and DASH in parts of 2023-09 to 2023-12-12;
  - **the stock was renamed between the session and the file used, and
    `ticker_aliases` doesn't hold the rename:** CREE/WOLF, COG/CTRA,
    ANTM/ELV, GPS/GAP;
  - **the stock wasn't listed by IG at all,** or had gone: APHA.

  IG's files carry no minimum deal size, commission or dealing fields.
  `ig_margins` keeps tier 1 only (`tier1_limit` in shares,
  `tier1_rate`). Tiers 2-4 are in the raw files if step 0b needs them.
- **5m volume is unreliable as a quantity** (eodhd2 `doc/LIMITATIONS.md`
  §7). Check `volume_ratio` for the day; use daily `vo` x `cl` for
  liquidity.
- **Bars with no volume** (`vo = 0`) are padding, with prices carried
  forward. 125,387 of them.
- **Unadjusted prices:** 5m and daily op/hi/lo/cl are as traded. A
  split inside a lookback or a month (`splits`, e.g. NVDA 2024-06-10,
  AMZN 2022-06-06) breaks ranges and volumes across it. Factors that
  aren't whole numbers are spin-offs or special dividends: GE, ADS, FLEX
  and ZIM.
- **Earnings dates come from EDGAR, not a calendar,** as for ndm.
  - 31 companies have no Item 2.02 8-Ks. Most are foreign issuers
    filing 6-K, 20-F or 40-F (APHA, FTCH, YNDX, CLS among them), so
    treat their flags as unknown, not zero.
  - Tickers were mapped by EDGAR's ticker search, or by name where
    EDGAR no longer lists them. 27 mappings were set by hand
    (`build_orb_extract.py`, `CIK_OVERRIDE`), each checked against the
    company's filing index. These are:
    - name matches that hit another company (ABC, BK, COUP, DISH);
    - later holding companies with no filings in the period (BLK, QDEL,
      XOM);
    - tickers EDGAR has dropped.
