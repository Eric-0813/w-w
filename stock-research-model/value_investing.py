"""Evaluate source-backed business durability, cash generation and price."""
import math

from source_audit import date_or_none, filing_cik, issuer_key
from valuation_position import amount, exceeds


SAFETY_MARGIN = 0.20
CASH_BASES = ("prior_fiscal_year", "company_guidance_low", "unknown")
BASIS_LABELS = {"prior_fiscal_year": "上一可比完整财年", "company_guidance_low": "公司全年指引下限"}


def value_evidence_schema():
    string = {"type": "string"}
    number = {"type": ["number", "null"]}

    def record(**fields):
        return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)

    return record(
        moat=record(
            assessment=dict(type="string", enum=["supported", "weak", "unknown"]),
            **dict.fromkeys(("advantage", "risk", "source", "published_on", "risk_source", "risk_published_on"), string),
        ),
        cash=record(
            reference_basis=dict(type="string", enum=list(CASH_BASES)),
            **dict.fromkeys(("outside_fcf_outflows_m", "reference_before_costs_m", "reference_deductions_m"), number),
            **dict.fromkeys((
                "currency", "outflows_source", "outflows_published_on", "outflows_detail",
                "reference_source", "reference_start", "reference_end", "reference_published_on", "reference_detail",
            ), string),
        ),
    )


def sourced(url, published, close, issuer, public_url):
    if not isinstance(url, str) or not public_url(url) or not published or not close or published > close:
        return False
    cik = filing_cik(url)
    return bool(issuer) and (cik is None or issuer == f"cik{cik}")


def has_detail(value):
    return isinstance(value, str) and bool(value.strip())


def cash_review(cash, row, audit, entry, close, issuer, public_url):
    required = ("ocf", "capex", "shares_m", "net_debt")
    if entry["status"] != "ready" or any(
        audit["components"].get(key, {}).get("status") != "reconciled" for key in required
    ):
        return None, "待核对可比的现金流、股数、债务和同币种估值。"
    if not isinstance(cash, dict) or cash.get("currency") != row["currency"]:
        return None, "待补同币种的所有者现金流证据。"

    period_end = date_or_none(row["period_end"])
    outflow_date = date_or_none(cash.get("outflows_published_on"))
    outside = cash.get("outside_fcf_outflows_m")
    outflow_link = cash.get("outflows_source")
    if (not amount(outside) or not has_detail(cash.get("outflows_detail"))
            or not period_end or not sourced(outflow_link, outflow_date, close, issuer, public_url)
            or not 0 <= (close - period_end).days <= 270
            or outflow_date < period_end):
        return None, "待核对过去十二个月自由现金流之外的必要现金支出。"

    basis = cash.get("reference_basis")
    reference_url = cash.get("reference_source")
    start, end, published = (date_or_none(cash.get(f"reference_{key}")) for key in ("start", "end", "published_on"))
    before_costs, deductions = cash.get("reference_before_costs_m"), cash.get("reference_deductions_m")
    if (not isinstance(basis, str) or basis not in BASIS_LABELS or not has_detail(cash.get("reference_detail"))
            or not start or not end or not 330 <= (end - start).days <= 400
            or not sourced(reference_url, published, close, issuer, public_url)
            or type(before_costs) not in (int, float) or abs(before_costs) > 1e20 or not math.isfinite(before_costs)
            or not amount(deductions)):
        return None, "待补可比完整财年的实际现金流，或有原始披露的全年现金流指引下限。"
    if basis == "prior_fiscal_year" and not (end < period_end and end <= published and (close - end).days <= 550):
        return None, "历史现金流基准须来自近期且早于本次截止日的可比完整财年。"
    if basis == "company_guidance_low" and not (period_end <= published <= end and close <= end):
        return None, "全年现金流指引须在本期财务截止日后披露，且对应尚未结束的财年。"

    trailing = row["ocf"] - row["capex"] - entry["fcf_deduction_m"] - outside
    reference = before_costs - deductions
    conservative = min(trailing, reference)
    return dict(trailing_m=trailing, reference_m=reference, conservative_m=conservative,
                basis=basis, currency=row["currency"], outside_outflows_m=outside,
                reference_deductions_m=deductions, outflows_detail=cash["outflows_detail"].strip(),
                reference_detail=cash["reference_detail"].strip(), sources=[outflow_link, reference_url]), None


def value_review(evidence, row, audit, entry, public_url, cutoff):
    evidence = evidence if isinstance(evidence, dict) else {}
    close, issuer = date_or_none(row["close_date"]), issuer_key(row)
    if close and close > cutoff:
        close = None
    moat = evidence.get("moat")
    proven_moat = isinstance(moat, dict) and all(
        has_detail(moat.get(name))
        and sourced(moat.get(source), date_or_none(moat.get(published)), close, issuer, public_url)
        for name, source, published in (
            ("advantage", "source", "published_on"), ("risk", "risk_source", "risk_published_on")
        )
    )
    moat_status = moat.get("assessment") if proven_moat else "unknown"
    if moat_status not in ("supported", "weak"):
        moat_status = "unknown"

    cash, cash_gap = cash_review(evidence.get("cash"), row, audit, entry, close, issuer, public_url)
    result = dict(status="waiting", moat_status=moat_status, cash=cash, safety_margin=SAFETY_MARGIN)
    if proven_moat:
        result["moat"] = {key: moat[key].strip() for key in ("advantage", "risk", "source", "risk_source")}
    reasons = []
    if moat_status == "weak":
        reasons.append("现有竞争优势不足以支撑长期股东回报。")
    elif moat_status == "unknown":
        reasons.append("待核对护城河的支持证据和主要反证。")
    if cash_gap:
        reasons.append(cash_gap)
    elif cash["conservative_m"] <= 0:
        reasons.append("保守估算的所有者现金流非正。")
    else:
        cash_per_share = cash["conservative_m"] / row["shares_m"]
        reference_price = cash_per_share / entry["required_yield"]
        if not math.isfinite(reference_price):
            reasons.append("现金流与假设收益率无法生成有效复核价。")
        else:
            review_price = reference_price * (1 - SAFETY_MARGIN)
            result.update(review_price=review_price, reference_price=reference_price,
                          owner_cash_yield=cash_per_share / row["close"], assumed_yield=entry["required_yield"])
            if exceeds(row["close"], review_price):
                reasons.append(f"股价超过留出 {SAFETY_MARGIN:.0%} 缓冲后的价值复核价。")
    if not reasons:
        result["status"] = "passed"
        reasons.append("护城河有公开证据，保守现金流估值具有设定的价格缓冲。")
    result["reason"] = "".join(reasons)
    return result


def render_value_review(result):
    if result is None:
        return []
    lines = ["", "## 巴菲特价值投资复核", "", result["reason"]]
    moat = result.get("moat")
    if moat:
        lines.extend([
            f"- 竞争优势。{moat['advantage']} [依据](<{moat['source']}>)",
            f"- 主要反证。{moat['risk']} [依据](<{moat['risk_source']}>)",
        ])
    cash = result["cash"]
    if cash:
        lines.extend([
            f"- 保守所有者现金流估算取两项较低值，最近十二个月调整后 {cash['trailing_m']:,.2f} 百万，"
            f"{BASIS_LABELS[cash['basis']]}调整后 {cash['reference_m']:,.2f} 百万，币种为 {cash['currency']}。",
            f"- 历史现金流核对。{cash['outflows_detail']} [原始披露](<{cash['sources'][0]}>)",
            f"- 现金流基准。{cash['reference_detail']} [原始披露](<{cash['sources'][1]}>)",
        ])
    if "review_price" in result:
        lines.append(
            f"- 保守现金流收益率 {result['owner_cash_yield']:.2%}。以 {result['assumed_yield']:.2%} 为研究假设，"
            f"再给价格留出 {result['safety_margin']:.0%} 缓冲，复核价为 {result['review_price']:,.2f} "
            f"{cash['currency']}。该价格取决于现金流和收益率假设。"
        )
    return lines
