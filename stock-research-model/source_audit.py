"""Reconcile principal live inputs against dated disclosure components."""
from datetime import date, timedelta
from math import isclose, isfinite
import re
from urllib.parse import urlsplit

from historical_fundamentals import FLOW_TAGS, Fundamentals, MILLION, SHARES


METRICS = {
    "ocf": "经营现金流",
    "capex": "现金资本开支",
    "net_debt": "净债务",
    "shares_m": "流通在外股数",
}
CASH_RECEIPTS_METRIC = "fcf_nonrecurring_receipts"
ROLES = ("reported", "current_ytd", "prior_fy", "prior_ytd", "cash",
         "total_debt", "long_term_debt", "current_debt")
ROLE_LABELS = dict(zip(ROLES, ("原披露", "本年累计", "上年全年", "上年同期累计", "现金",
                              "有息债务合计", "非流动债务", "流动债务")))
CIK_ROUTE = re.compile(r"/Archives/edgar/data/(\d{1,10})/\d{18}/[^/]+", re.I)


def evidence_schema():
    def record(**fields):
        return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)

    string = {"type": "string"}
    part = record(role=dict(type="string", enum=list(ROLES)), value_m=dict(type="number"),
                  unit=string, start=string, end=string, filed=string, source=string)
    return dict(type="array", items=record(metric=dict(type="string", enum=[*METRICS, CASH_RECEIPTS_METRIC]),
                                          components=dict(type="array", items=part)))


def date_or_none(value):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def filing_cik(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    match = CIK_ROUTE.fullmatch(parsed.path) if parsed.hostname in {"www.sec.gov", "sec.gov"} else None
    return int(match[1]) if match else None


def issuer_key(row):
    text = (row.get("issuer_id") or "").strip().casefold()
    cik = re.fullmatch(r"(?:cik[: ]*)?(\d{1,10})", text)
    known = {value for value in (filing_cik(row.get("filing")), filing_cik(row.get("share_filing")),
                                 int(cik[1]) if cik else None) if value}
    if len(known) > 1:
        return ""
    if known:
        return f"cik{known.pop()}"
    return re.sub(r"[\W_]", "", text)


def row_cik(row):
    issuer = issuer_key(row)
    return int(issuer[3:]) if re.fullmatch(r"cik[1-9]\d{0,9}", issuer) else None


def companyfacts_url(cik):
    return f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"


def read_component(raw, unit, cutoff, cik, public_url):
    source = raw.get("source")
    if not isinstance(source, str) or not public_url(source):
        raise ValueError("缺少公开原始来源")
    source_cik = filing_cik(source)
    if cik is not None and source_cik is not None and cik != source_cik:
        raise ValueError("原始来源指向另一发行人")
    start, end, filed = (date_or_none(raw.get(key)) for key in ("start", "end", "filed"))
    if (not end or not filed or not cutoff or not end <= filed <= cutoff
            or (raw.get("start") and not start) or (start and start > end)):
        raise ValueError("来源日期与报告时点不符")
    value = raw.get("value_m")
    if raw.get("unit") != unit or type(value) not in (int, float) or not isfinite(value) or abs(value) > 1e20:
        raise ValueError("币种、单位或金额无效")
    return value, start, end


def nonrecurring_receipts(row, evidence, public_url):
    """Read one disclosed total for cash receipts already included in trailing OCF."""
    entries = [item for item in evidence if item.get("metric") == CASH_RECEIPTS_METRIC]
    if not entries:
        return None
    try:
        entry, = entries
        component, = entry["components"]
        issuer = issuer_key(row)
        cik = int(issuer[3:]) if re.fullmatch(r"cik\d+", issuer) else None
        cutoff = date_or_none(row.get("published_on"))
        period_end = date_or_none(row.get("period_end"))
        value, start, end = read_component(component, row["currency"], cutoff, cik, public_url)
        if (component["role"] != "reported" or value <= 0 or not start or not period_end
                or end > period_end or (period_end - start).days > 370):
            raise ValueError("现金收款金额或期间无效")
    except (ValueError, TypeError, KeyError):
        return dict(status="invalid")
    return dict(status="ready", value_m=value, source=component["source"])


def source_total(metric, raw, row, cik, public_url):
    shares = metric == "shares_m"
    cutoff = date_or_none(row.get("shares_available_on" if shares else "published_on"))
    target_end = date_or_none(row.get("shares_date" if shares else "period_end"))
    unit = "SHARES" if shares else row.get("currency")
    parts = {p["role"]: read_component(p, unit, cutoff, cik, public_url) for p in raw}
    if len(parts) != len(raw) or not target_end:
        raise ValueError("组成项目重复或缺少截止日")
    if metric in {"ocf", "capex"}:
        if metric == "capex" and any(value < 0 for value, _, _ in parts.values()):
            raise ValueError("现金资本开支须按流出正数列示")
        if set(parts) == {"reported"}:
            amount, start, end = parts["reported"]
            if start and end == target_end and 330 <= (end - start).days <= 400:
                return amount
        elif set(parts) == {"current_ytd", "prior_fy", "prior_ytd"}:
            current, start, end = parts["current_ytd"]
            annual, fy_start, fy_end = parts["prior_fy"]
            previous, prev_start, prev_end = parts["prior_ytd"]
            if (all((start, fy_start, prev_start)) and end == target_end
                    and start == fy_end + timedelta(days=1)
                    and fy_start == prev_start and prev_end < fy_end
                    and 330 <= (fy_end - fy_start).days <= 400
                    and 350 <= (end - prev_end).days <= 380
                    and 50 <= (end - start).days <= 300
                    and abs((end - start).days - (prev_end - prev_start).days) <= 10):
                return current + annual - previous
        raise ValueError("累计期间无法拼成同口径的过去十二个月")
    if not all(start is None and end == target_end for _, start, end in parts.values()):
        raise ValueError("余额组成项目使用了不同的报告日")
    if shares and set(parts) == {"reported"} and parts["reported"][0] > 0:
        return parts["reported"][0]
    debt = set(parts) - {"cash"}
    if metric == "net_debt" and "cash" in parts and debt in (
        {"total_debt"}, {"long_term_debt", "current_debt"}
    ) and all(value >= 0 for value, _, _ in parts.values()):
        return sum(parts[key][0] for key in debt) - parts["cash"][0]
    raise ValueError("原始项目存在缺项或可能重复计入")


def known_before(close, claimed_disclosure):
    claimed = date_or_none(claimed_disclosure)
    # Company Facts supplies a filing date without an intraday timestamp. Same-close
    # filings are withheld even if the research input reports them as available.
    return min(close, claimed + timedelta(days=1)) if claimed and claimed < close else close


def check_companyfacts(row, sec_facts, cutoff=None):
    """Compare USD metrics for the exact input periods, using only then-known facts."""
    cik = row_cik(row)
    if cik is None or str(sec_facts.get("cik", "")).lstrip("0") != str(cik):
        raise ValueError("SEC Company Facts 文件与财报发行人不符。")
    close = date_or_none(row.get("close_date"))
    if row.get("currency") != "USD" or close is None or (cutoff is not None and close > cutoff):
        return {}
    registry = Fundamentals(sec_facts)
    financial_day = known_before(close, row.get("published_on"))
    end = date_or_none(row.get("period_end"))
    report = max((fact for fact in registry.reports.values() if fact.end == end and fact.filed < financial_day),
                 key=lambda fact: (fact.filed, -fact.start.toordinal(), fact.accession), default=None)
    official = {}
    if report:
        window = report.start, report.end
        for metric in ("ocf", "capex", "earnings"):
            value, facts = registry._flow(metric, window, financial_day)
            if value is not None:
                official[metric] = (value / MILLION, facts)
        prior = registry._preceding_year(*window, financial_day)
        sales, sales_facts = registry._flow("sales", window, financial_day)
        previous_sales, previous_facts = registry._flow("sales", prior, financial_day) if prior else (None, [])
        growth_facts = sales_facts + previous_facts
        if sales is not None and previous_sales is not None and previous_sales > 0 and any(
            all(fact in registry.facts[tag].get((fact.start, fact.end), ()) for fact in growth_facts)
            for tag in FLOW_TAGS["sales"]
        ):
            official["reported_growth"] = (100 * (sales / previous_sales - 1), growth_facts)
        income, income_facts = registry._flow("operating_income", window, financial_day)
        depreciation, depreciation_facts = registry._flow("da", window, financial_day)
        if income is not None and depreciation is not None:
            official["ebitda"] = ((income + depreciation) / MILLION, income_facts + depreciation_facts)
        balances = {key: registry._balance(key, end, financial_day)
                    for key in ("cash", "long_debt", "current_debt", "current_portion", "short_borrowings")}
        current = ([balances["current_debt"]] if balances["current_debt"] else
                   [balances["current_portion"], balances["short_borrowings"]])
        debt = [balances["long_debt"], *current]
        cash = balances["cash"]
        if cash is not None and all(fact is not None for fact in debt):
            official["net_debt"] = ((sum(fact.value for fact in debt) - cash.value) / MILLION, [*debt, cash])
    shares_day = known_before(close, row.get("shares_available_on"))
    shares_end = date_or_none(row.get("shares_date"))
    if row.get("share_basis_matches") and shares_end and shares_end <= shares_day:
        shares = registry._known(registry.facts[SHARES].get((None, shares_end), ()), shares_day)
        if shares is not None and shares.value > 0:
            official["shares_m"] = (shares.value / MILLION, [shares])

    checks = {}
    for metric in (*METRICS, "earnings", "reported_growth", "ebitda"):
        supplied = row.get(metric)
        if type(supplied) not in (float, int) or abs(supplied) > 1e20 or not isfinite(supplied):
            continue
        source = companyfacts_url(cik)
        if metric not in official:
            checks[metric] = dict(status="unavailable", source=source)
            continue
        value, facts = official[metric]
        checks[metric] = dict(
            status="matched" if isclose(value, supplied, rel_tol=.001, abs_tol=.05) else "different",
            value=value, source=source,
            facts=[dict(start=str(fact.start) if fact.start else "", end=str(fact.end), filed=str(fact.filed),
                        accession=fact.accession, source=registry._url(fact), value=fact.value) for fact in facts],
        )
    return checks


def reconcile(row, evidence, public_url, sec_facts=None, cutoff=None):
    checks = {}
    issuer_conflict = bool(row.get("issuer_id")) and not issuer_key(row)
    cik = row_cik(row)
    for metric in METRICS:
        candidates = [item for item in evidence if item.get("metric") == metric]
        if row.get(metric) is not None and issuer_conflict:
            checks[metric] = dict(status="conflict", reason="发行人编号与披露链接不一致")
            continue
        if not candidates or row.get(metric) is None:
            checks[metric] = {"status": "missing"}
            continue
        try:
            if len(candidates) != 1:
                raise ValueError("同一关键项提供了多套组成项目")
            components = candidates[0]["components"]
            total = source_total(metric, components, row, cik, public_url)
            match = isclose(total, row[metric], rel_tol=.001, abs_tol=.05)
            checks[metric] = dict(status="reconciled" if match else "conflict", recalculated=total,
                                  components=components)
            if not match:
                checks[metric]["reason"] = "披露组成项目复算与报告估数不同"
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            checks[metric] = dict(status="conflict", reason=str(error))
    confirmed = check_companyfacts(row, sec_facts, cutoff=cutoff) if sec_facts is not None else {}
    for metric, component in checks.items():
        independent = confirmed.get(metric, {})
        if component["status"] == "missing" and independent.get("status") == "matched":
            component.update(status="reconciled", recalculated=independent["value"], basis="sec_companyfacts")
    return dict(components=checks, sec_companyfacts=confirmed)


def render_audit(audit):
    lines = ["## 关键数字核查", ""]
    statements = {"reconciled": "披露项目复算相符", "missing": "缺少可复算的组成项目", "conflict": "口径或金额有冲突"}
    for metric, check in audit["components"].items():
        detail = "。" + check["reason"] if "reason" in check else ""
        components = check.get("components", [])
        if components:
            raw = "，".join(
                f"{ROLE_LABELS[item['role']]} {item['value_m']:,.3f}（截至 {item['end']}）"
                for item in components
            )
            detail += f"。原值以百万计，{raw}"
        sources = " ".join(f"[{ROLE_LABELS[item['role']]}](<{item['source']}>)" for item in components)
        sec = audit["sec_companyfacts"].get(metric)
        if sec:
            detail += {
                "matched": "。与 SEC 结构化数据相符",
                "different": "。与 SEC 结构化数据有差异，需核对列报范围",
                "unavailable": "。SEC 标准标签或对应披露日资料不足",
            }[sec["status"]]
            sources += f" [SEC 报送数据](<{sec['source']}>)"
        lines.append(f"- {METRICS[metric]} · {statements[check['status']]}{detail}。 {sources}".rstrip())
    return lines
