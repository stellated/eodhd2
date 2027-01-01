# sf1 extracts

For sf1's request `proposals/eodhd2-sf1.md` (2026-12-30). Built by
`scripts/build_sf1_extract.py` from a work db (`~/data/sf1.db`). Part 2
(`sf1_insample_2026-12-31.db`) holds everything in part 1 as well. In-sample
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

## Part 2: `sf1_insample_2026-12-31.db` (items 1-4, 6-9)

**Superseded by `sf1_insample_2027-01-02.db`** (below): the pool's dollar
volume was wrong for codes whose volume EODHD doesn't adjust for splits.
Everything else here applies to both files unless the rebuilt section says
otherwise.

Built from commit 214f090. Bars cover every pool and member code, plus Farmer's
20 and SPY/QQQ/RSP: 4,016 codes and 12,082,961 bars. Part 1's columns and notes
apply unchanged. Item 5 (market cap) isn't on our plan.

| Table | Contents |
|---|---|
| `daily` | bars, as in part 1, for every code in the file, 2006-01-03..2025-06-30 |
| `splits` | in-sample splits for those codes (3,723 rows) |
| `pool` | item 4: `month_end, rank, code, median_dv, traded`. 232 month ends, 1,000 each |
| `pool_duplicates` | codes set aside because their series is identical to a ranked code's (`same_as`) that month |
| `pool_excluded` | 'Common Stock' codes that aren't stocks (warrants, units, rights, preferred lines), with the months they'd have been candidates |
| `membership` | item 2: `idx, member_id, code, from_date, to_date` (both inclusive), `sessions, basis, reliable` |
| `membership_spans` | each in-sample span as Wikipedia gives it (`ticker_now, name_now, article, added_as, ...`), with `sessions`, `mapped` and `codes` |
| `membership_coverage` | each index's `reliable_from` (spx 2011-01-01; ndx 2007-01-01, unchecked) |
| `bar_gaps` | item 9: runs of sessions without a bar, `source` (`spx`, `ndx`, `pool`), `member_id` or `code`, `from_date, to_date, sessions, reason` |
| `ig` | item 8: IG rows for codes in the file, from snapshots generated and downloaded by 2025-06-30 |
| `securities` | part 1's columns, plus `roles` (`farmer, benchmark, pool, spx, ndx`) and `adr` (the name says ADR, ADS or depositary) |
| `checks`, `extract_info` | as in part 1; `extract_info` also records the pool rule and the three source dbs with their sha1s |

### The pool (item 4)

At each month end from 2006-03-31 (the first with 60 in-sample sessions), the
top 1,000 by **median real dollar volume** over the last 60 sessions, with a
session without a bar counted as zero.
- **Real dollar volume** is `cl` x `vo` / the product of the split ratios dated
  after the bar: price and shares as traded. EODHD's `vo` is split-adjusted
  (part 1). The splits are EODHD's, fetched to the build date, so splits after
  2025-06-30 are applied but aren't in `splits`: `median_dv` is the figure to
  use, not a recomputation from the file.
- **Sessions** are SPY's bar dates (4,903).
- **Which codes:** every EODHD Common Stock in its current and delisted US
  lists, whatever its last exchange: 44,502 codes with in-sample bars. EODHD
  types some warrants, units, rights and preferred lines as Common Stock
  (WFC-WS, BAC-WS-A, LHC-UN, SHA), some carrying the stock's own bars. A ticker
  with a dash is kept only with a class letter A-H (BRK-B, BF-B, RDS-A), and
  names saying warrant, rights, units each, preferred (not as the first word)
  or when issued are out. 58 codes, in `pool_excluded`.
- **One company under two codes** (identical median, traded count and window
  sum): ranked once. The current listing is kept over a delisted one, a plain
  code over an `_old` one. 5,333 rows, 146 codes, mostly renames EODHD serves
  under both codes (CTL/LUMN, GPS/GAP, BK/BNY, PX_old/LIN).

Result: 3,993 codes rank at some point.
- **Delisted today:** 2,269 codes (576 of March 2006's 1,000, 49 of June
  2025's).
- **OTC or Pink last exchange:** 798, and 28 more where EODHD gives only "US".
- **ADR-named:** 105.
- **Rank 1,000's median dollar volume:** $33.2m in 2006-03 and $70.8m in
  2025-06; the lowest is $28.5m.
- **Overlap with the S&P 500:** from 2011, 426-501 of the mapped members are in
  the pool on each month end (470, 93.5%, on average). Duplicates count as the
  same company.

`bar_gaps` lists 766 pool rows whose code has no bar in the last 5 sessions to
the month end. Each is a stock that stopped trading inside the window but still
traded on more than half of its 60 sessions.

### Membership mapped to EODHD codes (item 2)

From `index_membership_2026-12-28.db` (unchanged since part 1). Each session of
an in-sample span goes to an EODHD code that has a bar that session and whose
name matches the span's. A session without a bar between two of one code's
bars stays with that code.
1. **The span's own tickers first:** today's, as added and as removed. A class
   dot becomes EODHD's dash, and the ticker's `_old` series and EODHD's numbered
   forms (GAS1, LIFE2) count too. The name check is loose here (a shared word,
   a shared start, initials: IBM).
2. **Then other codes, only for runs of more than 10 unmapped sessions.** These
   are the other tickers of the span's Wikipedia article, matched against the
   span's own names (not the article title, which can redirect to an acquirer),
   and codes whose whole name matches (Gap = The Gap, Inc.). So a code never
   fills the few days between a delisting and the index removal.
3. **35 spans checked by hand** (`MAP_OVERRIDE` in the builder, `basis` =
   `hand-checked`). Renames the names can't show (TSYS = TSS, Aimco = AIV,
   Mylan's bars under a code EODHD names Viatris). Reused tickers (Monster
   Worldwide traded as MNST until 2008). The line MeadWestvaco -> WestRock ->
   Smurfit WestRock, which has no change-table rows. And 21st Century Fox's and
   Fox's class A for the Nasdaq-100's FOXA.

| | spx | ndx |
|---|---|---|
| In-sample spans | 839 | 291 |
| Fully mapped | 770 | 285 |
| Span-sessions mapped | 99.58% | 99.56% |
| Spans on a code delisted today | 249 | 95 |
| Spans using an `_old` series | 59 | 15 |
| Distinct codes | 823 | 253 |

`reliable` is 0 before each index's `reliable_from`, and segments are split
there. Before 2011 the S&P 500 spans are wrong in places (members removed before
2007 can be missing, and members added then start too early). That's also why
some spans start before their stock listed (Philip Morris before 2008-03,
CareFusion before 2009-08). Those sessions are in `bar_gaps` as "before the
member's first EODHD bar".

**Not mapped** (in `bar_gaps`):
- Sara Lee to 2012-06, Marshall & Ilsley, Ambac to 2008-06 and Countrywide: EODHD
  has no series for them.
- Schering-Plough after 2008-01-08: its series stops early.
- The Nasdaq-100's Liberty Media span, 1,400 sessions across its tracking stocks.

**Thin series** (a `checks` row):
- **AYE** (Allegheny Energy): 1,247 of its 1,296 bars have no volume, so it never
  ranks in the pool.
- **GR** (Goodrich, 2009-2012): 81 bars, almost all without volume.
- **RX** (IMS Health): 412 bars over 1,044 sessions.
- **CBE, CPWR_old, HNZ, SLR:** a few days without volume or bars.

### `bar_gaps` (item 9)

| Source | Reason | Rows | Sessions |
|---|---|---|---|
| spx | no EODHD series found for the member | 4 | 4,259 |
| spx | before the member's first EODHD bar | 14 | 5,426 |
| spx | after the member's last EODHD bar | 54 | 558 |
| spx | no bar for more than 5 sessions (inside a mapped run) | 36 | 1,261 |
| ndx | no EODHD series found for these sessions | 1 | 1,400 |
| ndx | before the member's first EODHD bar | 2 | 766 |
| ndx | after the member's last EODHD bar | 3 | 7 |
| pool | no bar in the last 5 sessions to the month end | 766 | 11,835 |

"After the last bar" is mostly a stock delisted a day or a few days before its
removal took effect.

### IG (item 8)

632,636 rows for 2,050 codes from 369 snapshots: 2022-01-17, then 2023-03-06 to
2024-05-01. The last one is IG's file generated 2024-04-10. Nothing between
2024-05 and 2025-06, and nothing before 2022. Rows are `ig_margins_resolved`'s:
- **By code:** a row matches by code. An `_old` code doesn't match, because IG
  lists the symbol.
- **By alias:** a row found through a pure-rename alias carries `ig_code` (IG's
  symbol) and `renamed_on`. Four codes: AGNT (eXp, 2026-05-08), VSXY (Victoria's
  Secret, 2026-06-02), HAPN (LendingClub) and FIRY (Skillz), both 2026-06-22.
  These dates are metadata.
- **Not merger aliases:** these would give another company's row (American
  Woodmark's for MasterBrand), so they're left out.

### Acceptance checks (all pass; in `checks`)

- **No hold-out dates:** every date column of every table is within
  2006-01-03..2025-06-30. Later dates appear only as metadata:
  - `extract_info`: build and fetch times, 2026-12-28..2026-12-31;
  - `ig.renamed_on`: 2026-05-08, 2026-06-02, 2026-06-22.

  No text column holds an API token.
- **Farmer's 20, splits, trading days:** as part 1.
- **Members per month** (first session of each month):
  - spx: 500-505 from 2011;
  - ndx: 100-107 from 2007.

  Every member on every such date has a bar within 5 sessions, or a `bar_gaps`
  row. On 5 spx member-dates the bar is a day or two away (CBE 2006, GR 2009).
- **Pool:** 1,000 codes at each of the 232 month ends. Delisted codes and the
  S&P 500 overlap are as above.
- **IG:** the latest snapshot is 2024-05-01 (generated 2024-04-10).

### Caveats (part 2)

- **Codes are EODHD's today.** A renamed company's history is often under its
  new code (ACE's under CB, DowDuPont's under DD), and one series can sit under
  two or three codes: the old IAC's under IAC, PPLI and MTCH. `pool_duplicates`
  catches this for the pool.
- **Missing volume keeps a stock out of the pool** (AYE). Such series are rare
  among large stocks, but the pool can't see them.
- **Bars cover each code's whole in-sample life,** not just its membership plus
  60 sessions (item 3), and not just the months it ranks.

## Part 2 rebuilt: `sf1_insample_2027-01-02.db` (sf1's follow-up of 2027-01-02)

Built from commit cc64783. Same tables, rules and sources as part 2, except
the pool's dollar volume and what follows from it: `pool`, `pool_duplicates`,
the pool rows of `bar_gaps`, and which codes have bars (3,663 codes,
11,308,856 bars, 2,250 in-sample splits). Membership and IG are unchanged; IG
has 656,651 rows for 2,065 codes because the set of codes in the file changed.

### What was wrong

Part 2 divided `cl` x `vo` by every later split, assuming EODHD adjusts `vo`
for all of them. For many reverse splits it doesn't: `vo` before the split is
shares as traded. SONG's 2012 volume is unadjusted for its three later
reverse splits (2016, 2024, 2025; product about 1.6e-13), so its dollar volume came out at $36
quadrillion a day. E*TRADE's 1-for-10 (2010), Sun's 1-for-4 (2007) and Rite
Aid's 1-for-20 (2019) are the same. Forward splits are adjusted (AAPL, NVDA,
BRK-B checked).

### Which splits are divided out (`split_volume`)

Across a split `cl` steps by 1/ratio whatever `vo` does. So the median
`cl` x `vo` of the 20 traded bars on each side keeps its level if `vo` is as
traded, and steps by 1/ratio if `vo` is adjusted. `step` = log(after/before) /
log(1/ratio): about 0 as traded, about 1 adjusted. Trading moves that median
by tens of percent, and by more at the events that come with splits (BRK-B's
50:1, with its S&P inclusion, tests 0.43 though its `vo` is adjusted). So:

| Split | Rule | In-sample rows |
|---|---|---|
| forward | divided out | 1,227 |
| reverse under 4:1 | divided out, untested | 134 (+1 dropped) |
| reverse 4:1 or more, `step` >= 0.5 | divided out | 482 (+18 dropped) |
| reverse 4:1 or more, `step` < 0.5 | not divided out | 286 |
| reverse 4:1 or more, under 10 traded bars on a side | divided out | 97 (+4 dropped) |
| ratio 1 | no effect | 1 |

**Dropped:** a reverse split isn't divided out if that puts the code above
the largest S&P 500 member's median dollar volume in a month, unless the code
is itself an S&P 500 or Nasdaq-100 member then. 23 in-sample rows, with
`basis` ending "dropped: above the ceiling".

Splits after 2025-06-30 follow the same rules (reverse ones as untestable),
but aren't listed: their dates are hold-out. `median_dv` remains the figure to
use, not a recomputation from the file.

### Series EODHD prices wrongly

Some series are wrong whatever their splits. Examples are prices at EODHD's
1,000,000 cap, a Colombian stock in pesos (CELSIA), and a dead company's code
carrying junk prices years later (Longs Drug 2015-2022, Vintage Petroleum
2018-2022). Two things handle this:
- **`pool_implausible`:** a code-month still above the largest S&P 500
  member's figure, not being an index member, is set aside. 632 rows, 29
  codes.
- **Flags in `securities`:**
  - `ac_capped`: bars whose `ac` is EODHD's 999999.9999, an adjustment that
    overflowed. 59 codes, all in the pool.
  - `price_jumps`: one-day close moves of 10x or more either way that no
    split on that date explains. 398 codes, 397 of them in the pool, with
    9,967 pool rows. Most are junk or price-scale changes, but some are real
    (Macquarie's 2021 distribution, Chemtura's exit from bankruptcy) or
    splits EODHD didn't record.

  Neither flag removes a code from the pool: that's sf1's choice.

Milder junk still ranks. April 2012's top five are AAPL, NGHT_old, CMPC
(CompuCom, gone since 2004), TNT and CNG; only CMPC has no `price_jumps`
flag.

### Result

- **Pool:** 3,646 codes rank at some point; 29,341 of the 232,000 pool rows
  differ from part 2's pool.
- **Delisted today:** 1,915 codes (524 of March 2006's 1,000, 47 of June
  2025's).
- **Exchanges:** 337 OTC or Pink (part 2: 798), and 30 where EODHD gives only
  "US".
- **ADR-named:** 112.
- **Rank 1,000's median dollar volume:** $23.2m in 2006-03 and $70.4m in
  2025-06; the lowest is $21.9m.
- **Overlap with the S&P 500 from 2011:** 460-501 mapped members in the pool
  each month end, 485 (97%) on average (part 2: 470, 93.5%).
- **Duplicates and exclusions:** 4,507 duplicate rows (116 codes), and 61
  codes in `pool_excluded`.
- **`bar_gaps`:** 777 pool rows, 12,577 sessions.

### Acceptance checks

All of eodhd2's checks pass, including three new ones:
- no pool `median_dv` above the largest S&P 500 member's, except index members
  (0 rows);
- AAPL in the top 5 in April 2012 (rank 1);
- the 20 largest ratios to the largest S&P 500 member, listed for eyeballing.

sf1's `check_extract.py` passes everything except its new S&P 500 check. That
fails on 6 rows, all index members and genuine: TSLA 2020-07 to 2020-11 (up
to 1.61x Apple; in the Nasdaq-100, joined the S&P 500 in December 2020) and
GOOGL 2006-06 (Google's own class A, 1.02x the S&P 500 member code).
