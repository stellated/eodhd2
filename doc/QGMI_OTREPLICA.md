# qgmi optionable-replica extract: schema and caveats

For the qgmi analysis project. Answers its request
`qgmi/proposals/eodhd2-ot-replica.md`. The file is
`qgmi_otreplica_2026-11-29.db`, read-only, built by eodhd2's
`scripts/build_qgmi_otreplica.py`. `extract_info` records the build:
commit, the four source files with their sha1, and the rule. It's a small
add-on to `qgmi_insample_2026-10-29.db`, not a rebuild: join the two on
`code` and `date`.

## What the replica is

Point-in-time for every one of the 70 rebalance dates (2019-01-02 to
2024-10-01). On each date the replica is **the stocks on Cboe's list of
available weekly options in force on that date**, filtered to common
stock:

- **The list in force** is the newest archived copy of Cboe's own weeklys
  list dated strictly before the rebalance date. eodhd2's daily capture
  only starts 2026-11-26, so the history comes from the Internet Archive's
  Wayback Machine, which holds 68 full copies from 2018-06 to 2024-09
  (36 are used). The URL of each one used is in `replica_lists`.
- **Its date** is the list's own "As Of" date where it states one (the
  2019-2020 page), otherwise the capture date. Either way the list was
  public by then.
- **How old it is** varies (`list_age_days`): median 31 days, 35 dates at
  31 days or less, 11 dates over 90 days (the longest 190 days, for
  2024-04-01). Those 11 are 2021-11-01, 2022-05-02, 2022-06-01,
  2023-07-03, 2023-08-01, 2023-09-01, 2024-01-02, 2024-02-01, 2024-03-01,
  2024-04-01 and 2024-09-03. Overlap with Optionable Tickers falls as
  the list ages (below), so testing the fresh dates separately is
  worthwhile.
- **Membership** (`member = 1`): EODHD types the symbol as Common Stock,
  it isn't an ADR by name, and it isn't an index option. This is the same
  rule as the daily capture (`scripts/get_optionable.py`) restricted to
  weekly options, so it's what live use would run. Fields used:
  - `eodhd_type`, from EODHD's current and delisted US symbol lists
    (fetched 2026-11-29), so a stock delisted since is kept (182 of
    the 828 member codes are on the delisted list). The classification
    itself is today's. Where EODHD's current symbol is now another
    security (EODHD's FB is no longer Facebook), the list's own name decides, and
    `eodhd_type` is `Common Stock (list)` (6 tickers);
  - `adr`, from the ticker's names on any archived list, EODHD's name and
    OCC's current name, counted only where the name is the same issuer's
    (61 tickers);
  - `index_option`: the name reads as an index (SPX, RUT, OEX...;
    15 tickers);
  - no exchange filter: EODHD's exchange is today's, and a stock that has
    since moved OTC (SRNE) was exchange-listed at the time.
- **`has_weeklies`** is 1 on every row: being on the list is the replica's
  weekly-options flag. There is no `avg_days_between` (the lists don't
  give expiries per stock).

## Tables

| Table | Key | Contents |
|---|---|---|
| `ot_replica` | `date, ticker` | Every ticker on the list in force on each rebalance date (42,438 rows, 1,048 tickers): `code` (EODHD form, as in the in-sample extract), `has_weeklies`, `member`, `list_source`, `list_capture` (Wayback timestamp), `list_date`, `list_age_days`, `list_name` (the list's own name for it), `eodhd_listing` (`current`/`delisted`/NULL if EODHD lists neither), `eodhd_type`, `reused_symbol`, `adr`, `index_option`. Members: 32,756 rows, 828 codes. |
| `replica_lists` | `list_source, list_capture` | The 36 lists used: Wayback URL, `list_date`, `as_of`, `n_tickers`. |
| `daily` | `code, timestamp` | EODHD daily bars (the in-sample extract's contract) for the 16 member codes not in the in-sample extract, from 400 days before each one's first replica date to 2024-11-04 (8,939 rows). |
| `fetch_status` | `code` | Those codes' fetches (17: 16 ok; PCLN has no data under that symbol, since EODHD keeps Priceline's history under BKNG). |
| `bar_gaps` | `rebalance_date, code` | Every member with no usable bar on a rebalance date, whether its bars are in this file or the in-sample one (710 rows); reasons as in the in-sample extract. 98% of member-dates have a bar. Dates after the in-sample period are written as "after the in-sample period". |
| `ig_margins` | `rebalance_date, code` | IG's row for every member on every rebalance date where an IG file exists (15,694 rows, 33 dates), chosen as in the in-sample extract. |
| `overlap` | `date` | The acceptance check: Optionable Tickers `has_weeklies = 1` against replica members, raw and after the $50m notional filter ((high + low + close) / 3 x volume on the date). |
| `extract_info` | `key` | Build details. |

| `bar_gaps.reason` | rows | codes |
|---|---:|---:|
| `before_first_bar` | 432 | 26 |
| `after_last_bar` | 218 | 67 |
| `zero_volume` | 47 | 9 |
| `no_bars` | 13 | 1 |

## Overlap with Optionable Tickers

Jaccard share of OT's weekly-options stocks and the replica's members,
median over the 70 dates (full table in `overlap`):

| list age | dates | raw | after $50m |
|---|---:|---:|---:|
| all | 70 | 0.912 | 0.968 |
| 31 days or less | 35 | 0.935 | 0.984 |
| 32-90 days | 24 | 0.906 | 0.965 |
| over 90 days | 11 | 0.777 | 0.925 |

Lowest: 0.739 raw, 0.888 after $50m.

**Why they differ.** Of the 34,015 OT weekly-options stock-dates, 31,598
are replica members. The rest:
- **2,260 aren't on Cboe's list at all.** Cboe's list seems to cover
  weekly options listed on Cboe, not on every exchange. ORCL, SO and
  DELL are in OT's weeklies but missing from the 2018-12 list, and many
  others are recent listings on a stale list.
- **101 are ADRs** that OT keeps (MT on every date).
- **56 have no EODHD listing** (DWAC, WISH).

The replica's own extras are mostly:
- **ADRs whose names never said ADR** on a list (YY, CTRP, NQ, LK, VNET:
  2018-2020 names were plain);
- **renamed or merged symbols** (PCLN, DWDP, UTX, AGN);
- **a few stocks OT omits** (KKR, CHK, THC).

## Caveats

- **Not identical to OT by construction.** Alphanume doesn't publish its
  method, and Cboe's list misses some exchanges' weeklies.
- **Stale lists**: on the 11 dates above, stocks that gained weeklies
  since the list are missing and those that lost them are still in.
- **Today's classification**: EODHD's types and OCC's names are as of
  2026-11. A stock's type rarely changes, but a reused symbol can mislead;
  `reused_symbol` and `bar_gaps` (`before_first_bar`) mark the cases
  found.
- **Survivorship**: none from the lists themselves, which are as Cboe
  published them. Delisted stocks are kept wherever EODHD's delisted list
  has them. 19 listed tickers are on neither EODHD list and so can't be
  members (some are index options, e.g. XSP; others, like DWAC and WISH,
  are stocks EODHD doesn't list).
- **Hold-out**: nothing dated after 2024-10-01 apart from bars to
  2024-11-04; no list captured after 2024-10-01 was fetched.
