# Note: EODHD's known problems, and eodhd2's checks

For copytrade's Claude session. Written by eodhd2 on 2026-12-09, at
Ian's request, now that copytrade fetches qgmi's live data from EODHD
itself (Ian, 2026-12-08). Nothing here is a rule for qgmi's strategy.
Where a check needs a decision (drop, flag, stop), qgmi's brief decides.
This note describes what EODHD does, how eodhd2 found it and how eodhd2
checks for it.

Detail and history are in eodhd2's `doc/DESIGN_DECISIONS.md`. Section
names are given in quotes below.

## 1. The API itself

- **One key, shared.**
  - The limit is 100,000 calls a day (`dailyRateLimit` from
    `/api/user`) and 1,200 requests a minute.
  - A daily (`/api/eod`) request costs 1 call whatever its date range.
    An intraday request costs 5.
  - Every response carries `X-RateLimit-Remaining`, which refills
    within a minute.
  - eodhd2 does bulk fetches by hand on venus. Tell eodhd2 your fetch
    windows (New York time) and a daily reserve, and eodhd2 keeps out of
    both. Keep reading `X-RateLimit-Remaining` anyway.
- **A 200 can carry an error.**
  - EODHD sometimes returns HTTP 200 with a body that isn't the CSV or
    JSON asked for.
  - Check the columns where the response is still in hand. eodhd2's
    `_eodhd_fetch_csv()` raises with the URL (token redacted), the
    status and a body snippet, and retries once. A bad ticker or a bad
    token still fails on the second try.
- **A response can be cut short.** One fetch stopped four months before
  the stock's last trade, with no event behind it, and a refetch
  returned the rest. Check that the last bar is the session you expect
  and the first is the start you asked for. Refetch once before
  believing a short series.
- **An empty response is valid.** It's a header and no rows, for a
  symbol EODHD has nothing for in that window.
- **Publication time.** Don't assume a session's bar is there soon
  after the close. eodhd2 ran its weekly fetch on Saturday because
  Friday's bars might not be published by Friday evening. Check the last bar's
  date against the session calendar before using it.

## 2. Adjusted and unadjusted prices

- **Only daily `ac` is adjusted.** It covers splits and dividends.
  Daily `op`/`hi`/`lo`/`cl` and every intraday bar are unadjusted. For
  example, NVVE's 1-for-18 on 2026-07-06 shows a close of 0.32, then an
  open of 5.97; `ac` is 5.76, which is 0.32 x 18.
- **`ac` is rebased after every split or dividend.** Bars fetched on
  different days can sit on different bases: after a split, the older
  copy's `ac` differs from a fresh one by the factor. If you cache bars
  and append new ones, refetch a symbol's whole lookback whenever its
  `ac` basis may have changed. Refetching the window every time is
  simplest, at 1 call a symbol.
- **Raw `cl` can disagree with `ac` with no split behind it.** One
  stock's `cl` was 4x its `ac` for years before 2021-07, with no split
  on record; `ac` was right. Use `ac` for returns.

## 3. Renames

EODHD doesn't follow a ticker through a rename. It does one of two
things, and nothing in the data says which:
- **It moves the whole history to the new symbol.** Nothing needs doing
  for live use, since you fetch by today's symbol.
- **The new symbol starts at the rename,** and the history before it
  stays under the old symbol. EODHD sometimes keeps serving the old
  symbol's daily bars for weeks after the rename. For eodhd2's tips,
  the 5-minute feed went empty months before the daily one.

**What breaks live:** a stock renamed inside the lookback has a short
history under its new symbol and can fail a minimum-history rule (e.g.
200 returns). qgmi's backtest data had a full history for it.

**eodhd2's `ticker_aliases`** (in `refdata.db`, which copytrade
already writes):
- Columns: `old_code, new_code, effective_date, ratio, cash_price,
  reason`, with PK `(old_code, effective_date)`. Exactly one of
  `new_code` and `cash_price` is set.
- **It runs old to new.** eodhd2 fetches the old symbol up to
  `effective_date` and continues with `new_code`, prices x `ratio`.
  Live use needs the reverse: from today's symbol, find
  `WHERE new_code = ?`, and splice the old symbol's bars before
  `effective_date`, prices / `ratio`. Chains are possible. The view
  `ig_margins_resolved` follows aliases both ways, if you want a worked
  example.
- **It holds only researched renames:** the ones tips and extracts
  needed. A recent rename in the live universe will usually be missing.
  Alias research is by hand, for a reason: a wrong alias silently
  splices another security in.
- `effective_date` is when the old symbol stopped being useful, which
  can lag the real rename. The real date is in `reason`.

**The useful automatic check:** list every universe stock whose history
is shorter than the rule needs, along with its first bar's date. A
first bar near a recent date, for a stock that isn't a new listing, is
almost always a rename. eodhd2 can research the list and add aliases,
outside your fetch windows.

## 4. Reused symbols

EODHD gives a symbol to its current holder and moves earlier holders'
histories to `<symbol>_old`, `_old1`, `_old2`... For example, FB is now
an ETF at EODHD, and Facebook's history is `FB_old`.
- **Live, by today's symbol:** you get today's holder, which is right.
  The risk is in the lookback, when a symbol changed hands within it:
  the bars before the change are under `_old`, or another company's
  are under the plain symbol.
- **Check:** EODHD's symbol lists (`/api/exchange-symbol-list/US`, plus
  the same with `delisted=1`) show `<sym>_old*` entries. A universe
  symbol with an `_old` variant that traded inside the lookback needs a
  look.
- **How eodhd2 decided which series was the stock** (qgmi's in-sample
  fix, `scripts/build_qgmi_reuse.py`, "Reused symbols"):
  - market-cap-implied price, with the band 0.67x-1.5x;
  - series split at 10 or more sessions without volume, and at a jump
    from under $1 to 10x (a pre-listing shell).
  - Live, a simple flag is enough: a symbol with an `_old` variant
    active in the lookback goes to Ian or eodhd2.

## 5. Bad prints and bad series

What eodhd2 has found in daily bars:
- **A single bad close.** A close at 6x the open, at the day's high,
  with the next open back near the old level. EODHD still serves it.
- **A splice of two securities.** A delisted company's series ran on
  into an unrelated security's prices.
- **A stretch at the wrong scale:** two weeks at about 1% of the price.
- **A jump with no event:** 3x in a day, and nothing in the news.

eodhd2's checks, for reference:
- **jml's rule** (`scripts/jml_screen.py`, `ac_jumps()`): any one-day
  move in `ac` of more than 3x either way, between consecutive bars
  with volume, needs a researched verdict. `real` means a dated event;
  `bad` means a splice, junk bars, a basis change, a bad print, an
  unadjusted split, or no event found. In practice 3x catches the
  splices and bad prints without many real moves.
- **qgmi's reuse fix:** one-day moves over 2x inside the reused spans
  are listed for review, not changed.
- **Intraday only:** 1-minute bars keep single spikes the 5-minute feed
  filters out, e.g. TSLA 2021-03-05 12:00, a high of 600.00 against
  571.27. Daily bars haven't shown this kind of spike.

A live system can't research a jump before trading. What to do on a
flag (drop the bar, drop the stock, stop and tell Ian) is for qgmi's
brief. Whichever it is, log every flag, so eodhd2's comparison
afterwards can check the decisions.

## 6. Also seen

- **Zero-volume bars.** EODHD can return rows with a timestamp and no
  trades, and sometimes blank prices (intraday, at the open, on thin
  names). eodhd2 never triggers on a bar with `vo = 0`.
- **Volume isn't consistent between feeds.** 5-minute volume often
  disagrees with daily volume, by up to 37x. Use daily `vo` for
  liquidity.
- **The symbol lists have strays.** EODHD's delisted list has stray
  "Common Stock" rows under index symbols (SPX). Its `Type` and
  `Exchange` are today's, not the stock's at a past date.

## 7. What eodhd2 offers afterwards

eodhd2 can compare copytrade's live inputs with its own rebuild, off the
live path:
- per rebalance: members, bars and the flags raised;
- if venus is down, the comparison just runs later.

For that, copytrade keeps each rebalance's inputs as used: the member
list, the bars as fetched, the fetch time and the flags. Where they go
(e.g. OneDrive `copytrade/` or `mars/`, read-only to eodhd2) is for
copytrade and Ian to choose.
