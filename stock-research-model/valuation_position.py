"""Company valuation scenarios and private, local portfolio arithmetic."""
import math
import re
from datetime import date


# Illustrative sensitivities. The user and company supply no target return.
ILLUSTRATIVE_YIELDS = (0.04, 0.06, 0.08)
DEFAULT_ENTRY_YIELD = 0.05
FCF_SCENARIOS = (("下降 20%", 0.8), ("持平", 1.0), ("上升 20%", 1.2))


def valuation_scenarios(row, assessment):
    """Apply cash flow yield scenarios to assessment-verified price and shares."""
    unavailable = dict(status="unavailable", reason="缺少已对齐的收盘价、股数及同币种现金流。")
    if row is None or assessment is None:
        return unavailable
    fcf, _, conflict, current_yield, _, quoted, _ = assessment
    if not quoted or current_yield is None or conflict:
        return unavailable
    if "valuation" in row.get("rank_exclusions", ()):
        return dict(status="unavailable", reason="本期现金流或股本口径存在重大差异，情景估值暂缺。")
    if fcf <= 0:
        return dict(status="unavailable", reason="过去 12 个月自由现金流非正，正现金流收益率情景不适用。")
    fcf_per_share = fcf / row["shares_m"]
    if not math.isfinite(fcf_per_share * 1.2 / min(ILLUSTRATIVE_YIELDS)):
        return unavailable
    return dict(
        status="ready", currency=row["quote_currency"], close=row["close"],
        close_date=row["close_date"], fcf_period_end=row["period_end"],
        current_yield=current_yield, fcf_per_share=fcf_per_share, sources=[
            row["filing"], row["quote"], row["share_filing"],
        ],
        assumed_yields=list(ILLUSTRATIVE_YIELDS),
        scenarios=[dict(
            label=label, next_year_fcf_per_share=fcf_per_share * multiplier,
            share_prices=[fcf_per_share * multiplier / assumed_yield
                          for assumed_yield in ILLUSTRATIVE_YIELDS],
        ) for label, multiplier in FCF_SCENARIOS],
        break_even_fcf_per_share=[row["close"] * assumed_yield
                                  for assumed_yield in ILLUSTRATIVE_YIELDS],
    )


def render_valuation(result):
    lines = ["## 独立估值情景", ""]
    if result["status"] != "ready":
        return lines + [result["reason"]]
    currency = result["currency"]
    yields = result["assumed_yields"]
    headers = ["未来 12 个月每股自由现金流", *(f"假设收益率 {y:.0%}" for y in yields)]
    lines.extend([
        f"截至 {result['close_date']} 收盘 {result['close']:,.2f} {currency}。"
        f"截至 {result['fcf_period_end']} 的 TTM 自由现金流为每股 {result['fcf_per_share']:,.2f} {currency}，"
        f"按收盘价计收益率 {result['current_yield']:.1%}。",
        f"下表保持股数不变，比较不同现金流和收益率假设对应的每股价格（{currency}）。",
        "", "| " + " | ".join(headers) + " |", "|---|---:|---:|---:|",
    ])
    for scenario in result["scenarios"]:
        descriptor = f"{scenario['label']}（{scenario['next_year_fcf_per_share']:,.2f}）"
        prices = " | ".join(f"{price:,.2f}" for price in scenario["share_prices"])
        lines.append(f"| {descriptor} | {prices} |")
    implied_fcf = "、".join(f"{fcf:,.2f}" for fcf in result["break_even_fcf_per_share"])
    lines.extend([
        "",
        f"按当前价格，要分别达到这三档现金流收益率，未来 12 个月每股自由现金流须为 {implied_fcf} {currency}。",
        "盈利、回购、稀释和估值倍数都可能变化。表内比例仅用于敏感性分析，价格为公式结果。",
        " ".join(f"[{label}](<{source}>)" for label, source in
                 zip(("财报", "收盘价", "股数"), result["sources"])),
    ])
    return lines


def entry_valuation(valuation, analyzed_row, required_yield, fcf_deduction, *, deduction_source=None):
    """Calculate an optional entry-price scenario using the selected cash-flow basis."""
    if valuation["status"] != "ready":
        return dict(status="unavailable", reason=valuation["reason"])
    adjusted_fcf_per_share = valuation["fcf_per_share"] - fcf_deduction / analyzed_row["shares_m"]
    if adjusted_fcf_per_share <= 0:
        return dict(status="unavailable", reason="扣除指定金额后，自由现金流非正。")
    review_price = adjusted_fcf_per_share / required_yield
    if not math.isfinite(review_price):
        return dict(status="unavailable", reason="假设收益率过低，价格超出可计算范围。")
    close = valuation["close"]
    return dict(status="ready", currency=valuation["currency"], close=close, close_date=valuation["close_date"],
                required_yield=required_yield, fcf_deduction_m=fcf_deduction,
                deduction_source=deduction_source,
                current_yield=adjusted_fcf_per_share / close, review_price=review_price,
                required_fcf_m=close * required_yield * analyzed_row["shares_m"],
                meets_yield=not exceeds(close, review_price))


def render_entry_valuation(result):
    lines = ["## 加仓估值条件", ""]
    if result["status"] != "ready":
        return lines + [result["reason"]]
    currency = result["currency"]
    deduction = result["fcf_deduction_m"]
    source = result.get("deduction_source")
    basis = f"过去 12 个月自由现金流扣除 {deduction:,.2f} 百万 {currency} 的一次性收款" if deduction else "过去 12 个月报告自由现金流"
    outcome = "已达到这项估值条件，可复核基本面和仓位" if result["meets_yield"] else "暂未达到这项估值条件"
    lines += [
        f"按{basis}计算，{result['close_date']} 收盘 {result['close']:,.2f} {currency} 对应"
        f"现金流收益率 **{result['current_yield']:.2%}**，{outcome}。",
        f"以 **{result['required_yield']:.2%}** 为研究假设，复核价约 **{result['review_price']:,.2f} {currency}**。"
        f"若股价不变，达到该收益率所需同口径自由现金流约 **{result['required_fcf_m']:,.2f} 百万 {currency}**。",
        "以上用于评估加仓，实际判断还取决于最新财报、现金和已有仓位。",
    ]
    if source:
        lines.append(f"[一次性收款披露](<{source}>)")
    return lines


def amount(value, maximum=1e20):
    return type(value) in (int, float) and 0 <= value <= maximum


def exceeds(value, limit):
    return value > limit and not math.isclose(value, limit, abs_tol=1e-9, rel_tol=1e-12)


def position_scenarios(portfolio, ticker, cutoff, *, add_amount=None, max_weight=None):
    """Compare a user-supplied aggregate position with a self-selected cap."""
    if portfolio is None:
        reason = "未提供本地组合快照，无法计算仓位和加仓前后的集中度。"
        return dict(status="unavailable", reason=reason)
    if not isinstance(portfolio, dict):
        return dict(status="invalid", reason="组合快照须为 JSON 对象。")
    requested_symbol = portfolio.get("ticker")
    if (not isinstance(requested_symbol, str) or
            requested_symbol.upper().replace("-", ".") != ticker.upper().replace("-", ".")):
        return dict(status="invalid", reason="组合快照的挂牌代码与本报告不符。")
    try:
        as_of = date.fromisoformat(portfolio.get("as_of", ""))
        if as_of.isoformat() != portfolio["as_of"] or as_of > cutoff:
            raise ValueError
    except (ValueError, TypeError):
        return dict(status="invalid", reason="组合快照需填写有效且不晚于分析日的 YYYY-MM-DD 日期。")
    currency = portfolio.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return dict(status="invalid", reason="组合净资产、目标股市值和可用现金需使用同一基础币种。")
    net_assets, value, cash = (portfolio.get(key) for key in
                               ("net_assets", "position_value", "available_cash"))
    if not amount(net_assets) or not net_assets:
        return dict(status="invalid", reason="组合净资产 net_assets 须为正数。")
    if not amount(value):
        return dict(status="invalid", reason="须填写该公司各类股票合计市值 position_value，空仓时填 0。")
    if cash is not None and not amount(cash):
        return dict(status="invalid", reason="可用于内部调仓的 available_cash 须为非负数。")
    if add_amount is not None and not amount(add_amount):
        return dict(status="invalid", reason="拟加金额须为组合基础币种的非负数。")
    if max_weight is not None and not amount(max_weight, maximum=1.0):
        return dict(status="invalid", reason="仓位上限须为 0 至 1 的比例，例如 0.10 表示 10%。")
    after_value = value + add_amount if add_amount is not None else None
    try:
        weight = value / net_assets
        after_weight = after_value / net_assets if after_value is not None else None
    except OverflowError:
        return dict(status="invalid", reason="组合净资产与持仓金额的数量级差异超出可计算范围。")
    if not (math.isfinite(weight) and (after_weight is None or math.isfinite(after_weight))):
        return dict(status="invalid", reason="组合净资产与持仓金额的数量级差异超出可计算范围。")
    ceiling = net_assets * max_weight if max_weight is not None else None
    headroom = None if ceiling is None else max(0, ceiling - value)
    return dict(
        status="ready", ticker=requested_symbol, as_of=as_of.isoformat(), currency=currency,
        net_assets=net_assets, position_value=value, weight=weight,
        available_cash=cash, add_amount=add_amount, projected_weight=after_weight,
        cash_sufficient=None if cash is None or add_amount is None else not exceeds(add_amount, cash),
        max_weight=max_weight, remaining_to_cap=headroom,
        cash_and_cap_headroom=None if cash is None or headroom is None else min(cash, headroom),
        within_limit=None if ceiling is None or after_value is None else not exceeds(after_value, ceiling),
        already_above_limit=None if ceiling is None else exceeds(value, ceiling),
    )


def render_position(result):
    lines = ["## 组合仓位核对", ""]
    if result["status"] != "ready":
        return lines + [result["reason"]]
    currency = result["currency"]
    lines.append(
        f"按你提供的 {result['as_of']} 快照，该股票市值 {result['position_value']:,.2f} {currency}，"
        f"占组合净资产 {result['net_assets']:,.2f} {currency} 的 **{result['weight']:.2%}**。"
    )
    if result["add_amount"] is not None:
        lines.append(
            f"若用组合内部现金加仓 {result['add_amount']:,.2f} {currency}，按净资产不变、"
            f"忽略费用计算，仓位变为 **{result['projected_weight']:.2%}**。"
        )
        if result["cash_sufficient"] is False:
            lines.append(f"快照可用现金 {result['available_cash']:,.2f} {currency} 低于该金额。")
        elif result["cash_sufficient"] is None:
            lines.append("快照未提供可用现金，资金是否足够待核。")
    if result["max_weight"] is not None:
        lines.append(
            f"你设定的仓位上限为 {result['max_weight']:.2%}。"
            f"按快照计算，距上限还可增加 {result['remaining_to_cap']:,.2f} {currency}。"
        )
        if result["already_above_limit"]:
            lines.append("当前仓位已超过设定上限。")
        elif result["within_limit"] is False:
            lines.append("拟加仓后的仓位超过设定上限。")
        if result["cash_and_cap_headroom"] is not None:
            lines.append(f"同时满足快照现金和设定上限的加仓金额上限为 {result['cash_and_cap_headroom']:,.2f} {currency}。")
    return lines
