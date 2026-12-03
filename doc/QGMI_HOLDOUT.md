# qgmi hold-out extract: schema and caveats

For the qgmi analysis project. Answers `qgmi/proposals/eodhd2-holdout.md`
(reply `eodhd2-holdout.reply.md`).
- **The file:** `qgmi_holdout_2026-12-03.db`, read-only.
- **The builder:** eodhd2's `scripts/build_qgmi_holdout.py`.
- **Provenance:** `extract_info` records the commit, each source file's
  path, size, sha1 and origin (a dated copy on OneDrive `mars/`), and the
  rules.

**This is the hold-out.** qgmi requested it after freezing its strategy
(tag `qgmi-frozen`), to run once. It holds the same tables as
`qgmi_insample_2026-10-29.db` (`QGMI_EXTRACT.md`), the replica's tables as
in `qgmi_otreplica_2026-11-30.db` (`QGMI_OTREPLICA.md`), and the
reused-symbol fix of `qgmi_reuse_2026-12-01.db` (`QGMI_REUSE.md`), applied
and marked. Everything is in one file, for the hold-out dates.

## Dates

- **Rebalances:** 24, the first session of every month from 2024-11-01 to
  2026-10-01. Every one has QGMI's picks and an Optionable Tickers
  snapshot, and none is missing. 2026-10-01 is the last date in
  `alphanume.db`: the Alphanume pull ended in 2026-10.
- **The replica** also covers 2026-11-02 and 2026-12-01 (26 dates). These
  have no picks or snapshot.
- **Bars:** each code from 400 days before its first hold-out date (never
  before 2023-09-28) to 2026-12-02. That is the open after the replica's
  last date. The last rebalance's exit is the open on 2026-11-03
  (`extract_info.last_month_exit`).
- **Nothing is dated before 2024-11-01** except bars and the IG files'
  own dates. Nothing is dated after 2026-12-02 except build metadata
  (`fetch_status.fetched_at`, `extract_info`).

## Tables

As in the in-sample extract unless stated.

| Table | Key | Contents |
|---|---|---|
| `qgmi_picks` | `date, rank` | 240 rows: 10 on each of the 24 rebalances, 50 codes. |
| `optionable` | `date, ticker` | 85,994 snapshot rows, 3,521 to 3,684 a date. |
| `daily` | `code, timestamp` | 3,066,981 bars, 4,248 codes, 2023-09-28 to 2026-12-02; 6,830 are padding (`vo = 0`). Two columns more than in-sample: `reuse_fix` (1 for a bar from an earlier holder's `_old` series: 8,410 bars, 18 codes) and `eodhd_symbol` (the EODHD series a fixed bar came from). |
| `daily_replaced` | `code, timestamp` | The 2,449 plain-symbol bars (5 codes) that fixed bars replaced. Put them back to run without the fix (below). |
| `fetch_status` | `code` | 4,248 fetches, all `ok`. `first_date`/`last_date` are the first and last bars with volume; 557 codes stop before 2026-12-02. |
| `bar_gaps` | `rebalance_date, code` | 295 member-dates with no usable bar (reasons below). |
| `market_cap` | `rebalance_date, ticker` | 84,280 rows, for 4,066 tickers: the latest on or before each date (one is 38 days old, the rest at most 10). 1,714 snapshot rows (2.0%) have none: 132 on the first date, falling to 31 on the last. |
| `ticker_classification`, `sector_etf_map` | | As in-sample. |
| `ig_margins` | `rebalance_date, code` | 80,148 rows on all 26 dates, from the latest IG file generated on or before the date, with `age_days` (below). |
| `ot_replica` | `date, ticker` | 17,761 rows, 898 tickers. Members: 14,721 rows, 735 codes (49 now on EODHD's delisted list). 960 member rows (46 codes) are ADRs, and 160 rows are via OCC effective dates. 18 tickers read as index options and are excluded. |
| `lists_in_force`, `replica_lists` | | The lists used on each date (30 in all): 26 Wayback captures, plus the daily capture's four files of 2026-11-30, which are the lists in force on 2026-12-01. |
| `overlap` | `date` | The replica against Optionable Tickers' `has_weeklies = 1`, on the 24 rebalances. |
| `universe_counts` | `date` | Per snapshot: tickers, `has_weeklies`, those with a bar, those with $50m notional. |
| `reuse_span`, `reuse_rebalance`, `ambiguous`, `jumps` | | The reused-symbol fix, as in `qgmi_reuse_2026-12-01.db`: 18 spans; 164 member-dates fixed; no ambiguous codes; 12 one-day moves over 2x inside the spans, listed and not changed. |
| `ticker_aliases` | `old_code, effective_date` | 36 rows: `sda.db`'s 33, plus 3 for this extract only (below). |
| `extract_info` | `key` | Build details. |

| `bar_gaps.reason` | rows | codes |
|---|---:|---:|
| `price_mismatch` | 130 | 21 |
| `after_last_bar` | 93 | 42 |
| `before_first_bar` | 47 | 5 |
| `zero_volume` | 22 | 11 |
| `missing_day` | 3 | 1 |

9 of the 295 are on the two replica-only dates.

## The reused-symbol fix: with or without

`daily` has the fix applied. The rule is `QGMI_REUSE.md`'s, over the
hold-out dates. An `_old` segment replaces the plain symbol's bars where
it trades on a hold-out date and the plain bar is missing or more than 1%
away.
- **Evidence:** on the 132 fixed member-dates with a recent Alphanume
  market cap, the fixed close fits the implied price every time (on 6,
  the plain close fits too). The build stops if only the plain close
  fits.
- **Scope:** none of QGMI's picks is affected. 57 of the 164 fixed
  member-dates are stocks with weeklies or replica members.
- **To run without the fix:** delete the rows with `reuse_fix = 1` and
  insert `daily_replaced`. That gives exactly the plain-symbol bars, as
  the in-sample extract was built.

## Renamed stocks with their whole history moved

EODHD moves a renamed company's whole history to its new symbol. Three
symbols in this extract get nothing useful from the old symbol:
- one returns 404;
- one is now another security;
- one has a year without trades, and its `_old` series turns into another
  security's prices.

Each is resolved by an alias for this extract only (`ticker_aliases`,
`effective_date` 2023-09-28, the fetch start). The `reason` column gives
the real rename date and the company's own 8-K. These codes take no
`_old` fix: their whole window comes from the new symbol. Their bars are
continuous across the rename, and the closes match Alphanume's implied
prices.

## The replica

The 2026-11-30 rule, unchanged: any weeklys list in force, each family's
newest before the date and at most 120 days old (the freshest always
counts), or via a later OCC list's effective date; EODHD common stock;
not an index option; ADRs kept with `adr = 1`.
- **Lists:** Wayback captures to 2026-11, and the daily capture's lists
  for 2026-12-01.
- **Names from the in-sample archive:** an index option's name decides
  `index_option` from whichever list names it. Some later lists give
  only the symbol, so the in-sample archive's names (captures to
  2024-09) are read too. Without them, one index matched a delisted
  stock's symbol in EODHD's list and passed as common stock.
- **Overlap with Optionable Tickers:** median Jaccard over the 24
  rebalances.

  | | all members | without ADRs |
  |---|---:|---:|
  | raw | 0.878 | 0.929 |
  | after $50m | 0.926 | 0.982 |

  Raw Jaccard runs from 0.831 to 0.908. The freshest list in force is 2
  to 115 days old.

## IG

IG keeps no past versions. The files on hand nearest these dates are:

| file generated | rows |
|---|---:|
| 2024-04-10 | 40,602 |
| 2025-10-06 | 38,554 |
| 2026-11-02 | 502 |
| 2026-12-01 | 490 |

By age: 992 rows are at most 7 days old, 3,342 are 8-31 days, 55,896 are
32-365 days, and 19,918 are older, up to 539 days. Of 88,097 member-dates
(snapshot, picks and replica members), 7,949 have no IG row.

## Caveats

- **Missing in EODHD:** two stocks have long stretches with no bars at
  EODHD under any symbol (about a year from 2023-12 for one, about four
  months from 2025-11 for the other). Those stretches are padding: 5
  rebalance dates show as `zero_volume` in `bar_gaps`, and the rest of
  the gap shortens their lookback.
- **`price_mismatch`** (21 codes) is listed, not fixed: a close outside
  0.67-1.5x the implied price. Possible causes are reuse with no `_old`
  series, or a share count that lags a split.
- **Today's classification:** EODHD's types and lists were fetched for
  this build. So were OCC's current names, which feed the ADR test.
- **5m volume:** not in this extract.
