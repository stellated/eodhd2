#!/usr/bin/env python3
"""Where eodhd2's shared files live on OneDrive: one root, DATA_ROOT, and the
layout below (doc/DESIGN_DECISIONS.md, "OneDrive laid out by what the data
is"; the cutover is doc/ONEDRIVE_CUTOVER.md).

    python3 src/onedrive_paths.py ibkr_shortstock
    # -> onedrive:Data/Trading/capture/ibkr_shortstock

DATA_ROOT comes from the environment (the ops/ wrappers export it from
ops/daily-update.env), else DEFAULT_ROOT. A root whose last folder is
StockDataAnalytics has the old layout (everything under mars/); any other
root has the new one, named by what the data is. The same rule as copytrade's
src/onedrive.py, so both projects agree on every path.

Standard library only: the ops/ scripts run it with the system python3.
"""
import os
import sys

OLD_ROOT = 'onedrive:Data/StockDataAnalytics'
NEW_ROOT = 'onedrive:Data/Trading'
DEFAULT_ROOT = OLD_ROOT   # becomes NEW_ROOT at the cutover (2027-01-02 New York)
OLD_LAYOUT_FOLDER = 'StockDataAnalytics'

# name: (old layout, new layout), relative to the root
PATHS = {
    'refdata': ('mars/refdata.db', 'reference/refdata.db'),
    'ig_markets_db': ('mars/ig_markets/ig_markets.db', 'reference/ig_markets/ig_markets.db'),
    'ig_requests': ('mars/ig_markets/requests', 'reference/ig_markets/requests'),
    'ig_tiered': ('mars/tiered', 'capture/ig_tiered'),
    'optionable_raw': ('mars/optionable_raw', 'capture/optionable_raw'),
    'ibkr_shortstock': ('mars/ibkr_shortstock', 'capture/ibkr_shortstock'),
    'ibkr_cfd': ('mars/ibkr_cfd', 'capture/ibkr_cfd'),
    'cboe_relay': ('mars/cboe_relay', 'capture/cboe_relay'),
    'optionable_db': ('mars/optionable.db', 'datasets/optionable.db'),
    'alphanume_db': ('mars/alphanume.db', 'datasets/alphanume.db'),
    'universe_db': ('mars/universe.db', 'datasets/universe.db'),
    'index_membership': ('mars/index_membership', 'datasets/index_membership'),
    'eodhd_usage': ('mars/copytrade/eodhd_usage.json', 'live/copytrade/eodhd_usage.json'),
    'copytrade': ('mars/copytrade', 'live/copytrade'),
    'units': ('mars/units', 'live/units'),
    'build_sources': ('mars', 'build-sources'),
    'extracts': ('extracts', 'extracts'),
}


def root():
    return (os.environ.get('DATA_ROOT') or DEFAULT_ROOT).rstrip('/')


def old_layout(r):
    return r.rstrip('/').rsplit('/', 1)[-1].rsplit(':', 1)[-1] == OLD_LAYOUT_FOLDER


def under(r, name):
    old, new = PATHS[name]
    return f'{r.rstrip("/")}/{old if old_layout(r) else new}'


def path(name):
    """The remote path for name under DATA_ROOT."""
    return under(root(), name)


def main(argv):
    if len(argv) != 1 or argv[0] not in PATHS:
        print(f'usage: onedrive_paths.py {"|".join(PATHS)}', file=sys.stderr)
        return 2
    print(path(argv[0]))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
