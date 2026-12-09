#!/usr/bin/env python3
"""Public stock research with evidence-based local calculations."""
import argparse
import json
import math
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

from berkshire_disclosures import disclosure_review, identity_schema, render_disclosures
from peer_analysis import MIN_PEERS_FOR_DIRECTION, peer_sensitivity, rank_contribution, score_bounds
from quote_snapshot import QuoteSnapshots
from sec_snapshot import SecSnapshots
from signal_monitor import record_check
from source_audit import check_companyfacts, evidence_schema, issuer_key, nonrecurring_receipts, reconcile, render_audit
from value_investing import render_value_review, value_evidence_schema, value_review
from valuation_position import (
    DEFAULT_ENTRY_YIELD, amount, entry_valuation, position_scenarios, render_entry_valuation, render_position,
    render_valuation, valuation_scenarios,
)

ROOT = Path(__file__).resolve().parent
CLI = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
FITTED_MODEL = ROOT / "训练结果-100万条.json"
ANNUAL_VALIDATION = ROOT / "一年期信号验证.json"
HEALTHCARE_ANNUAL_MODEL = ROOT / "训练结果-美股医疗一年期.json"
HEALTHCARE_ANNUAL_CONFIG = ROOT / "美股医疗一年期评分.json"
SEC_CACHE = ROOT / "SEC缓存"
QUOTE_CACHE = ROOT / "行情缓存"
HEALTHCARE_ANNUAL_MODES = ("equal", "legacy")
HEALTHCARE_ANNUAL_LABELS = {"equal": "五因子等权", "legacy": "旧权重", "annual_candidate": "252 日新权重（观察）"}
# Keep the original values for the training scripts' manual benchmark.
FACTORS = dict(cash_quality=("现金流质量", 30), valuation=("估值", 25), growth=("报告营收增长", 20),
               leverage=("财务风险", 20), momentum=("动量", 5))
EQUAL_WEIGHTS = (1 / len(FACTORS),) * len(FACTORS)
DATES = "period_end published_on available_on close_date shares_date shares_available_on".split()
NUMBERS = "ocf capex earnings close shares_m vendor_cap growth net_debt ebitda total_return".split()
PUBLIC = re.compile(r"https://(?:[a-z0-9-]+\.)+(?!local\b|internal\b|localhost\b|test\b|invalid\b)"
                    r"[a-z]{2,63}(?:[/?#][^\s<>]*)?", re.I).fullmatch
CURRENCY = re.compile("[A-Z]{3}").fullmatch
MODEL_SECTORS = ("healthcare", "telecom", "financial", "other", "unknown")
US_EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "NYSEAMERICAN"}
SIGNAL_THRESHOLDS = {"healthcare": (70, 30), "other": (80, 20)}
SIGNAL_POLICY_REVISION = 5
DECISION_ACTIONS = dict(buy="买入", hold="持有", sell="卖出", observe="观望", insufficient="证据不足")
MAX_PEERS = 12
MAX_STANDALONE_LEVERAGE = 3.0
# A reviewed action is enabled only by an explicit None entry.
ACTION_EVIDENCE = {
    "healthcare": {
        "买入": "历史逐期复算中，买入组落后同行。近期换用历史成分股后，优势也转为负值。",
        "卖出": "近期验证中，换用多套同行分组后，卖出组仍可能明显跑赢同行。",
    },
    "other": {
        "买入": "其他非金融行业的合并结果对同行分组敏感，缺少该细分行业稳定的买入验证。",
        "卖出": "其他非金融行业的卖出结果来自行业合并样本，缺少该细分行业独立的卖出验证。",
    },
}

def checked_weights(by_factor, filename):
    if not isinstance(by_factor, dict) or set(by_factor) != set(FACTORS):
        raise ValueError(f"{filename} 的拟合因子与评分器不一致。")
    weights = tuple(by_factor[key] for key in FACTORS)
    if (any(type(weight) not in (int, float) or not 0 <= weight <= 1 for weight in weights)
            or not math.isclose(math.fsum(weights), 1.0, rel_tol=0, abs_tol=1e-9)):
        raise ValueError(f"{filename} 的拟合权重无效，权重应为非负且总和为 1。")
    return weights


def fitted_weights():
    try:
        model = json.loads(FITTED_MODEL.read_text(encoding="utf-8"))
        by_factor = model["weights"]["trained"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"无法读取拟合权重文件 {FITTED_MODEL.name}。") from error
    return checked_weights(by_factor, FITTED_MODEL.name)


def healthcare_annual_mode(row, sector, override, allow_observation_weights=False):
    exchange = row["ticker"].partition(":")[0].upper()
    if sector != "healthcare" or exchange not in US_EXCHANGES or row["quote_currency"] != "USD":
        return None
    mode = override
    if mode is None:
        try:
            mode = json.loads(HEALTHCARE_ANNUAL_CONFIG.read_text(encoding="utf-8"))["active"]
        except FileNotFoundError:
            mode = "equal"
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"无法读取 {HEALTHCARE_ANNUAL_CONFIG.name} 的主评分设置。") from error
    if mode not in HEALTHCARE_ANNUAL_MODES and not (mode == "annual_candidate" and allow_observation_weights):
        raise ValueError(f"{HEALTHCARE_ANNUAL_CONFIG.name} 的 active 须为 equal 或 legacy。")
    return mode


def annual_weight_profiles(close_date, legacy_weights, *, historical=False):
    profiles = {
        "equal": (EQUAL_WEIGHTS, None),
        "legacy": (legacy_weights, None),
    }
    if historical:
        phases = json.loads(FITTED_MODEL.read_text(encoding="utf-8"))["phase_bounds"]
        training_end = next(day(end) for name, _, end in phases if name == "train")
        if day(close_date) <= training_end:
            profiles["legacy"] = (None, "评分日需晚于旧权重的训练标签截止日。")
    try:
        result = json.loads(HEALTHCARE_ANNUAL_MODEL.read_text(encoding="utf-8"))
        candidate = result["prospective_candidate"]
        if result["horizon_sessions"] != 252:
            raise ValueError("持有期不符。")
        latest_label_exit = day(candidate["last_exit"])
        if latest_label_exit == date.max:
            raise ValueError("该文件缺少有效的训练标签截止日。")
        weights = checked_weights(candidate["weights"], HEALTHCARE_ANNUAL_MODEL.name)
        if latest_label_exit >= day(close_date):
            profiles["annual_candidate"] = (None, "评分日需晚于新权重的训练标签截止日。")
        else:
            profiles["annual_candidate"] = (weights, None)
    except (OSError, ValueError, KeyError, TypeError):
        profiles["annual_candidate"] = (None, "未读到可用的 252 日训练权重。")
    return profiles


def healthcare_annual_scoring(mode, close_date, profiles, ranks=None, vectors=None):
    comparison = {}
    for name, (weights, unavailable) in profiles.items():
        item = dict(weights=dict(zip(FACTORS, weights)) if weights else None, score=None)
        if unavailable:
            item["reason"] = unavailable
        elif ranks is not None:
            item["score"] = combine_scores(ranks, weights)["score"]
        elif vectors:
            bounds = score_bounds(vectors[0], vectors[1:], weights)
            if bounds and bounds["high"] - bounds["low"] < 100 - 1e-9:
                item["range"] = {key: bounds[key] for key in ("low", "high")}
        comparison[name] = item
    return dict(horizon_sessions=252, close_date=close_date, active_mode=mode,
                active_score=comparison[mode]["score"], profiles=comparison)


def format_healthcare_annual(scoring):
    active = scoring["active_mode"]
    label = "五因子各 20%" if active == "equal" else HEALTHCARE_ANNUAL_LABELS[active]
    lines = [f"**美股医疗一年期主评分 · {label}**", "",
             "| 方案 | 综合分 |", "|---|---:|"]
    for name, item in scoring["profiles"].items():
        value = item.get("score")
        if value is not None:
            value_text = f"{value:.1f}/100"
        elif "range" in item:
            bound = item["range"]
            value_text = f"{bound['low']:.1f}–{bound['high']:.1f}/100（范围）"
        else:
            value_text = item.get("reason", "需要完整同行样本")
        lines.append(f"| {HEALTHCARE_ANNUAL_LABELS[name]} | {value_text} |")
    lines.extend(["", "报告、提醒和回放采用同一决策规则。三套权重在同一批同行上比较。"])
    return "\n".join(lines)


def schema():
    def record(**fields):
        return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)
    strings = "issuer_id ticker peer_group currency quote_currency return_currency filing quote share_filing".split() + DATES
    live_numbers = ["reported_growth" if key == "growth" else key for key in NUMBERS]
    row = record(**dict.fromkeys(strings, {"type": "string"}), **dict.fromkeys(live_numbers, {"type": ["number", "null"]}),
                 comparable={"type": "boolean"}, share_basis_matches={"type": "boolean"},
                 rank_exclusions=dict(type="array", items=dict(type="string", enum=list(FACTORS))))
    return record(instrument=dict(type="string", enum=["equity", "etf", "other", "unresolved"]),
                  resolved_ticker=dict(type="string"), model_sector=dict(type="string", enum=list(MODEL_SECTORS)),
                  narrative=dict(type="string"), target=dict(anyOf=[row, {"type": "null"}]),
                  peers=dict(type="array", items=row), evidence=evidence_schema(),
                  value_investing=value_evidence_schema(), disclosure_identity=identity_schema())

def day(value):
    try:
        return date.fromisoformat(value) if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) else date.max
    except (ValueError, TypeError):
        return date.max

def ratio(a, b):
    value = a / b if a is not None and (b or 0) > 0 else None
    return value if value is not None and math.isfinite(value) else None

def assess(row, cutoff, return_currency):
    end, published, usable, close, shares, shares_usable = (day(row[k]) for k in DATES)
    ocf, capex, earnings, price, count, vendor, growth, debt, ebitda, returns = (
        row[k] if type(row[k]) in (int, float) and abs(row[k]) <= 1e20 else None for k in NUMBERS)
    financial = end <= published <= cutoff and CURRENCY(row["currency"]) and PUBLIC(row["filing"])
    quoted = (0 <= (cutoff - close).days <= 7 and (price or 0) > 0 and CURRENCY(row["quote_currency"])
              and PUBLIC(row["quote"]))
    shares_ok = (row["share_basis_matches"] and PUBLIC(row["share_filing"]) and (count or 0) > 0
                 and shares <= shares_usable <= close and (close - shares).days <= 366)
    fcf = ocf - capex if financial and ocf is not None and capex is not None and capex >= 0 else None
    cap = price * count if quoted and shares_ok else None
    conflict = cap is not None and (vendor or 0) > 0 and abs(cap / vendor - 1) > .05
    timed = financial and quoted and published <= usable <= close
    matched = cap if timed and not conflict and row["currency"] == row["quote_currency"] else None
    yields, leverage = ratio(fcf, matched), ratio(debt, ebitda) if timed else None
    returns_ok = quoted and row["return_currency"] == return_currency and CURRENCY(return_currency)
    momentum = returns if returns_ok and returns is not None and returns >= -100 else None
    ranks = (ratio(fcf, earnings) if timed else None, yields, growth if timed else None,
             -leverage if leverage is not None else None, momentum)
    return fcf, cap, conflict, yields, ratio(matched, earnings), bool(quoted), [
        None if key in row["rank_exclusions"] else value for key, value in zip(FACTORS, ranks)]

def percentile(target, peers):
    return 100 * sum(rank_contribution(target, peer) for peer in peers) / len(peers)


def combine_scores(ranks, weights):
    return dict(score=min(100.0, math.fsum(rank * weight for rank, weight in zip(ranks, weights))),
                equal_score=math.fsum(ranks) / len(ranks))


def score(group, *, annual_mode=None, historical=False):
    def listing(row):
        return row["ticker"].upper().replace("-", ".")
    def market(row):
        exchange = re.sub("[^A-Z]", "", listing(row).partition(":")[0])
        return "US" if exchange in US_EXCHANGES else exchange

    target, first = group[0]
    target_issuer = issuer_key(target)
    legacy_weights = fitted_weights()
    profiles = annual_weight_profiles(target["close_date"], legacy_weights, historical=historical) if annual_mode else {}
    weights = profiles[annual_mode][0] if annual_mode else legacy_weights
    if not (target_issuer and target["comparable"] and first[-2]):
        observation = healthcare_annual_scoring(annual_mode, target["close_date"], profiles) if annual_mode else None
        return "目标身份、同行口径或行情日期未核齐，评分条件未满足。", None, observation
    peer_group = target.get("peer_group", "").strip().casefold()
    peers = [(issuer_key(r), r, v) for r, v in group[1:] if r["comparable"] and v[-2]
             and r["close_date"] == target["close_date"] and market(r) == market(target)
             and r.get("peer_group", "").strip().casefold() == peer_group
             and r.get("quote_currency") == target.get("quote_currency")]
    issuers = [key for key, _, _ in peers]
    listings = [listing(r) for _, r, _ in peers]
    eligible = [group[0], *((r, v) for key, r, v in peers if key and key != target_issuer
                            and listing(r) != listing(target) and issuers.count(key) == 1
                            and listings.count(listing(r)) == 1)]
    vectors = [v[-1] for _, v in eligible]
    complete = [v for v in vectors if None not in v]
    common = len(complete) >= 3 and None not in vectors[0]
    result = None
    table, scores = ["| 因子 | 分数 | 有效样本 | 权重 |", "|---|---:|---:|---:|"], []
    for (label, _), weight, (target_value, *others) in zip(FACTORS.values(), weights or (None,) * len(FACTORS),
                                                         zip(*(complete if common else vectors))):
        valid = [p for p in others if p is not None]
        rank = percentile(target_value, valid) if target_value is not None and len(valid) >= 2 else None
        scores.append(rank)
        weight_text = f"{weight:.2%}" if weight is not None else "—"
        table.append(f"| {label} | {f'{rank:.1f}' if rank is not None else '待评'} | {len(valid)+(target_value is not None)} | {weight_text} |")
    summary = "五因子综合分需要至少三家（含目标）的完整共同样本。"
    if common and weights is not None:
        identities = {r["ticker"]: issuer_key(r) for r, v in eligible if None not in v[-1]}
        tickers = list(identities)
        sensitivity = peer_sensitivity(complete[0], list(zip(tickers[1:], complete[1:])), weights)
        result = dict(**combine_scores(scores, weights), **sensitivity, peers=tickers,
                      peer_issuers=identities,
                      active_mode=annual_mode,
                      peer_group=target.get("peer_group", "").strip(),
                      weights=dict(zip(FACTORS, weights)))
        summary = f"完整同行 {len(complete)-1} 家。"
        if annual_mode is None:
            summary = (f"拟合权重 **{result['score']:.1f}/100**，等权 **{result['equal_score']:.1f}/100**，" + summary)
        if not sensitivity["peer_coverage"]["sufficient"] or not peer_group:
            summary += " 同行覆盖或细分行业定义不足，评分供观察。"
    elif common:
        summary = "所选权重在该日期尚不可用。"
    elif annual_mode is None:
        bounds = score_bounds(vectors[0], vectors[1:], weights)
        if bounds is not None and bounds["high"] - bounds["low"] < 100 - 1e-9:
            summary += (
                f"\n\n按已核实的因子和 {bounds['peer_count']} 家同行，"
                f"原权重下的可行分数范围为 **{bounds['low']:.1f}–{bounds['high']:.1f}/100**。"
                "区间按缺失项目的所有可能排名计算，仅用于研究。"
            )
    sources = [f"- {r['ticker']} [行情](<{r['quote']}>)" + (f" [财报](<{r['filing']}>)" if PUBLIC(r["filing"]) else "")
               for r, _ in eligible]
    observation = None
    if annual_mode:
        observation = healthcare_annual_scoring(annual_mode, target["close_date"], profiles,
                                                ranks=scores if common else None, vectors=vectors)
        observation["peer_issuers"] = result["peer_issuers"] if result else {}
        basis = "得分表示本组同行中的相对位置。范围按缺失项目的所有可能排名计算。"
    else:
        basis = "权重来自百万条美股非金融历史样本。得分表示本组同行中的相对位置。"
    return "\n".join([f"比较日 {target['close_date']}。", "", *table, "", summary, basis, "", *sources]), result, observation


def threshold_action(sector, ranking, cash_flow, growth, mode=None):
    high, low = SIGNAL_THRESHOLDS[sector]
    weighted, equal = ranking["score"], ranking["equal_score"]
    label = HEALTHCARE_ANNUAL_LABELS.get(mode, "拟合权重")
    if weighted >= high and equal >= 50 and cash_flow > 0 and growth > 0:
        return "买入", f"{label}评分达到 {high} 分，等权至少 50 分，且 TTM 自由现金流和报告营收同比均为正。"
    weaknesses = "、".join(label for label, applies in (
        ("TTM 自由现金流非正", cash_flow <= 0), ("报告营收同比下滑", growth < 0)) if applies)
    if weighted <= low and equal <= 50 and weaknesses:
        return "卖出", f"{label}评分在 {low} 分及以下，等权至多 50 分，且出现{weaknesses}。"
    return "持有", "目前未达到候选买入或卖出的评分和财务条件。"


def screen_signal(report, ranking, cash_flow):
    """Apply the original threshold rules for historical replay."""
    ticker = report["resolved_ticker"]
    row = report["target"] or {}
    sector = report.get("model_sector", "unknown")
    sources = [row[key] for key in ("filing", "quote", "share_filing") if PUBLIC(row.get(key, ""))]
    signal = dict(ticker=ticker, action="持有", qualified=False, close_date=row.get("close_date"),
                  sector=sector, score=None, equal_score=None, peers=[], sources=sources)
    if ranking:
        signal.update(ranking)
    if report["instrument"] != "equity" or not row:
        return dict(signal, reason="现有模型按个股打分。身份或类型待确认时继续观望。")
    exchange = re.sub("[^A-Z]", "", ticker.partition(":")[0].upper())
    if exchange not in US_EXCHANGES or row.get("quote_currency") != "USD":
        return dict(signal, reason="该挂牌市场缺少这套模型的实测依据，继续观望。")
    if sector == "telecom":
        return dict(signal, reason="通信股的买卖筛选在留出测试中表现不稳定，继续观察公开基本面。")
    if sector not in SIGNAL_THRESHOLDS:
        return dict(signal, reason="该行业或行业口径未通过现有模型的适用性核对，继续观望。")
    if ranking is None:
        return dict(signal, reason="需要至少三家同日收盘、五项数据齐全的可比发行人。")
    action, reason = threshold_action(sector, ranking, cash_flow, row["reported_growth"], ranking.get("active_mode"))
    return dict(signal, action=action, reason=reason, qualified=True)


def operation_signal(report, ranking, cash_flow, audit=None, position=None, value=None):
    signal = screen_signal(report, ranking, cash_flow)
    sector = signal["sector"]
    candidate = signal["action"]
    signal.update(policy_revision=SIGNAL_POLICY_REVISION, candidate_action=candidate,
                  peer_stable=None, action="持有")
    if not signal["qualified"]:
        return signal
    growth = report["target"]["reported_growth"]
    checks = [
        dict(check, action=threshold_action(sector, check, cash_flow, growth, ranking.get("active_mode"))[0])
        for check in ranking.get("peer_checks", [])
    ]
    signal["peer_checks"] = checks
    if checks:
        signal["peer_stable"] = all(check["action"] == candidate for check in checks)
    messages = [signal["reason"]]
    if not checks:
        messages.append("至少要有三家完整同行，才可逐个移除同行复算。")
    elif not signal["peer_stable"]:
        flipped = [check["omitted"] for check in checks if check["action"] != candidate]
        messages.append(f"移除同行的 {len(flipped)}/{len(checks)} 种组合会改变候选方向，如 {'／'.join(flipped[:3])}。")
    else:
        messages.append(f"移除同行的 {len(checks)} 种组合中，候选方向一致。")
    if candidate != "持有":
        evidence = ACTION_EVIDENCE.get(sector, {}).get(candidate, "该方向缺少这个行业的独立验证。")
        coverage_ok = ranking.get("peer_coverage", {}).get("sufficient") and ranking.get("peer_group")
        audit_ok = bool(audit and audit["components"]) and all(
            item["status"] == "reconciled" for item in audit["components"].values()
        )
        position_ok = candidate != "买入" or position_allows_increase(position)
        value_ok = candidate != "买入" or value is None or value["status"] == "passed"
        if not coverage_ok:
            messages.append(f"方向信号需要至少 {MIN_PEERS_FOR_DIRECTION} 家完整同行和清楚的细分行业定义。")
        if not audit_ok:
            messages.append("方向信号所需的关键披露项目尚未全部复算。")
        if not position_ok:
            messages.append("已提供的快照显示可用现金不足或达到仓位约束。")
        if not value_ok:
            messages.append(value["reason"])
        if evidence is not None:
            messages.append(evidence)
        elif signal["peer_stable"] and coverage_ok and audit_ok and position_ok and value_ok:
            signal["action"] = candidate
            if candidate == "卖出":
                messages.append("卖出信号适用于已有仓位。")
        if signal["action"] == "持有":
            messages.insert(0, f"评分触发候选{candidate}，当前观察。")
    return dict(signal, reason="".join(messages))


def position_allows_increase(position):
    position = position or {}
    return (position.get("within_limit") is not False and position.get("already_above_limit") is not True
            and position.get("cash_sufficient") is not False)


def decision(action, method, reason, *, label=None, confidence="fundamental"):
    return dict(action=action, label=label or DECISION_ACTIONS[action], method=method,
                reason=reason, confidence=confidence)


def apply_decision(signal, result):
    signal["peer_action"] = signal["action"]
    signal["peer_reason"] = signal["reason"]
    signal["peer_qualified"] = signal["qualified"]
    signal["action"] = DECISION_ACTIONS[result["action"]]
    signal["reason"] = result["reason"]
    signal["qualified"] = result["confidence"] != "unverified"
    signal["decision"] = result
    signal["research_decision"] = dict(action=result["label"], method=result["method"], reason=result["reason"])


def research_decision(signal, cutoff, *, row=None, assessment=None, audit=None, entry=None,
                      fcf_deduction=0, position=None, value=None):
    """Give a company-level research decision when no directional peer signal is verified."""
    position = position or {}
    has_position = None
    if position.get("status") == "ready" and 0 <= (cutoff - day(position["as_of"])).days <= 7:
        has_position = position["position_value"] > 0

    if signal["action"] == "买入":
        choice = "分批加仓" if has_position else "分批买入"
        return decision("buy", "同行模型", signal["reason"], label=choice, confidence="verified")
    if signal["action"] == "卖出" and has_position is not False:
        return decision("sell", "同行模型", signal["reason"], label="复核减仓", confidence="verified")
    if row is None:
        return decision("insufficient", "资料核对", signal["reason"], confidence="unverified")
    if signal["sector"] in {"financial", "unknown"}:
        return decision("insufficient", "财报复核", "此类业务需使用适用的资本和盈利指标。",
                        confidence="unverified")

    checks = audit["components"]
    reconciled = {metric for metric, item in checks.items() if item["status"] == "reconciled"}
    cash_flow, _, _, _, _, quoted, _ = assessment
    method = "公司基本面"
    if (cash_flow is None or not {"ocf", "capex"} <= reconciled or not issuer_key(row)
            or not quoted or not 0 <= (cutoff - day(row["period_end"])).days <= 270
            or not day(row["published_on"]) <= day(row["available_on"]) <= day(row["close_date"])):
        return decision("insufficient", method, "待核对可用于该报价时点的财报、现金流或有效报价。",
                        confidence="unverified")

    cash_flow -= fcf_deduction
    growth = row["reported_growth"]
    growth_known = type(growth) in (int, float) and math.isfinite(growth)
    if cash_flow <= 0:
        if growth_known and growth < 0 and has_position is not False:
            return decision("sell", method, "过去十二个月自由现金流非正，报告营收同比下降。", label="复核减仓")
        return decision("observe", method, "自由现金流非正，等经营现金流与资本开支改善。")

    hold_action = "observe" if has_position is False else "hold"
    hold_label = {None: "已有仓位可持有，暂不加仓", True: "持有，暂不加仓", False: "观望"}[has_position]
    if entry["status"] == "ready" and not entry["meets_yield"]:
        note = (f"现金流为正，按估值口径计算的自由现金流收益率 {entry['current_yield']:.2%}，"
                f"低于本次 {entry['required_yield']:.2%} 的研究假设。")
        return decision(hold_action, method, note, label=hold_label)
    exclusions = set(row["rank_exclusions"])
    leverage = ratio(row["net_debt"], row["ebitda"])
    if (entry["status"] != "ready" or not {"net_debt", "shares_m"} <= reconciled
            or not growth_known or leverage is None
            or exclusions & {"growth", "leverage"} or ("cash_quality" in exclusions and fcf_deduction <= 0)):
        return decision("insufficient", method, "现金流为正。待核对持续增长、现金流口径、估值与债务。",
                        confidence="unverified")
    if growth <= 0 or leverage > MAX_STANDALONE_LEVERAGE:
        return decision(hold_action, method, "营收增长或净债务/EBITDA 未达到追加门槛。", label=hold_label)
    if not position_allows_increase(position):
        return decision(hold_action, method, "已达到估值条件，当前快照的现金或仓位上限限制追加。",
                        label=hold_label)
    if value is not None and value["status"] != "passed":
        if value.get("assessment") == "insufficient":
            return decision("insufficient", "巴菲特价值投资复核", value["reason"], confidence="unverified")
        return decision(hold_action, "巴菲特价值投资复核", value["reason"], label=hold_label)
    # A consistently weak rank on a sufficiently broad cohort can veto a
    # fundamental entry. A thin cohort cannot determine the action on its own.
    peer_checks = signal.get("peer_checks", [])
    if (signal.get("active_mode") in HEALTHCARE_ANNUAL_LABELS and signal.get("score") is not None
            and signal["score"] < 50 and signal.get("peer_coverage", {}).get("sufficient")
            and signal.get("peer_group") and peer_checks and all(check["score"] < 50 for check in peer_checks)):
        return decision(hold_action, "公司基本面与同行评分",
                        "估值通过，但主权重得分低于同行中位线，移除同行后仍一致。", label=hold_label)
    choice = "可考虑分批加仓" if has_position is True else "可考虑分批买入"
    note = (f"已达到 {entry['required_yield']:.2%} 的研究估值条件，报告营收增长，"
            f"净债务/EBITDA 为 {leverage:.1f} 倍。")
    if has_position is None:
        note += "已有仓位可按分批加仓评估，金额取决于实际可用现金和仓位。"
    if value is not None:
        method = "公司基本面与价值投资复核"
        note += value["reason"]
    return decision("buy", method, note, label=choice)


def annual_evidence(ticker, sector):
    exchange = re.sub("[^A-Z]", "", ticker.upper().partition(":")[0])
    if exchange not in US_EXCHANGES:
        return None, "一年期回测的适用范围是美股，本挂牌缺少对应市场验证。"
    if sector not in {"healthcare", "telecom"}:
        return None, "一年期回测尚未按这只股票的细分行业提供独立结果。"
    try:
        archive = json.loads(ANNUAL_VALIDATION.read_text(encoding="utf-8"))
        summary = archive["walk_forward"]["summary"][sector]["complete_cohorts"]
        average = summary["average_per_window"]
        result = dict(sessions=archive["horizon_sessions"], windows=summary["non_overlapping_windows"],
                      versus_equal_factors=average["fitted_minus_equal_factor_gross"],
                      versus_peers_after_50bps=average["cost_sensitivity"]["50"]["fitted_net_minus_peer_gross"])
    except (OSError, ValueError, TypeError, KeyError):
        return None, "一年期验证文件暂不可用。"
    text = (f"美股同类历史回放采用 {result['sessions']} 个交易日，{result['windows']} 个互不重叠窗口。"
            f"按每期拟合分选股，平均相对等权因子 {100 * result['versus_equal_factors']:+.2f} 个百分点。"
            f"假设往返成本 0.50%，相对等权同行毛收益 {100 * result['versus_peers_after_50bps']:+.2f} 个百分点。"
            "结果基于行业回放，个股未来收益仍待验证。")
    return result, text


def render_result(report, cutoff, ticker="", *, portfolio=None, add_amount=None, max_weight=None,
                  sec_facts=None, sec_peer_facts=None, sec_provenance=None, quote_checks=None,
                  entry_yield=None, fcf_deduction=None, healthcare_annual_weights=None,
                  allow_observation_weights=False, require_industry=True):
    narrative, row = report["narrative"].strip(), report["target"]
    if not any(PUBLIC(url) for url in re.findall(r"https://[^\s<>)\]]+", narrative)):
        raise ValueError("AI 未提供可追溯的公开来源，本次报告未保存。")
    resolved = report["resolved_ticker"].upper().replace("-", ".")
    if report["instrument"] == "unresolved":
        signal = operation_signal(report, None, None)
        apply_decision(signal, research_decision(signal, cutoff))
        return "**挂牌待确认。**\n\n" + narrative + format_signal(signal), signal
    requested = ticker.upper().replace("-", ".")
    resolved_for_request = resolved if ":" in requested else resolved.rsplit(":", 1)[-1]
    if requested and resolved_for_request != requested:
        raise ValueError(f"返回的挂牌与 {ticker} 不符，本次报告未保存。")
    if report["instrument"] != "equity" or row is None:
        signal = operation_signal(report, None, None)
        apply_decision(signal, research_decision(signal, cutoff))
        return narrative + format_signal(signal), signal
    if resolved != row["ticker"].upper().replace("-", "."):
        raise ValueError("正文与复算数据的证券代码不一致，本次报告未保存。")
    audit = reconcile(row, report.get("evidence", []), PUBLIC, sec_facts=sec_facts, cutoff=cutoff)
    if sec_provenance:
        audit["sec_provenance"] = sec_provenance
    quote_checks = quote_checks or {}
    if quote_checks:
        audit["quote_checks"] = quote_checks
    conflicted = [metric for metric, item in audit["components"].items() if item["status"] == "conflict"]
    conflicted.extend(metric for metric, item in audit["sec_companyfacts"].items() if item["status"] == "different")
    price_conflicts = quote_conflicts(quote_checks.get(row["ticker"]))
    calc_row = dict(row, **(dict.fromkeys(conflicted) | price_conflicts))
    peers, peer_checks = [], {}
    for peer in report["peers"][:MAX_PEERS]:
        facts = (sec_peer_facts or {}).get(issuer_key(peer))
        checks = check_companyfacts(peer, facts, cutoff) if facts is not None else {}
        invalid = {key: None for key, check in checks.items() if check["status"] == "different"}
        invalid.update(quote_conflicts(quote_checks.get(peer["ticker"])))
        if checks:
            peer_checks[peer["ticker"]] = checks
        peers.append(dict(peer, **invalid))
    if peer_checks:
        audit["sec_peer_checks"] = peer_checks
    group = [(r, assess(dict(r, growth=r.get("reported_growth")), cutoff, row["return_currency"]))
             for r in [calc_row, *peers]]
    fcf, cap, conflict, yields, pe, quoted, _ = group[0][1]
    lines = [
        f"- TTM 自由现金流 **{fcf:,.2f} 百万 {row['currency']}**，{row['ocf']:,.2f} − {row['capex']:,.2f}，截至 {row['period_end']}。 [财报](<{row['filing']}>)" if fcf is not None else "",
        f"- {row['close_date']} 常规收盘 **{row['close']:g} {row['quote_currency']}**。 [行情](<{row['quote']}>)" if quoted else "",
        f"- 估算市值 **{cap:,.2f} 百万 {row['quote_currency']}**，使用 {row['shares_date']} 的 {row['shares_m']:,.3f} 百万股。 [股本](<{row['share_filing']}>)" if cap is not None else "",
        f"- TTM FCF 收益率 **{yields:.1%}**。" if yields is not None else "- FCF 收益率待核。" + ("复算与行情商市值差逾 5%。" if conflict else "现金流、股本、币种或日期待核。"),
        f"- TTM 报告口径市盈率 **{pe:.1f} 倍**。" if pe is not None else "",
    ]
    annual_mode = healthcare_annual_mode(row, report.get("model_sector"), healthcare_annual_weights, allow_observation_weights)
    ranking_text, ranking, annual_scoring = score(group, annual_mode=annual_mode, historical=allow_observation_weights)
    valuation = valuation_scenarios(calc_row, group[0][1])
    receipt = nonrecurring_receipts(calc_row, report.get("evidence", []), PUBLIC)
    deduction_source = None
    if fcf_deduction is None and receipt and receipt["status"] == "ready":
        fcf_deduction = receipt["value_m"]
        deduction_source = receipt["source"]
    if fcf_deduction is None and receipt and receipt["status"] == "invalid":
        entry = dict(status="unavailable", reason="先核对一次性现金收款的金额、期间及披露来源。")
    elif report.get("model_sector", "unknown") in {"financial", "unknown"}:
        entry = dict(status="unavailable", reason="当前业务需要使用适用的资本和盈利指标。")
    else:
        entry = entry_valuation(valuation, calc_row, entry_yield or DEFAULT_ENTRY_YIELD, fcf_deduction or 0,
                                deduction_source=deduction_source)
    position = position_scenarios(portfolio, resolved, cutoff, add_amount=add_amount, max_weight=max_weight)
    value = None
    if annual_mode:
        cash_entry = entry
        if receipt and (receipt["status"] == "invalid" or (fcf_deduction or 0) < receipt["value_m"]):
            cash_entry = dict(status="unavailable")
        value = value_review(report.get("value_investing"), calc_row, audit, cash_entry, PUBLIC, cutoff,
                             require_industry=require_industry)
    recognized_fcf = fcf - (fcf_deduction or 0) if fcf is not None else None
    signal = operation_signal(report, ranking, recognized_fcf, audit=audit, position=position, value=value)
    annual, annual_text = annual_evidence(resolved, signal["sector"])
    signal.update(source_audit=audit, valuation=valuation, annual_validation=annual, entry_valuation=entry)
    selected_profile = annual_scoring["profiles"][annual_mode] if annual_mode else None
    if selected_profile and not selected_profile["weights"]:
        result = decision("insufficient", "历史回放", selected_profile["reason"], confidence="unverified")
    else:
        result = research_decision(signal, cutoff, row=calc_row, assessment=group[0][1], audit=audit, entry=entry,
                                   fcf_deduction=fcf_deduction or 0, position=position, value=value)
    apply_decision(signal, result)
    if value is not None:
        signal["value_investing_review"] = value
    berkshire = disclosure_review(row, report.get("disclosure_identity"), cutoff)
    if berkshire is not None:
        signal["berkshire_disclosures"] = berkshire
    if portfolio is not None:
        signal["position"] = position
    if annual_scoring:
        signal["healthcare_annual_scoring"] = annual_scoring
        ranking_text = format_healthcare_annual(annual_scoring) + "\n\n" + ranking_text
        annual_text = ("以下为原始排名策略的历史对照。当前完整决策规则仍需另行验证。\n\n" + annual_text
                       + f"\n\n[直接用 252 日标签训练的排名对照结果](<{HEALTHCARE_ANNUAL_MODEL}>)")
    headline = ("部分数字的来源或口径存在冲突，相关数据已暂停参与估值与评分。\n\n"
                if conflicted or price_conflicts else "")
    parts = [format_signal(signal).strip(), "", headline + narrative, "", "## 复算与证据",
             *filter(None, lines), "", *render_audit(audit), *render_sec_summary(sec_provenance, peer_checks),
             *render_quote_summary(quote_checks, row["ticker"]),
             "", "## 同行评分", "", ranking_text, "", *render_valuation(valuation),
             "", *render_entry_valuation(entry), *render_value_review(value),
             *render_disclosures(berkshire),
             "", "## 一年期验证", "", annual_text, "", *render_position(position)]
    return "\n".join(parts) + "\n", signal


def format_signal(signal):
    checks = signal.get("peer_checks", [])
    score_range = ""
    if checks:
        scores = [check["score"] for check in checks]
        size = "一家或两家" if signal.get("peer_coverage", {}).get("pair_removals") else "一家"
        label = "主权重评分"
        score_range = f" 逐次移除{size}同行时{label}为 {min(scores):.1f}–{max(scores):.1f}/100。"
    result = signal["decision"]
    return f"\n\n**研究结论 · {result['label']}**\n\n{result['method']}。{result['reason']}{score_range}\n"


def render(report, cutoff, ticker=""):
    return render_result(report, cutoff, ticker)[0]


def render_sec_summary(provenance, peer_checks):
    if not provenance:
        return []
    target = provenance["target"]
    label = {
        "fetched": "已读取本次 SEC 数据", "cache_hit": "已读取本地 SEC 快照",
        "cached_fallback": "已使用上一次 SEC 快照", "fetched_without_cache": "已读取 SEC 数据，快照未保存",
        "manual": "已读取本次提供的 SEC 快照", "not_supported": "此挂牌的报表口径由原披露复核",
        "issuer_unverified": "尚需验证 SEC 发行人身份", "unavailable": "本次未取得 SEC 原始数据",
    }
    target_status = label.get(target.get("status"), "尚无 SEC 核验状态")
    if target.get("reason") == "contact_required":
        target_status += "，可配置 STOCK_RESEARCH_SEC_CONTACT 开启直接读取"
    lines = [f"- 目标 SEC 数据。{target_status}。"]
    if provenance["peers"]:
        different = sum(any(check["status"] == "different" for check in checks.values())
                        for checks in peer_checks.values())
        matched = sum(any(check["status"] == "matched" for check in checks.values())
                      for checks in peer_checks.values())
        lines.append(f"- {len(provenance['peers'])} 家同行中，{matched} 家至少一项与 SEC 披露一致，"
                     f"{different} 家存在数值冲突。冲突项已暂停评分。")
    return lines


def sec_inputs(report, snapshots, manual=None):
    row = report.get("target")
    target, provenance = manual, dict(target=dict(status="manual"), peers={})
    if snapshots is None or not row or report["instrument"] != "equity":
        return target, {}, None
    if target is None:
        target, provenance["target"] = snapshots.get(row)
    peer_facts = {}
    sec_peers = [peer for peer in report["peers"][:MAX_PEERS] if peer.get("comparable")]
    for peer in sec_peers:
        payload, detail = snapshots.get(peer)
        provenance["peers"][peer["ticker"]] = detail
        issuer = issuer_key(peer)
        if payload is not None and issuer:
            peer_facts[issuer] = payload
    return target, peer_facts, provenance


def quote_inputs(report, snapshots, cutoff):
    if snapshots is None or not report.get("target") or report["instrument"] != "equity":
        return {}
    rows = [report["target"], *(peer for peer in report["peers"][:MAX_PEERS] if peer.get("comparable"))]
    unique = {row["ticker"]: row for row in reversed(rows)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        checks = pool.map(lambda row: snapshots.get(row, cutoff), unique.values())
        return dict(zip(unique, checks))


def quote_conflicts(checks):
    different = {field for field, check in (checks or {}).items()
                 if isinstance(check, dict) and check.get("status") == "different"}
    conflicts = {}
    if different & {"listing", "close", "currency"}:
        conflicts["close"] = None
    if "share_basis" in different:
        conflicts["share_basis_matches"] = False
    if "total_return" in different:
        conflicts["total_return"] = None
    return conflicts


def render_quote_summary(checks, ticker):
    if not checks:
        return []
    target = checks.get(ticker, {})
    status = target.get("close", {}).get("status")
    text = {"matched": "常规时段收盘价已核对。", "different": "收盘价存在冲突，暂缓估值。",
            "unavailable": "本次无法独立核对常规收盘价。"}.get(status, "本次没有独立收盘价结果。")
    if "close" in quote_conflicts(target) and status != "different":
        text = "挂牌、报价币种或收盘价存在冲突，暂缓估值。"
    source = target.get("source")
    link = f" [行情来源](<{source}>)" if source and PUBLIC(source) else ""
    others = [check for name, check in checks.items() if name != ticker]
    total = sum(check.get("close", {}).get("status") == "matched" for check in others)
    return [f"- 独立行情核验。{text}{link}", f"- 同行常规收盘价匹配 {total}/{len(others)}。"]


def save_snapshot(path, ticker, now, cutoff, data, signal, evidence_inputs, quote_checks):
    target_facts, peer_facts, provenance = evidence_inputs
    close_date = signal.get("close_date")
    snapshot = dict(schema_version=1, as_of=close_date if day(close_date) != date.max else cutoff.isoformat(),
                    observed_at=now.isoformat(), report=data, sec_facts=target_facts,
                    sec_peer_facts=peer_facts, sec_provenance=provenance, quote_checks=quote_checks)
    path.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = path / f"{ticker.replace(':', '-')}-{stamp}.json"
    with tempfile.NamedTemporaryFile(dir=path, prefix=".snapshot-", delete=False, mode="w", encoding="utf-8") as out:
        draft = Path(out.name)
        try:
            json.dump(snapshot, out, ensure_ascii=False, separators=(",", ":"))
            out.close()
            draft.replace(destination)
        finally:
            draft.unlink(missing_ok=True)


def run(ticker, as_of):
    cli = str(CLI) if CLI.is_file() else "codex"
    workflow = (ROOT / "stock-research/SKILL.md").read_text(encoding="utf-8")
    prompt = f"研究 {ticker}，查询截止时刻 {as_of.isoformat()}。仅用公开网页，按 JSON Schema 返回中文结果。\n\n{workflow}"
    with tempfile.TemporaryDirectory(prefix="stock-research-") as directory:
        schema_file, response = (Path(directory) / name for name in ("schema.json", "response.json"))
        schema_file.write_text(json.dumps(schema()), encoding="utf-8")
        cmd = [cli, "--search", "-a", "never", "exec", "--ignore-user-config", "--ephemeral",
               "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never",
               "--output-schema", str(schema_file), "-o", str(response), "-"]
        proc = subprocess.run(cmd, input=prompt, text=True, cwd=directory, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=420)
        if proc.returncode:
            raise ValueError(f"Codex 退出码 {proc.returncode}。\n" + "\n".join(proc.stderr.splitlines()[-4:]))
        return json.loads(response.read_text(encoding="utf-8"))

def main():
    parser = argparse.ArgumentParser(
        description="按股票代码生成中文公开资料研究报告。",
        epilog=("仓位快照示例字段为 ticker、as_of、currency、net_assets、position_value、available_cash。"
                "填写同一基础币种的金额和 YYYY-MM-DD 日期。空仓时 position_value 填 0。"),
    )
    parser.add_argument("ticker", nargs="?")
    parser.add_argument("--report-dir", type=Path, default=ROOT / "报告")
    parser.add_argument("--input-json", type=Path, help="使用已核实的公开资料 JSON 跳过联网收集。")
    parser.add_argument("--as-of", type=date.fromisoformat, help="公开资料 JSON 的评分日期 YYYY-MM-DD，默认本地今天。")
    parser.add_argument("--signal-only", action="store_true", help="输出机器可读的操作信号。")
    parser.add_argument("--monitor-state", type=Path, help="定时检查的状态文件，与 --signal-only 一起使用。")
    parser.add_argument("--sec-facts", type=Path, help="可选的 SEC Company Facts 原始 JSON，用于独立复算现金流和股数。")
    parser.add_argument("--sec-cache", type=Path, help="SEC 快照目录；离线输入时仅从此目录复核。")
    parser.add_argument("--quote-cache", type=Path, help="独立行情快照目录；离线输入时仅从此目录复核。")
    parser.add_argument("--snapshot-dir", type=Path, help="保存本次公开输入供未来回放，限在线采集。")
    parser.add_argument("--legacy-value-evidence", action="store_true", help="按旧口径读取没有细分行业证据的离线档案。")
    parser.add_argument("--portfolio", type=Path, help="本地组合快照 JSON，用于估算仓位及加仓限制。")
    parser.add_argument("--add-amount", type=float, help="按组合基础币种计算的拟加仓金额。")
    parser.add_argument("--max-weight", type=float, help="由你设定的单股仓位比例上限，例如 0.10 表示 10%%。")
    parser.add_argument("--entry-yield", type=float, help="用于测算加仓复核价的自由现金流收益率，默认 0.05（5%%）。")
    parser.add_argument("--fcf-deduction", type=float,
                        help="手动覆盖一次性现金收款金额，单位为财报币种的百万，依据原财报填写。")
    parser.add_argument("--healthcare-annual-weights", choices=HEALTHCARE_ANNUAL_MODES,
                        help="仅本次覆盖美股医疗一年期评分 (equal 为等权，legacy 为旧权重)。")
    args = parser.parse_args()
    if args.monitor_state and not args.signal_only:
        parser.error("--monitor-state 需要 --signal-only。")
    if args.as_of and not args.input_json:
        parser.error("--as-of 需要对应日期的 --input-json。")
    if args.snapshot_dir and args.input_json:
        parser.error("--snapshot-dir 需要本次在线采集的证据。")
    if args.legacy_value_evidence and not args.input_json:
        parser.error("--legacy-value-evidence 只用于已有离线档案。")
    if not args.portfolio and (args.add_amount is not None or args.max_weight is not None):
        parser.error("测算仓位需要 --portfolio 提供组合净资产和单股市值。")
    if args.entry_yield is not None and not (amount(args.entry_yield, maximum=1.0) and args.entry_yield > 0):
        parser.error("--entry-yield 须大于 0 且不超过 1，例如 0.05。")
    if args.fcf_deduction is not None and not amount(args.fcf_deduction):
        parser.error("--fcf-deduction 须为非负金额，单位为百万。")
    try:
        data = json.loads(args.input_json.read_text(encoding="utf-8")) if args.input_json else None
        ticker = (args.ticker or (data["resolved_ticker"] if data else input("输入股票代码（例如 MDT、ASX:TLS）："))).strip().upper()
        if (not ticker and not args.input_json) or (ticker and not re.fullmatch(r"(?:[A-Z][A-Z0-9]{1,9}:)?[A-Z0-9]{1,12}(?:[.-][A-Z0-9]{1,10})?", ticker)):
            raise ValueError("请输入有效的股票代码，例如 MDT 或 TSX:CS。")
        now = datetime.now().astimezone()
        if data is None:
            if not args.signal_only:
                print(f"正在核对 {ticker} 的财报、行情和股本……", flush=True)
            data = run(ticker, now)
        portfolio = json.loads(args.portfolio.read_text(encoding="utf-8")) if args.portfolio else None
        manual_facts = json.loads(args.sec_facts.read_text(encoding="utf-8")) if args.sec_facts else None
        snapshots = None
        if not args.input_json or args.sec_cache:
            snapshots = SecSnapshots(args.sec_cache or SEC_CACHE, allow_network=not args.input_json,
                                     contact=os.environ.get("STOCK_RESEARCH_SEC_CONTACT"))
        evidence_inputs = sec_inputs(data, snapshots, manual_facts)
        verified_facts, verified_peers, provenance = evidence_inputs
        cutoff = args.as_of or now.date()
        quotes = None
        if not args.input_json or args.quote_cache:
            quotes = QuoteSnapshots(args.quote_cache or QUOTE_CACHE, allow_network=not args.input_json)
        quote_checks = quote_inputs(data, quotes, cutoff)
        evaluation = dict(sec_facts=verified_facts, sec_peer_facts=verified_peers, sec_provenance=provenance,
                          quote_checks=quote_checks,
                          healthcare_annual_weights=args.healthcare_annual_weights,
                          require_industry=not args.legacy_value_evidence)
        body, signal = render_result(data, cutoff, ticker, portfolio=portfolio, add_amount=args.add_amount,
                                     max_weight=args.max_weight, entry_yield=args.entry_yield,
                                     fcf_deduction=args.fcf_deduction, **evaluation)
        if args.snapshot_dir:
            save_snapshot(args.snapshot_dir, ticker, datetime.now().astimezone(), cutoff, data, signal,
                          evidence_inputs, quote_checks)
        if args.signal_only:
            if args.monitor_state:
                public_view = signal
                if args.portfolio or args.entry_yield is not None or args.fcf_deduction is not None:
                    # Local scenarios must not affect the public watch history.
                    _, public_view = render_result(data, cutoff, ticker, **evaluation)
                public_signal = {key: value for key, value in public_view.items()
                                 if key not in {"position", "entry_valuation", "research_decision", "berkshire_disclosures"}}
                signal["monitor_decision"] = public_signal["decision"]
                signal["notify"] = record_check(args.monitor_state, public_signal, now)
            print(json.dumps(signal, ensure_ascii=False))
            return
        content = f"# {ticker or '挂牌待确认'} 自动研究\n\n{args.as_of or now.date()}\n\n" + body
        args.report_dir.mkdir(parents=True, exist_ok=True)
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = args.report_dir / f"{ticker.replace(':', '-')}-{stamp}.md"
        with path.open("x", encoding="utf-8") as report:
            report.write(content)
        print(f"\n{content}\n报告文件\n{path}")
    except (KeyboardInterrupt, EOFError):
        parser.exit(130, "\n本次分析已停止。\n")
    except subprocess.TimeoutExpired:
        parser.exit(1, "\n联网查询超过 7 分钟，请重试。\n")
    except (ValueError, OSError, TypeError, KeyError) as error:
        parser.exit(1, f"\n分析未完成。\n{error}\n")

if __name__ == "__main__":
    main()
