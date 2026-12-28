"""IBKR Australia's full CFD list, from the feed behind IBKR's product search
page (Ian, 2026-12-28). Run weekly by ops/run_ibkr_shortstock.sh. IBKR keeps no
past versions; see doc/DESIGN_DECISIONS.md, "IBKR shortstock files, captured
daily".

POST https://www.interactivebrokers.com.au/webrest/search/products-by-filters,
`domain` "au" (IBKR Australia's list; "com" returns other products), pages of
500 until a short page. Each record is kept as IBKR sent it: type, symbol,
exchangeId (US share CFDs are IBUSCFD), localSymbol, description, conid,
underConid, currency, country, ... Written as gzipped JSON.

Checks (exit 1 if any fails, nothing written): at least MIN_TOTAL records and
MIN_US US share CFDs, no conid twice, and the last page short.

Usage: get_ibkr_cfd_list.py OUT.json.gz
"""
import gzip
import json
import os
import sys
import time
import urllib.request

URL = 'https://www.interactivebrokers.com.au/webrest/search/products-by-filters'
PAGE_SIZE = 500
MAX_PAGES = 60
MIN_TOTAL = 8000  # 9,577 on 2026-12-28
MIN_US = 4000     # 4,649 IBUSCFD on 2026-12-28


def page(n):
    body = json.dumps({'domain': 'au', 'newProduct': 'all', 'pageNumber': n, 'pageSize': PAGE_SIZE,
                       'productCountry': [], 'productSymbol': '', 'productType': ['CFD'],
                       'sortDirection': 'asc', 'sortField': 'symbol'}).encode()
    req = urllib.request.Request(URL, data=body, headers={
        'Content-Type': 'application/json;charset=UTF-8', 'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)['products']


def main(out):
    products = []
    for n in range(1, MAX_PAGES + 1):
        p = page(n)
        products += p
        if len(p) < PAGE_SIZE:
            break
        time.sleep(2)
    else:
        sys.exit(f'no short page after {MAX_PAGES} pages')
    us = sum(1 for x in products if x.get('exchangeId') == 'IBUSCFD')
    conids = [x.get('conid') for x in products]
    problems = []
    if len(products) < MIN_TOTAL:
        problems.append(f'{len(products)} records (minimum {MIN_TOTAL})')
    if us < MIN_US:
        problems.append(f'{us} US share CFDs (minimum {MIN_US})')
    if len(set(conids)) != len(conids):
        problems.append(f'{len(conids) - len(set(conids))} repeated conids')
    if problems:
        sys.exit('CFD list not kept: ' + '; '.join(problems))
    with gzip.open(out + '.part', 'wt', encoding='utf-8') as f:
        json.dump(products, f)
    os.replace(out + '.part', out)
    print(f'{len(products)} CFDs, {us} US share CFDs, {n} pages')


if __name__ == '__main__':
    main(sys.argv[1])
