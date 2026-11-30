from scripts.build_qgmi_otreplica import (
    cap_age,
    choose_lists,
    classify,
    effective_before,
    list_date,
    parse_capture,
    symbol_index,
)
from scripts.get_optionable import parse_occ_weeklys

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
OCC = (b"Active Weekly Options Summary as of 06/10/2021, , , , , \r\n\r\n"
       b"      ,Weekly Options Summary for 06/18/2021 Expiration,          ,,      ,x\r\n"
       b"SYMBOL,OPTION NAME,EFFECTIVE DATE,,SYMBOL,OPTION NAME,EFFECTIVE DATE\r\n"
       b"ACME  ,ACME   CORP                    ,03/27/2019,,ACME  ,ACME CORP,03/27/2019\r\n"
       b"      ,                               ,          ,,OLDC  ,OLD CO,01/02/2018\r\n")
NYSE_HTML = b"""<table><tr><th>Option Symbol</th><th>Option Name</th></tr>
<tr><td>ACME</td><td>Acme Corp</td></tr><tr><td>FOO</td><td>Foo Holdings</td></tr></table>"""
NYSE_JSON = (b'"rows":[{"id":"a","cells":[{"id":"b","text":"Option Symbol"},'
             b'{"id":"c","text":"Option Name"}]},'
             b'{"id":"d","cells":[{"id":"e","text":"ACME"},{"id":"f","text":"Acme Corp"}]}]')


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
    # OCC: the left list (next expiration) only, with each symbol's effective date
    assert parse_capture("occ_csv", OCC) == ("2021-06-10", {"ACME": "ACME CORP"})
    assert parse_occ_weeklys(OCC.decode())[2] == {"ACME": "2019-03-27"}
    assert parse_capture("nyse_arca", NYSE_HTML)[1] == {"ACME": "Acme Corp", "FOO": "Foo Holdings"}
    assert parse_capture("nyse_american", NYSE_JSON)[1] == {"ACME": "Acme Corp"}


def test_list_date_and_choice_are_point_in_time():
    assert list_date("20190701114813", "2019-06-27") == "2019-06-27"
    assert list_date("20230325050057", None) == "2023-03-25"
    lists = [("2019-06-27", "cboe_page", "a"), ("2019-07-01", "symdir_html", "b"),
             ("2019-08-19", "cboe_page", "c"), ("2019-07-21", "nyse_arca", "n")]
    got = choose_lists(lists, ["2019-07-01", "2019-08-01", "2019-01-02"])
    # each family's newest list strictly before; Cboe's URLs are one family
    assert got == {"2019-07-01": {"cboe": lists[0]},
                   "2019-08-01": {"cboe": lists[1], "nyse_arca": lists[3]},
                   "2019-01-02": {}}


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
    foo = classify("FOO", "FOO HLDGS SPONSORED ADS", current, delisted)
    assert (foo["adr"], foo["member"]) == (1, 1)    # ADRs kept (qgmi, 2026-11-30)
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


def test_stale_lists_stop_counting():
    chosen = {"cboe": ("2024-05-27", "symdir_html", "a"),
              "nyse_arca": ("2022-07-16", "nyse_arca", "b")}
    assert cap_age(chosen, "2024-06-03") == {"cboe": chosen["cboe"]}
    # none fresh: the freshest still counts
    old = {"cboe": ("2023-09-24", "symdir_html", "a"), "occ": ("2023-09-25", "occ_csv", "c")}
    assert cap_age(old, "2024-04-01") == {"occ": old["occ"]}


def test_effective_dates_from_later_occ_lists():
    eff = [("VRTX", "2023-10-25", "20240910162455"),   # later list, started before d
           ("NEWX", "2024-02-01", "20240910162455"),   # started after d
           ("OLDX", "2019-01-01", "20230925095754"),   # list captured before d: no
           ("SAVX", "2021-08-04", "20220126232649"), ("SAVX", "2023-01-04", "20240910162455")]
    got = effective_before(eff, "2023-12-01")
    assert got == {"VRTX": ("2023-10-25", "20240910162455"),
                   "SAVX": ("2023-01-04", "20240910162455")}  # re-listed 2023-01-04
    assert effective_before(eff, "2021-09-01")["SAVX"] == ("2021-08-04", "20220126232649")
