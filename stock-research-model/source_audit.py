"""Reconcile principal live inputs against dated disclosure components."""
from datetime import date, timedelta
from math import isclose, isfinite
import re
from urllib.parse import urlsplit

from historical_fundamentals import Fundamentals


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
    parsed = urlsplit(url)
    match = CIK_ROUTE.fullmatch(parsed.path) if parsed.hostname in {"www.sec.gov", "sec.gov"} else None
    return int(match[1]) if match else None


def issuer_key(row):
    text = row["issuer_id"].strip().casefold()
    cik = re.fullmatch(r"(?:cik[: ]*)?(\d{1,10})", text)
    known = {value for value in (filing_cik(row["filing"]), filing_cik(row["share_filing"]),
                                 int(cik[1]) if cik else None) if value is not None}
    if len(known) > 1:
        return ""
    if known:
        return f"cik{known.pop()}"
    return re.sub(r"[\W_]", "", text)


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


def reconcile(row, evidence, public_url, sec_facts=None):
    checks = {}
    issuer_conflict = bool(row.get("issuer_id")) and not issuer_key(row)
    cik = filing_cik(row.get("filing")) or filing_cik(row.get("share_filing"))
    if cik is None:
        match = re.fullmatch(r"(?:CIK[: ]*)?(\d{1,10})", str(row.get("issuer_id", "")), re.I)
        cik = int(match[1]) if match else None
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
    confirmed = {}
    if sec_facts is not None:
        if cik is None or int(sec_facts["cik"]) != cik:
            raise ValueError("SEC Company Facts 文件与财报发行人不符。")
        close = date_or_none(row.get("close_date"))
        if row.get("currency") == "USD" and close:
            official = Fundamentals(sec_facts).at(close)
            if official:
                sec_url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
                for metric in ("ocf", "capex", "shares_m"):
                    period = "shares_date" if metric == "shares_m" else "period_end"
                    value = official.get(metric)
                    if value is not None and row.get(period) == official[period] and row.get(metric) is not None:
                        matched = isclose(value, row[metric], rel_tol=.001, abs_tol=.05)
                        confirmed[metric] = dict(status="matched" if matched else "different",
                                                 value=value, source=sec_url)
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
            detail += "。与 SEC 结构化数据相符" if sec["status"] == "matched" else "。与 SEC 结构化数据有差异，需核对列报范围"
            sources += f" [SEC 报送数据](<{sec['source']}>)"
        lines.append(f"- {METRICS[metric]} · {statements[check['status']]}{detail}。 {sources}".rstrip())
    return lines
