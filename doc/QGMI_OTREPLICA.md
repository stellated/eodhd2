# qgmi optionable-replica extract: schema and caveats

For the qgmi analysis project. Answers its request
`qgmi/proposals/eodhd2-ot-replica.md` and the 2026-11-30 follow-up. The
file is `qgmi_otreplica_2026-11-30.db`, read-only, built by eodhd2's
`scripts/build_qgmi_otreplica.py`; it replaces `qgmi_otreplica_2026-11-29.db`.
`extract_info` records the build: commit, the four source files with their
sha1, and the rule. It's an add-on to `qgmi_insample_2026-10-29.db`, not a
rebuild: join the two on `code` and `date`.

## What the replica is

For each of the 70 rebalance dates (2019-01-02 to 2024-10-01): **the
stocks with weekly options on that date**, by the exchanges' own lists,
filtered to common stock. The daily capture (`scripts/get_optionable.py`)
runs the same rule from 2026-11-30 (`weekly_members` view), so this is
what live use would get.

### The lists

eodhd2's daily capture only started in 2026-11, so the history comes from
copies archived by the Internet Archive's Wayback Machine: 86 full lists
from 2018-06 to 2024-09, in four families (54 are used):

| family | source | archived copies |
|---|---|---|
| `cboe` | Cboe's list of available weeklys (2018-2024; its symbol directory of weeklys from 2021) | 68 |
| `occ` | OCC's weekly options summary: every exchange, with each symbol's effective date | 5 (2021-06, 2022-01, 2022-10, 2023-09, 2024-09) |
| `nyse_arca` | NYSE Arca's short-term options page | 6 (2019-07, 2019-11, 2021-05, 2021-09, 2022-07, 2024-09) |
| `nyse_american` | NYSE American's short-term options page | 7 (2019-07, 2019-11, 2021-05, 2021-09, 2023-03, 2024-06, 2024-09) |

No archived list was found for Nasdaq's exchanges (PHLX, ISE), MIAX or BOX.
OCC's list covers every exchange's weeklies.

### Membership on a date (Ian, 2026-11-30)

- **Listed:** the ticker is on a family's list in force: that family's
  newest copy dated strictly before the date (the list's own "As Of" date
  where it states one, else the capture date). A family's list counts
  only while it is at most 120 days old; the freshest list in force always
  counts. Without the cap, an old list keeps stocks that have since lost
  their weeklies (NYSE Arca's 2022-07 list would still count in 2024).
- **Or by OCC's effective date** (`via_effective = 1`): an OCC list captured
  after the date, but still before 2024-10-01, shows the stock's weekly
  options effective since before it. This stands in for the archive's
  gaps: the stocks qgmi found missing all had weeklies weeks or months
  before the next archived list. It uses a list published after the date,
  about a fact that was public on it. Live use doesn't need it, since the
  daily capture is always fresh. Filter on `via_effective = 0` for a
  replica built strictly from lists dated before each date.
- **Common stock:** EODHD types the symbol as Common Stock (current and
  delisted lists, fetched 2026-11-29, so stocks delisted since are kept;
  192 of the 891 member codes are on the delisted list). Where EODHD's
  current symbol is now another security, the list's own names decide
  (`eodhd_type = 'Common Stock (list)'`, 6 tickers).
- **Not an index option** (`index_option`; 17 tickers such as SPX, RUT,
  OEX).
- **ADRs are kept** (qgmi, 2026-11-30). `adr` marks them (62 member
  tickers). OT keeps only three of them: IEP, MT and PSNY.
- `has_weeklies` is 1 on every row.

## Tables

| Table | Key | Contents |
|---|---|---|
| `ot_replica` | `date, ticker` | Every ticker listed on each date (43,734 rows, 1,059 tickers): `code` (EODHD form), `has_weeklies`, `member`, `lists` (the families it's on, or `occ_effective`), `list_captures` (family:Wayback timestamp), `list_date` (its newest list, or the effective date), `list_age_days`, `list_name`, `occ_effective` (from the OCC list, if any), `via_effective`, `eodhd_listing`, `eodhd_type`, `reused_symbol`, `adr`, `index_option`. Members: 36,335 rows, 891 codes (668 rows and 285 codes via effective dates; 2,638 rows are ADRs). |
| `lists_in_force` | `date, family` | The lists that count on each date, with `age_days`. |
| `replica_lists` | `list_source, list_capture` | The 54 lists used: Wayback URL, `list_date`, `as_of`, `n_tickers`. |
| `daily` | `code, timestamp` | EODHD daily bars (the in-sample extract's contract) for the 68 member codes not in the in-sample extract, from 400 days before each one's first replica date to 2024-11-04 (75,238 rows). |
| `fetch_status` | `code` | Those codes' fetches (67 ok; PCLN has no data under that symbol, since EODHD keeps Priceline's history under BKNG). |
| `bar_gaps` | `rebalance_date, code` | Every member with no usable bar on a rebalance date, its bars here or in the in-sample extract (835 rows); reasons as in the in-sample extract. 97.7% of member-dates have a bar. Dates after the in-sample period read "after the in-sample period". |
| `ig_margins` | `rebalance_date, code` | IG's row for every member on every rebalance date with an IG file (17,528 rows, 33 dates), chosen as in the in-sample extract. |
| `overlap` | `date` | Optionable Tickers (`has_weeklies = 1`) against replica members, raw and after the $50m notional filter; `list_age_days` is the freshest list in force. |
| `extract_info` | `key` | Build details. |

| `bar_gaps.reason` | rows | codes |
|---|---:|---:|
| `before_first_bar` | 458 | 28 |
| `after_last_bar` | 299 | 83 |
| `zero_volume` | 65 | 11 |
| `no_bars` | 13 | 1 |

## Overlap with Optionable Tickers

Median Jaccard over the 70 dates (full table in `overlap`):

| | all members | without ADRs |
|---|---:|---:|
| raw | 0.877 | 0.933 |
| after $50m | 0.923 | 0.985 |

By the freshest list's age (all members): 31 days or less, 39 dates,
0.884 / 0.928; 32-90 days, 22 dates, 0.871 / 0.917; over 90 days, 9 dates,
0.778 / 0.890. The 9 are 2022-05-02, 2022-06-01, 2023-07-03, 2023-08-01,
2023-09-01, 2024-01-02, 2024-02-01, 2024-03-01 and 2024-04-01.

**Why they differ.** Of OT's 34,015 weekly-options stock-dates, 32,494 are
members. 1,464 are on no list, and 57 are listed but excluded (no EODHD
listing, or not typed as stock). The replica's 3,841 member-dates not in
OT are mostly ADRs (2,533); the rest (1,308) are stocks OT leaves out,
renamed symbols, and stale lists.

## Caveats

- **Not identical to OT by construction.** Alphanume doesn't publish its
  method. Some of OT's weekly-options stocks are on no archived list.
- **Lists are sparse before 2021** for the other families (NYSE twice in
  2019, OCC from 2021-06). Effective dates fill gaps only for stocks still
  listed by OCC's next archived copy.
- **Effective dates assume continuity:** a stock that started weeklies
  before the date, lost them, and regained them would show the later
  start, so it would be left out rather than wrongly added.
- **Today's classification:** EODHD's types and OCC's names are as of
  2026-11; `reused_symbol` and `bar_gaps` (`before_first_bar`) mark the
  reused symbols found.
- **Hold-out:** nothing dated after 2024-10-01 apart from bars to
  2024-11-04; no list captured after 2024-10-01 was fetched or used,
  including for effective dates.
