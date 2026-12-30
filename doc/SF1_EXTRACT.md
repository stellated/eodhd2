# sf1 extracts

For sf1's request `proposals/eodhd2-sf1.md` (2026-12-30). Built by
`scripts/build_sf1_extract.py` from a work db (`~/data/sf1.db`). In-sample
only: every bar, split and rank is dated 2006-01-01 to 2025-06-30, and bars
were fetched with exactly that range, so no hold-out bar was ever downloaded.

## Part 1: `sf1_start_2026-12-30.db` (items 1, 6, 7)

Farmer's 20 stocks and SPY, QQQ, RSP. 23 codes, 109,380 bars.

| Table | Contents |
|---|---|
| `daily` | `code, date, op, hi, lo, cl, ac, vo`, as EODHD serves them (no padded rows) |
| `splits` | EODHD's splits for these codes, in-sample: `code, date, ratio` (new shares per old; 17 rows) |
| `securities` | per code: `ticker, name, exchange, type, isin, listing` (EODHD's current or delisted list), `role` (`farmer`, `benchmark`), `first_date, last_date, bars`, `delisted`, `delisting_date` (NULL: EODHD doesn't give one) |
| `checks` | the acceptance checks below, with results |
| `extract_info` | build commit, fetch times, work db hash |

**Columns:** `op/hi/lo/cl` are prices as traded. `ac` is adjusted for splits
and dividends, so returns come from `ac`. **`vo` is adjusted for splits**, not
shares as traded: AAPL's 2006-01-03 `vo` is 807,234,400, about 28 times the
shares that traded (its 2014 and 2020 splits, 7 x 4). Shares as traded are
`vo` divided by the product of the `splits` ratios after the date. EODHD
adjusts `vo` and `ac` for every split and dividend up to the fetch date
(2026-12-30), including any after 2025-06-30. That changes the scale of
`ac` and `vo`, not returns computed from `ac`.

**Series notes:**
- **GOOGL** is class A throughout. Before 2014-04-03 it's the series that
  traded as GOOG (2014-04-02 close 1,135.10). `cl` halves on 2014-04-03,
  when the class C shares were issued (EODHD's `splits` row 1033/517, about
  2:1), and `ac` is continuous.
- **META** is one series from 2012-05-18 under `META`. EODHD keeps
  Facebook's history there. `FB` is now another security.
- **Listing dates:** V 2008-03-19, MA 2006-05-25, TSLA 2010-06-29, META
  2012-05-18. Everything else starts 2006-01-03.
- **MRK 2021-06-03** (1048/1000) is the Organon spin-off, which EODHD
  records as a split.

## Acceptance checks (all pass; in the `checks` table)

- **No hold-out dates:** `daily` 2006-01-03..2025-06-30, `splits`
  2006-04-07..2024-06-10. Dates after 2025-06-30 appear only in
  `extract_info` metadata: `built_at`, `bars_fetched`, `lists_fetched_at`
  and `work_db_mtime` (all 2026-12-30).
- **Coverage:** every code runs to 2025-06-30 from 2006-01-03 or its listing
  date, with no session missing against AAPL's 4,903 sessions.
- **Splits show in `cl`, not `ac`:**

| Code | Date | `cl` jump | `ac` jump |
|---|---|---|---|
| AAPL | 2020-08-31, 4:1 | 3.87x | 0.967x |
| NVDA | 2024-06-10, 10:1 | 9.93x | 0.993x |
| TSLA | 2022-08-25, 3:1 | 3.01x | 1.003x |
| AMZN | 2022-06-06, 20:1 | 19.61x | 0.980x |
| GOOGL | 2022-07-18, 20:1 | 20.50x | 1.025x |

  (The `ac` jump is the day's return.)
- **Trading days:** AAPL has 3,297 bars from 2012-05-18 to 2025-06-30. The
  3,175th is **2024-12-31**.

## Caveats

- **No market cap or shares outstanding:** our EODHD plan refuses the
  historical market cap feed and fundamentals (HTTP 403, checked 2026-12-30).
- **No delisting dates or reasons:** EODHD's delisted list gives code, name,
  last exchange and ISIN only. The last bar is the only sign of a delisting.
