"""src/onedrive_paths.py and scripts/onedrive_cutover.py's move rules."""
import sys
from pathlib import Path

import pytest

import eodhd_share
import onedrive_paths as P

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import onedrive_cutover as C  # noqa: E402


def test_layout_follows_root(monkeypatch):
    monkeypatch.setenv('DATA_ROOT', 'onedrive:Data/StockDataAnalytics/')
    assert P.path('ibkr_shortstock') == 'onedrive:Data/StockDataAnalytics/mars/ibkr_shortstock'
    monkeypatch.setenv('DATA_ROOT', 'onedrive:Data/Trading')
    assert P.path('ibkr_shortstock') == 'onedrive:Data/Trading/capture/ibkr_shortstock'
    assert P.path('eodhd_usage') == 'onedrive:Data/Trading/live/copytrade/eodhd_usage.json'
    monkeypatch.delenv('DATA_ROOT')
    assert P.path('refdata') == P.under(P.DEFAULT_ROOT, 'refdata')


def test_contract_falls_back_to_old_path_only_under_new_layout(monkeypatch):
    old = 'onedrive:Data/StockDataAnalytics/mars/copytrade/eodhd_usage.json'
    monkeypatch.setenv('DATA_ROOT', 'onedrive:Data/StockDataAnalytics')
    assert eodhd_share.contract_remotes() == [old]
    monkeypatch.setenv('DATA_ROOT', 'onedrive:Data/Trading')
    assert eodhd_share.contract_remotes() == [
        'onedrive:Data/Trading/live/copytrade/eodhd_usage.json', old]


def test_cutover_folders_agree_with_paths():
    """Every folder the cutover moves lands where onedrive_paths puts it."""
    for name, (old, new) in P.PATHS.items():
        if old in C.DIRS:
            assert C.DIRS[old] == new, name


def _entries(paths):
    out = []
    for p in paths:
        out.append({'Path': p.rstrip('/'), 'IsDir': p.endswith('/'), 'Size': 1})
    return out


def test_plan_moves_places_each_kind():
    moves = C.plan_moves(_entries([
        'mars/', 'extracts/', 'mars/tiered/', 'mars/copytrade/', 'mars/refdata.db',
        'mars/refdata.2026-12-26.db', 'mars/refdata.2026-12-09.extract-orb.db',
        'mars/universe.db', 'mars/ndm_controls.2026-12-02.work.db', 'mars/sda 2026-10-13.db']))
    got = {src: dst for src, dst, _ in moves}
    assert got == {
        'extracts': 'extracts', 'mars/tiered': 'capture/ig_tiered',
        'mars/copytrade': 'live/copytrade',
        'mars/refdata.db': 'reference/refdata.db',
        'mars/refdata.2026-12-26.db': 'reference/refdata.2026-12-26.db',
        'mars/refdata.2026-12-09.extract-orb.db': 'build-sources/refdata.2026-12-09.extract-orb.db',
        'mars/universe.db': 'datasets/universe.db',
        'mars/ndm_controls.2026-12-02.work.db': 'build-sources/ndm_controls.2026-12-02.work.db',
        'mars/sda 2026-10-13.db': 'attic/sda/sda 2026-10-13.db'}
    assert (C.new_path('mars/tiered/tiered.2024-01-02.xlsx', moves)
            == 'capture/ig_tiered/tiered.2024-01-02.xlsx')


@pytest.mark.parametrize('stray', ['mars/notes.txt', 'mars/newfolder/', 'other/'])
def test_plan_moves_stops_on_anything_unplaced(stray):
    with pytest.raises(SystemExit):
        C.plan_moves(_entries(['mars/', stray]))
