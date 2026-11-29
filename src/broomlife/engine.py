from pathlib import Path

from .brush_usage.service import known_labels, sample, stage
from .sweep_duty.service import (
    encode,
    fit_audit,
    frozen_history,
    learn_bank,
    measure_sensitivity,
    ranges,
    reference_summary,
    trace,
)
from .wear_isotonic.service import fit, forecast_card
from .route_holdout.service import backcheck, score_card, split
from .road_mix.service import decide, readiness, review, shift_alerts
from .spare_recheck.service import (
    allocate,
    context,
    operational_check,
    quota,
    review_capacity,
    summarize_workload,
)
from .spare_recheck.domain import business_locked
from .duty_condition.service import DutyLibrary
from .duty_condition.policy import retune
from .fleet_ledger.service import compile_delivery
from .settings import DEFAULT_BUDGET, DEFAULT_DAY, FIELD_BOUNDS, CRITICAL_FIELDS
from dataclasses import replace

ROOT = Path(__file__).resolve().parents[2]


def plan(packet=None, *, as_of=DEFAULT_DAY, capacity=DEFAULT_BUDGET):
    if type(as_of) is not int or not 70 <= as_of <= 36_500:
        raise ValueError("快照日上午必须在第 70 日至第 36500 日之间")
    capacity = quota(capacity)
    packet = sample(ROOT) if packet is None else packet
    intake = stage(packet, as_of)
    bounds = split(as_of)
    training_snapshot = stage(packet, bounds.train_before - 1)
    bank = learn_bank(training_snapshot.observations, bounds.train_before)
    signals = [encode(row, bank) for row in intake.observations]
    history = [encode(row, bank) for row in training_snapshot.observations]
    model = fit(history, known_labels(training_snapshot, bounds.train_before - 1))
    assessment = backcheck(signals, intake, bounds, model)
    # 换工况的实测支持与训练共用同一份冻结样本。
    library = DutyLibrary(
        frozen_history(training_snapshot.observations, bounds.train_before), bank
    )
    # 候选只用在快照日已入账的单据，候选结果标签不参与得分。
    ready = [
        item for item in signals if bounds.validate_before <= item.record.day <= as_of
    ]
    shifts = review(history, ready)
    current_groups = {}
    historic_groups = {}
    for row in ready:
        current_groups.setdefault(row.record.group, []).append(row)
    for row in history:
        historic_groups.setdefault(row.record.group, []).append(row)
    decisions = []
    details = {}
    reschedules = {}
    for signal in ready:
        rules = decide(signal, shifts, assessment.test_passed, history)
        estimate = score_card(model, assessment, signal)
        fields = signal.record.reported
        filled = {
            key: (max(lo, 0.0) if key in CRITICAL_FIELDS else (lo + hi) / 2)
            if fields.get(key) is None
            else fields[key]
            for key, (lo, hi) in FIELD_BOUNDS.items()
        }
        operative_score = estimate.estimate if rules.allowed else estimate.prior
        operating = operational_check(filled, operative_score)
        local = context(
            signal,
            current_groups[signal.record.group],
            historic_groups.get(signal.record.group, []),
            operative_score,
        )
        if rules.allowed and (operating["requires_operator"] or local["decision"]):
            reasons = tuple(
                note for note in (operating["reason"], local["decision"]) if note
            )
            rules = replace(rules, allowed=False, reasons=reasons, source="incumbent")
        change = retune(
            signal,
            library,
            lambda item: score_card(model, assessment, item).estimate,
            gate_ok=assessment.test_passed,
            trust_ok=rules.allowed,
            # 业务锁优先：无适配备件或即刻需要出勤的刷盘照原工况走换前核验。
            # 关键测量缺失时按人工复核处理，不臆造业务锁。
            locked=(
                fields.get("compatible") is not None
                and fields.get("service_at") is not None
                and business_locked(filled)
            ),
        )
        # 换工况只改计划工时内的新增磨耗；当前估计仍按训练模型回读，
        # 采用后的工况与投影写在逐单证据里。
        decisions.append((estimate, rules))
        reschedules[signal.record.case_id] = change
        details[signal.record.case_id] = {
            **trace(signal),
            "trained_estimate": estimate.estimate,
            "incumbent_estimate": estimate.prior,
            "trust_reasons": list(rules.reasons),
            "used_source": rules.source,
            "condition_change": {
                "applied": change.applied,
                "reason": change.reason,
                "wear_line_mm": change.line,
                "planned_hours": change.planned_hours,
                "current_estimate": change.current_estimate,
                "projected_estimate": change.projected_estimate,
                "projected_after": change.projected_after,
                "original_rpm": change.original_rpm,
                "original_downforce": change.original_downforce,
                "floor_rpm": change.floor_rpm,
                "floor_downforce": change.floor_downforce,
                "chosen": None
                if change.chosen is None
                else {
                    "rpm": change.chosen.rpm,
                    "downforce": change.chosen.downforce,
                    "support": change.chosen.support,
                },
            },
            "operational_check": operating,
            "operating_context": local,
            "sensitivity": measure_sensitivity(signal, bank, ("grit", "service_at")),
        }
    result = allocate(decisions, capacity, as_of, reschedules)
    return compile_delivery(
        snapshot=as_of,
        plan=result,
        intake=intake,
        assessment=assessment,
        drift=shifts,
        model=forecast_card(model, ready, bank),
        signals={
            "ranges": ranges(ready),
            "reference_coverage": fit_audit(ready, bank),
            "reference_scale": reference_summary(bank),
            "shift_alerts": shift_alerts(shifts),
            "shift_coverage": readiness(shifts),
            "workload_review": summarize_workload(result.decisions, details),
            "capacity_review": review_capacity(result),
            "condition_review": summarise_conditions(reschedules),
        },
        details=details,
    )


def summarise_conditions(reschedules: dict) -> dict:
    from collections import Counter

    from .settings import WEAR_LINE_MM

    reasons = Counter()
    chosen = []
    for case_id, change in sorted(reschedules.items()):
        reasons[change.reason if not change.applied else "CONDITION_ADOPTED"] += 1
        if change.applied and change.chosen is not None:
            chosen.append(
                {
                    "case_id": case_id,
                    "rpm": change.chosen.rpm,
                    "downforce": change.chosen.downforce,
                    "support": change.chosen.support,
                    "floor_rpm": change.floor_rpm,
                    "floor_downforce": change.floor_downforce,
                    "projected_estimate": change.projected_after,
                    "wear_line_mm": change.line,
                }
            )
    return {
        "wear_line_mm": WEAR_LINE_MM,
        "decisions": dict(sorted(reasons.items())),
        "adopted": chosen,
    }
