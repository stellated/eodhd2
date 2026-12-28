# S&P 500 and Nasdaq-100 membership history, rebuilt from Wikipedia

For the sf1 project (Ian, 2026-12-28), until a paid source is chosen: EODHD's
historical components (`GSPC.INDX` fundamentals, or the S&P Global add-on) are
refused on our plan (HTTP 403). Built by `scripts/build_index_membership.py`.
The file is `index_membership_<date>.db`; `extract_info` records the eodhd2
commit and the Wikipedia revision of each page used.

## Method

1. Start from each index's current members: Wikipedia's "List of S&P 500
   companies" (503 lines) and "List of NASDAQ-100 companies" (101 lines).
2. Replay the dated change tables, "Historical components of the S&P 500"
   and "... of the Nasdaq-100", backwards. An addition on date d starts that
   member's span at d; a removal on d ends the removed member's span at d.
3. Match members by Wikipedia article (redirects resolved), then by ticker,
   so renames are followed (Facebook's 2013 addition is META's span) and
   reused tickers aren't merged (AGN: two Allergans).
4. Where neither finds the member, a hand-checked rename list
   (`RENAMED` in the builder) does: Priceline to BKNG, Harris to LHX, Kraft
   Foods to MDLZ, 21st Century Fox's class B (2015) to TFCF, Under Armour's
   class C, and the Nasdaq-100's News Corp class A (2009) to FOXA.

Dates are the tables' "effective date". `end_date` is exclusive: a member
removed on 2020-06-22 was last in the index on the session before.

## Coverage (`coverage` table)

| Index | Change table from | Reliable from | Basis |
|---|---|---|---|
| S&P 500 | 1976 (sparse) | **2011-01-01** | checked against old revisions of the list page (below) |
| Nasdaq-100 | 2007 | 2007 (unchecked) | 7-21 changes a year; no old member list exists to check |

**S&P 500 check (`snapshot_check`):** the rebuilt members on each old list
revision's date against that revision's list, matched by article, else by
ticker.

| Revision of | Differences, renames allowed for |
|---|---|
| 2026-01-01 (rev of 2025-12-23) | the 2025-12-22 changes, not yet in that revision (CRH, CVNA, FIX in; SOLS) |
| 2018-01, 2021-01, 2024-01 | none |
| 2012-01, 2015-01 | 1 at most (2012: Compuware against WPX, a change around year-end) |
| 2011-01-01 (rev of 2010-12-07) | 1 (QLogic against Noble) |
| 2010-01-01 | about 13 (Burlington Northern, Sun Microsystems, Black & Decker, ...) |
| 2009-01-01 | more (Merrill Lynch, GM, ...) |

The other entries in `only_wiki`/`only_rebuilt` are renames Wikipedia gives a
new article (BB&T to Truist, Praxair to Linde, CBS to ViacomCBS to Paramount to
Skydance, Coach to Tapestry, Mylan to Viatris, United Technologies to RTX, ...),
so the same member is on both sides under two names. The Wikipedia lists can
lag the index by days, so a difference can be either side's.

**Nasdaq-100:** no list of past members exists on Wikipedia to check against
(the list page was a redirect until 2024, and the Nasdaq-100 article never had
one), so only the counts check it: 100 to 103 members, 104 to 107 from
December 2014, when several share classes of one company were first allowed.

**Before the reliable date** the spans are kept but wrong in places: the
change table misses many changes before 2007, so members removed then may be
missing and members added then start too early (`start_date` NULL means
"member when the table starts", not "always").

## Tables

| Table | Contents |
|---|---|
| `spans` | One row per member span: `idx` (`spx`, `ndx`), `ticker_now` (today's ticker, or the ticker it was removed as), `name_now`, `article` (Wikipedia), `start_date` (NULL: before the table starts), `end_date` (NULL: member today), `start_basis`, `end_basis`, `added_as`/`added_name` (as the change table gives them). spx 895 spans (851 articles), ndx 316 (266). |
| `events` | The change tables as parsed: spx 418 rows, ndx 233. |
| `problems` | Each addition not matched by both ticker and article, with how it was matched (spx 35, ndx 9; all after 2007 are renames, checked). |
| `counts` | Members just before each change date, going back. |
| `snapshot_check` | The S&P 500 check above. |
| `coverage`, `extract_info` | As above; build details and page revisions. |

Members on a date:

```sql
SELECT ticker_now, name_now FROM spans
WHERE idx = 'spx' AND coalesce(start_date, '0') <= :day AND coalesce(end_date, '9') > :day;
```

S&P 500 members on 2011-01-03: 500; on 2016-06-30: 505. Nasdaq-100 on
2011-01-03: 100; on 2016-06-30: 104. Since 2011: 833 S&P 500 spans and 271
Nasdaq-100 spans.

## Caveats

- **Tickers are today's, not the ticker at the date.** A renamed member shows
  its current ticker (META for 2015), or the one it was removed as. Mapping
  each span to the EODHD code in use at each date (renames, `_old` series for
  reused tickers) is a separate step, for sf1's extract.
- **`ticker_now` isn't unique:** the same ticker can belong to two members at
  different times (AGN; AN, SUN, MCK, T before 2007).
- **Share classes** are separate lines (GOOG and GOOGL, FOX and FOXA, NWS and
  NWSA), as the indices count them.
- **Wikipedia is volunteer-edited.** The tables cite S&P's and Nasdaq's
  announcements for most rows; this wasn't checked row by row beyond the
  above.
