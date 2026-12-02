# qgmi reused-symbol fix: schema and use

For the qgmi analysis project. An add-on to `qgmi_insample_2026-10-29.db`
and `qgmi_otreplica_2026-11-30.db`, not a replacement for either. The
file is `qgmi_reuse_2026-12-01.db`, read-only, built by eodhd2's
`scripts/build_qgmi_reuse.py`. `extract_info` records the commit, the
four source files with their sha1 and origin, and the cut-offs.

## The problem

EODHD gives a symbol to whichever security holds it today, and moves an
earlier holder's history to `<symbol>_old`, `_old1`, `_old2`... The bars
in qgmi's extracts were fetched under the plain symbol. So where a symbol
has been reused since 2019, those bars are another company's, or there
are none:

- **FB:** EODHD's FB is now another security, listed after the
  in-sample period. Facebook is `FB_old`, so the in-sample extract has no
  FB bars at all for 2019-01 to 2022-06.
- **GOLD:** EODHD's GOLD is now another company, and its history is what
  the extract holds. Barrick, GOLD throughout the period, is `GOLD_old`.
- **B:** the extract's B is a later holder of the symbol. In 2019-2024 B
  was Barnes Group, which is `B_old`.
- **SPWR, PARA, WOLF** (found by the ndm build): SunPower, Paramount and
  Wolfspeed are `SPWR_old`, `PARA_old2` and `WOLF_old2`.
- **AZN** (the replica keeps ADRs): EODHD's AZN is now a barely traded
  listing; AstraZeneca's ADR is `AZN_old`.

The in-sample extract's `bar_gaps` already flagged some of these
(`before_first_bar`, `price_mismatch`), but it couldn't supply the right
bars.

## How the right series was found

- **Candidates:** every ticker in the two extracts whose symbol has an
  `_old` series in EODHD's symbol lists (fetched 2026-11-30). That's 719
  universe tickers; 396 of their `_old` series have data in 2017-11 to
  2024-11.
- **Segments:** each `_old` series, from 400 days before the ticker's
  first in-sample date to 2024-11-04, is split into runs of trading days.
  A run breaks at more than 10 sessions without volume (EODHD's old
  series sometimes go quiet while another security holds the symbol), or
  at a jump of more than 10x from a close under $1 (a pre-listing shell's
  prices before the listing).
- **Used:** a segment is used if, on one of the ticker's in-sample dates,
  it trades and the extract's bar is missing or another security (a close
  more than 1% away). The in-sample dates are snapshot dates, pick dates
  and replica member dates, 2019-01-02 to 2024-10-01. A segment that
  differs only in the lookback isn't used. For new listings (WISH, GB,
  LDI) it holds a shell's prices, which would fake a year of momentum.
- **Evidence:** on every in-sample date with an Alphanume market cap at
  most 10 days old, both closes are compared with the implied price
  (`market_cap / shares_outstanding`, within 0.67-1.5x).
  - There are 1,973 such dates where a fix applies. The `_old` close
    fits on all of them; the extract's close also fits on 129.
  - On none does only the extract's close fit. The build stops if one
    does.
  - The other 2,476 fixed dates have no recent market cap (FB, GOLD and
    WW among them). For those, the symbol history is the evidence.

## Tables

| Table | Key | Contents |
|---|---|---|
| `daily` | `code, timestamp` | The replacement bars: 143,052 rows, 178 codes, 2017-11-28 to 2024-11-04. Same columns as the extracts' `daily` (`date`, `op hi lo cl` as traded, `ac` adjusted, `vo`; `vo = 0` rows are padding), plus `eodhd_symbol`, the EODHD symbol the bars came from. `code` is the extract's code (`FB.US`). |
| `reuse_span` | `code, replace_from` | 181 segments: `eodhd_symbol`, `eodhd_name` (EODHD's name for it), `replace_from` and `replace_to` (first and last day with volume), days with volume, days on which the extract's bar is missing or differs, and the in-sample dates inside (`rebalances`; `weekly_rebalances` = with weeklies or in the replica; `picks`). Three codes have two segments: CNR, HLTH and OSG. |
| `reuse_rebalance` | `code, date` | Every in-sample date inside a span (4,553): `in_snapshot`, `in_replica`, `has_weeklies`, `is_pick`, `extract_cl`, `corrected_cl`, `status` (below), `implied_price`, `implied_date`, `implied_check` (`corrected`, `both`, or NULL with no recent market cap). |
| `ambiguous` | `code` | 5 symbols with two `_old` series trading on the same days, so the right one can't be told by date. Not fixed: ATC, GIX, NHIC, RAM, VIA. |
| `jumps` | `code, date` | 89 one-day moves of more than 2x in `ac` inside the spans, across 48 codes: bankruptcies (HTZ, GPOR), reverse splits EODHD didn't adjust, or two securities in one series. Listed, not changed. |
| `extract_info` | `key` | Build details. |

`reuse_rebalance.status`:

| status | rows | codes | meaning |
|---|---|---|---|
| `missing` | 3,715 | 154 | The extract has no bar with volume that day; the `_old` series has one. |
| `differs` | 734 | 34 | The extract's close is more than 1% from the `_old` close: another security. |
| `same` | 92 | 8 | Both agree that day; the span is still the `_old` series'. |
| `no_bar` | 12 | 5 | Inside a span, but the `_old` series didn't trade that day (padding). |

## How to use it

For each `reuse_span` row, replace the extract's `daily` rows for `code`
dated `replace_from` to `replace_to` with this file's `daily` rows for
the same code and dates. Outside the spans the extract's bars stand: after
the old holder's last day, the symbol is the new holder's.

```sql
ATTACH 'qgmi_reuse_2026-12-01.db' AS fix;
DELETE FROM daily WHERE EXISTS (
  SELECT 1 FROM fix.reuse_span s
  WHERE s.code = daily.code AND daily.date BETWEEN s.replace_from AND s.replace_to);
INSERT INTO daily SELECT code, timestamp, datetime, date, op, hi, lo, cl, ac, vo
  FROM fix.daily;
```

That edits a copy, never the delivered file. The same goes for the
replica's `daily` (AZN, ABX).

## What changes for qgmi

- **Universe:** 608 snapshot dates with weeklies (37 tickers) and 614
  replica member dates (25 tickers) get a bar that was missing or wrong.
  - With the corrected bars, 382 of those ticker-dates (20 tickers) trade
    at least $50m a day: GOLD 69, BBBY 45, FB 42, AZN 41, LB 32, PARA
    32, SPWR 30, AMTD 22, WOLF 13, GRUB 12, WW 11, APC 8, HTZ 6, S 5,
    SI 4, WTW 4, ABX 3, MNK, SATS and SES 1 each.
  - Every in-sample month has at least one.
  - These stocks were left out of the ranking, or ranked on another
    company's prices.
- **QGMI's own picks:** only SPWR (2019-10-01, 2021-03-01, 2021-05-03).
  The first two had no bars; the third had another company's.
- **Lookback:** a corrected ticker's 12-month momentum changes even on
  dates where the extract's own bar looked fine.

## Not covered

- **Reuse without an `_old` series.** Where the old holder was renamed,
  EODHD keeps its history under the new symbol, not an `_old` one, so this
  scan can't see it. The in-sample extract's varying `price_mismatch`
  tickers include such cases (FI, COHR, IR, RBC, XPO, AXON, CTRA, CZR,
  SAFE). Finding the right series for them is alias research, one ticker
  at a time.
- **The 5 `ambiguous` symbols** (above).
- **Names:** `eodhd_name` is EODHD's name for the `_old` series. For
  MNK it reads "Muniholdings New York Insured Fund III", but the prices
  are Mallinckrodt's ($16.59 on 2019-01-02).
- **`ac`** is adjusted as of this fetch (2026-12-02 UTC), not 2026-10-29.
  Returns within a series are unaffected; see the extract's caveat.
