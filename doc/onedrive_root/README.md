# Data/Trading

Shared data for Ian's trading projects, named by what the data is, not by the
project or machine that writes it. Moved here from `Data/StockDataAnalytics/`
(everything was under `mars/`) on 2027-01-02 New York (3 January Melbourne);
`Data/StockDataAnalytics/MOVED.txt` gives the old-to-new map.

Each project builds these paths from one setting, `DATA_ROOT`
(eodhd2: `src/onedrive_paths.py`; copytrade: `src/onedrive.py`).

| Folder | What it holds | Written by | When |
|---|---|---|---|
| `reference/refdata.db` | `ticker_aliases`, `ig_margins` (IG history) | copytrade (IG margins job); eodhd2 (aliases, by hand) | daily 21:00 New York; by hand. Only through pull/`safe_push`. |
| `reference/refdata.<date>.db` | weekly snapshots of refdata.db, kept 28 days | copytrade | Saturdays |
| `reference/ig_markets/` | `ig_markets.db` (IG's markets, epic map), `requests/` (lookup queue) | copytrade; eodhd2 (epic map rows, queue requests) | copytrade's jobs; by hand |
| `capture/ig_tiered/` | IG's tiered-margin spreadsheets, raw | copytrade | daily |
| `capture/optionable_raw/<date>/` | OCC, Cboe, NYSE, ASX and EODHD lists, raw | copytrade | weekdays 18:30 New York |
| `capture/ibkr_shortstock/<date>/` | IBKR's shortstock and IB-AU margin files, raw, with `manifest.tsv`; IBKR Australia's CFD list weekly | eodhd2 (mars checkout) | daily 09:00 New York |
| `capture/cboe_relay/<date>/` | Cboe's directory and weeklys list, fetched from venus because Cboe refuses mars; kept 14 days | eodhd2 (venus) | weekdays 18:15 New York |
| `capture/ibkr_cfd/` | the first, hand-taken IBKR CFD list | eodhd2 | once (2026-12-28) |
| `datasets/optionable.db` | daily optionable capture, US and AU | copytrade | weekdays |
| `datasets/alphanume.db` | the alphanume trial's raw responses | eodhd2 | no longer updated |
| `datasets/universe.db` | qgmi's in-sample daily bars | eodhd2 | by hand |
| `datasets/index_membership/` | S&P 500 and Nasdaq-100 membership history, with its doc | eodhd2 | by hand |
| `live/copytrade/` | `journal.sqlite`, `deals.csv`, `positions.csv`, `eodhd_usage.json` (the EODHD usage contract), `qgmi/` | copytrade | hourly / daily |
| `live/units/` | Units' reports | Units (venus) | daily 10:00 Melbourne |
| `build-sources/` | frozen copies that delivered extracts were built from (`<db>.<date>.extract-<repo>.db`, work copies); `extract_info` in each extract records its sha1 | eodhd2 | per extract; never changed |
| `extracts/<repo>/` | what the analysis repos read, with their docs | eodhd2 | per delivery |
| `attic/` | retired projects' files | none | |

Extracts delivered before the move record their sources under the old paths
in `extract_info` (`.../StockDataAnalytics/mars/<file>`); the file is now in
`build-sources/` (or `reference/`, `datasets/`) under the same name, with the
same sha1.
