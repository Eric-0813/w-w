"""Point-in-time SEC evidence used in stock research."""
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
import gzip
import json
import re

from source_audit import date_or_none, issuer_key
from valuation_position import amount


ROOT = Path(__file__).resolve().parent


def disclosure_archive(name):
    path = ROOT / name
    return path if path.is_file() else path.with_suffix(".json.gz")


HOLDINGS_FILE = disclosure_archive("伯克希尔13F.json")
TRANSACTIONS_FILE = disclosure_archive("伯克希尔Form4.json")
# A CUSIP identifies a security class. These mappings are supported by dated SEC disclosures.
IDENTITIES = {
    "cik927066": ("23918K108", "DVA", "2010-05-31",
                  "https://www.sec.gov/Archives/edgar/data/927066/000091957410003102/d1096664_13g.htm"),
    "cik731766": ("91324P102", "UNH", "2026-07-23",
                  "https://www.sec.gov/Archives/edgar/data/1006435/000100643526000007/Compliance_13EF_06-30-2026.xml"),
    "cik1932393": ("36266G107", "GEHC", "2024-02-09",
                   "https://www.sec.gov/Archives/edgar/data/1422848/000142284824000041/SEC13G_Filing.htm"),
    "cik64803": ("126650100", "CVS", "2026-07-14",
                 "https://www.sec.gov/Archives/edgar/data/1672594/000167259426000003/xslForm13F_X02/table13f20260630.xml"),
    "cik353278": ("670100205", "NVO", "2025-07-16",
                  "https://www.sec.gov/Archives/edgar/data/1427351/000142735125000008/xslForm13F_X02/informationtable30062025.xml"),
    "cik721371": ("14149Y108", "CAH", "2026-02-19",
                  "https://www.sec.gov/Archives/edgar/data/2112006/000211200626000002/infotable_VALIDATED.xml"),
    "cik70318": ("88033G407", "THC", "2026-02-19",
                  "https://www.sec.gov/Archives/edgar/data/2112006/000211200626000002/infotable_VALIDATED.xml"),
}


def identity_schema():
    fields = dict.fromkeys(("cusip", "source", "published_on"), {"type": "string"})
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def sec_source(url):
    if not isinstance(url, str) or re.search(r"[\s<>]", url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname in {"sec.gov", "www.sec.gov"} and bool(parsed.path)


def valid_cusip(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9*@#]{8}[0-9]", value):
        return False
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ*@#"
    products = [alphabet.index(char) * (1 + index % 2) for index, char in enumerate(value[:-1])]
    return (sum(n // 10 + n % 10 for n in products) + int(value[-1])) % 10 == 0


def security_identity(row, identity, as_of):
    issuer = issuer_key(row)
    qualified = (row.get("ticker") or "").partition(":")[2]
    mapped = IDENTITIES.get(issuer)
    if mapped:
        cusip, ticker, published, url = mapped
        if ticker == qualified and date.fromisoformat(published) < as_of:
            return cusip, url
    if not issuer or not isinstance(identity, dict):
        return None, None
    cusip, url = identity.get("cusip"), identity.get("source")
    published = date_or_none(identity.get("published_on"))
    if valid_cusip(cusip) and sec_source(url) and published and published < as_of:
        return cusip, url
    return None, None


def read_filings(path, as_of):
    if not path.is_file():
        return []
    open_archive = gzip.open if path.suffix == ".gz" else open
    with open_archive(path, "rt", encoding="utf-8") as stream:
        payload = json.load(stream)
    # Same-day filings are omitted because the filing may follow the chosen close.
    return sorted(
        (filing for filing in payload["filings"]
         if filing["filed"] < as_of.isoformat() and sec_source(filing["source"])),
        key=lambda filing: (filing["filed"], filing.get("accepted_at") or "", filing["accession"]),
    )


def holdings_by_period(filings, cusip):
    periods = {}
    for filing in filings:
        period = filing["period_end"]
        if filing.get("form") not in ("13F-HR", "13F-HR/A") or not date_or_none(period):
            continue
        shares = sum(holding["shares"] for holding in filing["holdings"]
                     if holding["cusip"] == cusip and holding["share_type"] == "SH" and not holding.get("put_call"))
        mode = filing["amendment_type"]
        state = periods.get(period)
        current = dict(period_end=period, filed=filing["filed"], source=filing["source"],
                       shares=shares, reliable=filing.get("complete", True),
                       confidential_omitted=filing.get("confidential_omitted", False))
        if mode in ("original", "restatement"):
            periods[period] = current
        elif mode == "addition" and state:
            if shares and state["shares"]:
                state["reliable"] = False
            elif shares:
                current["reliable"] &= state["reliable"]
                current["confidential_omitted"] |= state["confidential_omitted"]
                periods[period] = current
            elif not current["reliable"]:
                state["reliable"] = False
        else:
            # An unclassified filing cannot establish a complete quarter.
            if state:
                state["reliable"] = False
            else:
                periods[period] = dict(current, reliable=False)
    return periods


def comparable_quarters(current, previous):
    dates = [date.fromisoformat(item["period_end"]) for item in (current, previous)]
    public = all(item["reliable"] and (item["shares"] > 0 or not item.get("confidential_omitted"))
                 for item in (current, previous))
    return public and 80 <= (dates[0] - dates[1]).days <= 100


def reported_trades(filings, issuer):
    by_period = defaultdict(list)
    for filing in filings:
        if issuer == f"cik{str(filing['issuer']['cik']).lstrip('0')}":
            by_period[filing["period_end"]].append(filing)
    seen, trades = Counter(), []
    for records in by_period.values():
        if any(filing.get("form") in {"4/A", "5/A"} for filing in records):
            # Keep originals and amendments in the archive pending row-level reconciliation.
            continue
        for filing in records:
            counts = Counter()
            for trade in filing["transactions"]:
                side = {"P": "A", "S": "D"}.get(trade["code"])
                day, shares = date_or_none(trade["date"]), trade.get("shares")
                if (not side or trade.get("is_derivative") is not False
                        or trade.get("acquired_disposed") not in (None, "", side)
                        or str(trade.get("swap", "")).lower() in {"true", "1"}
                        or not day or day > date.fromisoformat(filing["filed"]) or not amount(shares) or not shares):
                    continue
                key = (trade["date"], trade["security"], trade["code"], trade.get("shares"), trade.get("price"),
                       trade.get("ownership"), trade.get("nature"))
                counts[key] += 1
                if counts[key] > seen[key]:
                    trades.append(dict(
                        code=trade["code"], date=trade["date"], filed=filing["filed"], shares=trade.get("shares"),
                        security=trade["security"], price=trade.get("price"), form=filing["form"], source=filing["source"],
                    ))
            seen |= counts
    return sorted(trades, key=lambda trade: (trade["date"] or "", trade["filed"]), reverse=True)


def disclosure_review(row, identity, cutoff):
    as_of = date_or_none(row.get("close_date"))
    if not as_of or as_of > cutoff or row.get("quote_currency") != "USD":
        return None
    result = {"as_of_close_date": as_of.isoformat()}
    cusip, identity_source = security_identity(row, identity, as_of)
    if cusip:
        periods = holdings_by_period(read_filings(HOLDINGS_FILE, as_of), cusip)
        dates = sorted(periods, reverse=True)
        if dates:
            current = periods[dates[0]]
            prior = periods[dates[1]] if len(dates) > 1 else None
            change = current["shares"] - prior["shares"] if prior and comparable_quarters(current, prior) else None
            owned = [period for period in dates if periods[period]["reliable"] and periods[period]["shares"] > 0]
            result["holdings"] = dict(cusip=cusip, identity_source=identity_source, current=current, prior=prior,
                                      reported_share_change=change, observed_quarters=len(owned),
                                      first_owned_period=owned[-1] if owned else None,
                                      last_owned_period=owned[0] if owned else None)
        elif HOLDINGS_FILE.is_file():
            result["holdings_note"] = "本地档案中没有在该估值日之前公开的可用 13F。"
    elif HOLDINGS_FILE.is_file():
        result["holdings_note"] = "该挂牌证券类别的 CUSIP 待核对，13F 暂无法匹配。"
    issuer = issuer_key(row)
    if issuer:
        trades = reported_trades(read_filings(TRANSACTIONS_FILE, as_of), issuer)
        if trades:
            result["transactions"] = dict(observed_rows=len(trades), recent=trades[:3])
    return result if len(result) > 1 else None


def render_disclosures(result):
    if not result:
        return []
    lines = ["", "## 伯克希尔与巴菲特公开披露", ""]
    holdings = result.get("holdings")
    if holdings:
        current = holdings["current"]
        period, filing = current["period_end"], current["filed"]
        if not current["reliable"]:
            text = "本期申报及修订的口径待核对"
        elif current["shares"]:
            text = f"申报持有 {current['shares']:,} 股"
        else:
            text = "该证券类别未列于本期持仓表"
        if current["confidential_omitted"]:
            text += "，本期申报有保密未披露项目"
        lines.append(f"- 13F 截至 {period}，{text}。申报于 {filing}。"
                     f" [持仓表](<{current['source']}>) · [证券类别](<{holdings['identity_source']}>)")
        change = holdings["reported_share_change"]
        if change:
            previous = holdings["prior"]
            lines.append(f"- 相比 {previous['period_end']}，申报股数{'增加' if change > 0 else '减少'} "
                         f"{abs(change):,} 股。拆股、转仓等也可能造成变化。 [上期申报](<{previous['source']}>)")
        if not current["shares"] and holdings["observed_quarters"]:
            lines.append(f"- 此类别曾出现在 {holdings['observed_quarters']} 个已核实季度的持仓表里，"
                         f"最近一期截至 {holdings['last_owned_period']}。")
    elif result.get("holdings_note"):
        lines.append(result["holdings_note"])
    transactions = result.get("transactions")
    if transactions:
        for trade in transactions["recent"]:
            action = "买入" if trade["code"] == "P" else "卖出"
            shares = f" {trade['shares']:,} 股" if trade.get("shares") is not None else ""
            price = f"，原表单价 {trade['price']:,}" if trade.get("price") is not None else ""
            lines.append(f"- Form {trade['form']} 申报的公开市场或私下{action}，{trade['date'] or '日期待核'}，"
                         f"{trade['security']}{shares}{price}，{trade['filed']} 披露。 [原件](<{trade['source']}>)")
    return lines
