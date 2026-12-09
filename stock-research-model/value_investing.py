"""Evaluate source-backed business durability, cash generation and price."""
import math

from source_audit import date_or_none, filing_cik, issuer_key
from valuation_position import amount, exceeds


SAFETY_MARGIN = 0.20
CASH_BASES = ("prior_fiscal_year", "company_guidance_low", "unknown")
BASIS_LABELS = {"prior_fiscal_year": "上一可比完整财年", "company_guidance_low": "公司全年指引下限"}
INDUSTRIES = {
    "biopharma": ("生物制药", {"patent_sales_share"}, {"loss_of_exclusivity_year"}),
    "devices": ("医疗器械", {"organic_growth"}, {"fcf_conversion", "fcf_margin"}),
    "hospitals": ("医院", {"labor_cost_share"}, {"maintenance_capex", "total_cash_capex_proxy"}),
    "payer": ("医保支付方", {"medical_cost_ratio"}, {"statutory_capital"}),
    "distribution": ("医药流通", {"customer_concentration"}, {"cash_conversion_days"}),
    "services": ("医疗服务", {"labor_cost_share", "payer_revenue_share"}, {"fcf_conversion", "fcf_margin"}),
    "diversified": ("多元医疗", {"largest_business_sales_share"}, {"fcf_conversion", "fcf_margin"}),
}
INDUSTRY_METRICS = {
    "patent_sales_share": ("受专利或独占权到期影响的产品营收占比", "share"),
    "loss_of_exclusivity_year": ("重要产品最早已披露的独占权终止年份", "year"),
    "organic_growth": ("可比有机营收增速", "growth"),
    "fcf_conversion": ("自由现金流／正净利润", "ratio"),
    "fcf_margin": ("自由现金流／营收", "ratio"),
    "labor_cost_share": ("人工成本占营收比例", "cost_ratio"),
    "maintenance_capex": ("维持性现金资本支出", "money"),
    "total_cash_capex_proxy": ("全部现金资本支出（维持性支出的上限参考）", "money"),
    "medical_cost_ratio": ("医疗成本率", "cost_ratio"),
    "statutory_capital": ("保险业务法定资本", "money"),
    "customer_concentration": ("主要客户营收占比", "share"),
    "cash_conversion_days": ("现金转换周期", "days"),
    "payer_revenue_share": ("主要支付方营收占比", "share"),
    "largest_business_sales_share": ("最大业务营收占比", "share"),
}


def value_evidence_schema():
    string = {"type": "string"}
    number = {"type": ["number", "null"]}

    def record(**fields):
        return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)

    disclosed_metric = record(
        code=dict(type="string", enum=[*INDUSTRY_METRICS, "unknown"]), value=number,
        **dict.fromkeys(("unit", "detail", "source", "published_on"), string),
    )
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
        industry=record(
            subsector=dict(type="string", enum=[*INDUSTRIES, "unknown"]),
            primary=disclosed_metric,
            secondary=disclosed_metric,
            stress=record(
                **dict.fromkeys(("exposure_m", "shock_pct", "cash_flow_through_pct"), number),
                **dict.fromkeys(("currency", "detail", "source", "published_on"), string),
            ),
        ),
    )


def sourced(url, published, close, issuer, public_url):
    if not isinstance(url, str) or not public_url(url) or not published or not close or published > close:
        return False
    cik = filing_cik(url)
    return bool(issuer) and (cik is None or issuer == f"cik{cik}")


def has_detail(value):
    return isinstance(value, str) and bool(value.strip())


def sourced_to_issuer(evidence, close, issuer, public_url):
    source, published = evidence.get("source"), date_or_none(evidence.get("published_on"))
    if not has_detail(evidence.get("detail")) or not sourced(source, published, close, issuer, public_url):
        return False
    # Numeric industry disclosures must lead to a dated SEC filing for the same issuer.
    cik = filing_cik(source)
    return cik is not None and issuer == f"cik{cik}"


def industry_metric(evidence, allowed, row, close, issuer, public_url):
    if not isinstance(evidence, dict) or not isinstance(evidence.get("code"), str) or evidence["code"] not in allowed:
        return None
    if not sourced_to_issuer(evidence, close, issuer, public_url):
        return None
    label, kind = INDUSTRY_METRICS[evidence["code"]]
    value = evidence.get("value")
    if type(value) not in (int, float) or abs(value) > 1e20 or not math.isfinite(value):
        return None
    units = {
        "share": "%", "ratio": "%", "cost_ratio": "%", "growth": "%",
        "year": "YEAR", "days": "DAYS", "money": row["currency"],
    }
    if evidence.get("unit") != units[kind]:
        return None
    if kind == "share" and not 0 <= value <= 100:
        return None
    if kind == "year" and (value != int(value) or not 1900 <= value <= 9999):
        return None
    if (kind == "growth" and value < -100) or (kind in {"money", "cost_ratio"} and value < 0):
        return None
    return dict(evidence, label=label)


def industry_review(evidence, row, close, issuer, public_url):
    industry = evidence.get("subsector") if isinstance(evidence, dict) else None
    if not isinstance(industry, str) or industry not in INDUSTRIES:
        return dict(status="waiting", reason="待核对医疗细分业务和对应的关键风险。")
    label, first, second = INDUSTRIES[industry]
    metrics = [industry_metric(evidence.get(key), allowed, row, close, issuer, public_url)
               for key, allowed in (("primary", first), ("secondary", second))]
    result = dict(status="waiting", subsector=industry, label=label, metrics=[item for item in metrics if item])
    if not all(metrics):
        return dict(result, reason="待用公开日期符合要求的本公司 SEC 正式披露核对细分行业指标。")

    stress = evidence.get("stress")
    if not isinstance(stress, dict) or stress.get("currency") != row["currency"]:
        return dict(result, reason="待补同币种的行业现金流压力情景。")
    exposure, shock, flow_through = (stress.get(key) for key in ("exposure_m", "shock_pct", "cash_flow_through_pct"))
    if (not sourced_to_issuer(stress, close, issuer, public_url) or not amount(exposure) or exposure <= 0
            or not amount(shock, maximum=100) or shock <= 0
            or not amount(flow_through, maximum=100) or flow_through <= 0):
        return dict(result, reason="待核对风险敞口原始金额、期间以及现金流压力假设。")
    cash_impact = exposure * shock / 100 * flow_through / 100
    return dict(result, status="ready", scenario=dict(stress, incremental_cash_loss_m=cash_impact))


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


def value_review(evidence, row, audit, entry, public_url, cutoff, *, require_industry=False):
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
    industry = None
    if require_industry or "industry" in evidence:
        industry = industry_review(evidence.get("industry"), row, close, issuer, public_url)
        result["industry_review"] = industry
        if industry["status"] != "ready":
            reasons.append(industry["reason"])
    insufficient = moat_status == "unknown" or bool(cash_gap) or bool(industry and industry["status"] != "ready")
    if cash_gap:
        reasons.append(cash_gap)
    elif cash["conservative_m"] <= 0:
        reasons.append("保守估算的所有者现金流非正。")
    else:
        owner_cash = cash["conservative_m"]
        base_price = owner_cash / row["shares_m"] / entry["required_yield"]
        if not math.isfinite(base_price):
            insufficient = True
            reasons.append("现金流与假设收益率无法生成有效复核价。")
        elif industry is None or industry["status"] == "ready":
            if industry:
                owner_cash -= industry["scenario"]["incremental_cash_loss_m"]
                industry["scenario"]["stressed_owner_cash_m"] = owner_cash
                result["base_review_price"] = base_price * (1 - SAFETY_MARGIN)
            if owner_cash <= 0:
                reasons.append("行业压力情景下，估算的所有者现金流非正。")
            else:
                cash_per_share = owner_cash / row["shares_m"]
                reference_price = cash_per_share / entry["required_yield"]
                review_price = reference_price * (1 - SAFETY_MARGIN)
                result.update(review_price=review_price, reference_price=reference_price,
                              owner_cash_yield=cash_per_share / row["close"], assumed_yield=entry["required_yield"])
                if exceeds(row["close"], review_price):
                    reasons.append(f"股价超过留出 {SAFETY_MARGIN:.0%} 缓冲后的价值复核价。")
    if not reasons:
        result["status"] = "passed"
        reasons.append("护城河有公开证据，行业压力情景下的现金流估值仍具有设定的价格缓冲。"
                       if industry else "护城河有公开证据，保守现金流估值具有设定的价格缓冲。")
    if result["status"] == "passed":
        result["assessment"] = "passed"
    else:
        result["assessment"] = "insufficient" if insufficient else "risk"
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
    industry = result.get("industry_review")
    if industry:
        for metric in industry.get("metrics", []):
            units = {"DAYS": "天", "YEAR": "年"}
            display_unit = units.get(metric["unit"], metric["unit"])
            if INDUSTRY_METRICS[metric["code"]][1] == "money":
                display_unit = f"百万 {display_unit}"
            lines.append(f"- {metric['label']}为 {metric['value']:g} {display_unit}。"
                         f"{metric['detail']} [原始披露](<{metric['source']}>)")
        scenario = industry.get("scenario")
        if scenario:
            lines.append(
                f"- {industry['label']}现金流压力情景。{scenario['detail']}"
                f"按披露敞口 {scenario['exposure_m']:,.2f} 百万 {scenario['currency']}，"
                f"假设承压 {scenario['shock_pct']:g}%，其中 {scenario['cash_flow_through_pct']:g}%"
                f" 传导至股东可得现金流，估算减少 {scenario['incremental_cash_loss_m']:,.2f} 百万。"
                f"以上比例属于研究情景。 [敞口披露](<{scenario['source']}>)"
            )
            if "base_review_price" in result:
                lines.append(f"- 扣除行业压力前的价值复核价为 {result['base_review_price']:,.2f} {cash['currency']}。")
    if "review_price" in result:
        lines.append(
            f"- 保守现金流收益率 {result['owner_cash_yield']:.2%}。以 {result['assumed_yield']:.2%} 为研究假设，"
            f"再给价格留出 {result['safety_margin']:.0%} 缓冲，复核价为 {result['review_price']:,.2f} "
            f"{cash['currency']}。该价格取决于现金流和收益率假设。"
        )
    return lines
