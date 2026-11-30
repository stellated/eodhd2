from scripts.build_qgmi_otreplica import (
    choose_lists,
    classify,
    list_date,
    parse_capture,
    symbol_index,
)

PAGE = b"""<html><body><h2>New Weeklys Now Available For Trading As Of 11/12/2015</h2>
<h3>Weeklys Available For Trading As Of 06/27/2019</h3>
<table><tr><th>Ticker</th><th>Name</th><th>Notes</th></tr>
<tr><td>ACME*</td><td>Acme Corp</td><td></td></tr>
<tr><td>BRK/B</td><td>Berkshire Cl B</td><td></td></tr></table>
<table><tr><th>Index</th><th>x</th></tr><tr><td>SPX</td><td>S&P</td></tr></table>
</body></html>"""
SYMDIR = b"""<table><tr><th>NAME OF UNDERLYING EQUITY</th><th>STOCK SYMBOL</th></tr>
<tr><td>ACME CORP COM</td><td>ACME</td></tr>
<tr><td>FOO HLDGS SPONSORED ADS</td><td>FOO</td></tr></table>"""
CSV = (b'List of Available Weekly Options\n"Standard","03/31/23","",""\n'
       b'"Equity/ETF/ETN (MON)","03/27/23"\n"ACME","Acme Corp","x"\n"ETFX","Some ETF","x"\n')
SYMDIR_CSV = b'Company Name, Stock Symbol\n"ACME CORP COM","ACME"\n"OLD CO COM","OLDC"\n'


def test_parse_each_source():
    as_of, rows = parse_capture("cboe_page", PAGE)
    assert as_of == "2019-06-27" and rows == {"ACME": "Acme Corp", "BRK/B": "Berkshire Cl B"}
    assert parse_capture("symdir_html", SYMDIR)[1] == {"ACME": "ACME CORP COM",
                                                       "FOO": "FOO HLDGS SPONSORED ADS"}
    assert parse_capture("cboe_csv", CSV)[1] == {"ACME": "Acme Corp", "ETFX": "Some ETF"}
    assert parse_capture("symdir_csv", SYMDIR_CSV)[1] == {"ACME": "ACME CORP COM",
                                                          "OLDC": "OLD CO COM"}
    assert parse_capture("cboe_json", b'{"data": [["ACME", "ACME CORP COM"]]}')[1] == \
        {"ACME": "ACME CORP COM"}


def test_list_date_and_choice_are_point_in_time():
    assert list_date("20190701114813", "2019-06-27") == "2019-06-27"
    assert list_date("20230325050057", None) == "2023-03-25"
    lists = [("2019-06-27", "cboe_page", "a"), ("2019-07-01", "cboe_page", "b"),
             ("2019-08-19", "cboe_page", "c")]
    got = choose_lists(lists, ["2019-07-01", "2019-08-01", "2019-01-02"])
    assert got == {"2019-07-01": lists[0], "2019-08-01": lists[1]}  # strictly before


def test_classify_membership():
    current = symbol_index([
        {"Code": "ACME", "Name": "Acme Corp", "Type": "Common Stock"},
        {"Code": "BRK-B", "Name": "Berkshire", "Type": "Common Stock"},
        {"Code": "FOO", "Name": "Foo Holdings", "Type": "Common Stock"},
        {"Code": "ETFX", "Name": "Some ETF", "Type": "ETF"}])
    delisted = symbol_index([{"Code": "OLDC", "Name": "Old Co", "Type": "Common Stock"},
                             {"Code": "ACME", "Name": "Acme (old)", "Type": "Common Stock"}])
    c = classify("BRK/B", "Berkshire Cl B", current, delisted)
    assert (c["code"], c["member"]) == ("BRK-B.US", 1)
    assert classify("FOO", "FOO HLDGS SPONSORED ADS", current, delisted)["adr"] == 1
    assert classify("ETFX", "Some ETF", current, delisted)["member"] == 0
    old = classify("OLDC", "OLD CO COM", current, delisted)
    assert (old["eodhd_listing"], old["member"]) == ("delisted", 1)
    assert classify("ACME", "Acme Corp", current, delisted)["reused_symbol"] == 1
    gone = classify("GONE", "Gone Inc", current, delisted)
    assert (gone["code"], gone["member"], gone["eodhd_listing"]) == ("GONE.US", 0, None)
    # another list's name counts for the ADR test only for the same issuer
    assert classify("ACME", "Acme", current, {}, ["ACME CORP SPONS ADR"])["adr"] == 1
    assert classify("ACME", "Acme", current, {}, ["Other Co ADR"])["adr"] == 0
    idx = symbol_index([{"Code": "SPX", "Name": "Stray", "Type": "Common Stock"},
                        {"Code": "OEX", "Name": "Stray", "Type": "Common Stock"},
                        {"Code": "RH", "Name": "RH", "Type": "Common Stock"}])
    assert classify("SPX", "SPX", idx, {}, [], index=True)["member"] == 0
    assert classify("OEX", "S&P 100 Index (American style)", idx, {})["index_option"] == 1
    assert classify("RH", "RH", idx, {})["member"] == 1
    assert classify("ACME", "Acme Index Holdings Corp", current, {})["member"] == 1
    # reused symbol: EODHD's current ETFX is a fund, the list's ETFX a company
    reused = classify("ETFX", "Facebook Inc.", current, {})
    assert (reused["member"], reused["reused_symbol"]) == (1, 1)
    # OCC's current name may be a later issuer's fund: not used for the fund test
    lazr = classify("ETFX", "Luminar Tech Inc", current, {}, [], occ_name="Some Fund ETF")
    assert lazr["member"] == 1
