from math import ceil

from ..settings import ACTION_LABEL, FIELD_BOUNDS
from .contracts import Request


def business_locked(values: dict[str, float]) -> bool:
    """无互换备件或即刻需要出勤，属于不可改工况的业务锁。"""
    return values["compatible"] < 1 or values["service_at"] < 26


def project_request(card, gate, calendar_day=None, reschedule=None) -> Request:
    record = card.signal.record
    values = {
        key: record.reported[key]
        if record.reported.get(key) is not None
        else (lo + hi) / 2
        for key, (lo, hi) in FIELD_BOUNDS.items()
    }
    rpm = values["rpm"]
    downforce = values["downforce"]
    grit = values["grit"]
    service_at = values["service_at"]
    score = card.estimate if gate.allowed else card.prior
    blocked = business_locked(values)
    priority = max(0, score - 9.5) * (1 + grit / 35)
    units = 1 + int(downforce > 150) + int(rpm > 175)
    status = "candidate"
    reason = "RULE_ELIGIBLE"
    details = ()
    if reschedule is not None and reschedule.applied:
        # 换工况后继续出勤：不占换前核验工位，也不吃掉额度。estimate 仍是
        # 当前训练估计，换工况后的投影单列在 condition 里供核对。
        return Request(
            record.case_id,
            record.group,
            record.day if calendar_day is None else calendar_day,
            record.clock,
            record.group,
            0,
            round(score, 7),
            None,
            None,
            round(priority, 7),
            "trained",
            "condition",
            reschedule.reason,
            (),
            "按新工况继续出勤",
            {
                "rpm": reschedule.chosen.rpm,
                "downforce": reschedule.chosen.downforce,
                "support": reschedule.chosen.support,
                "floor_rpm": reschedule.floor_rpm,
                "floor_downforce": reschedule.floor_downforce,
                "line": reschedule.line,
                "projected_estimate": round(reschedule.projected_after, 7),
            },
        )
    if blocked and all(
        record.reported.get(k) is not None for k in ("service_at", "compatible")
    ):
        status, reason, details = "held", "BUSINESS_LOCK", ("无适配备件或即刻需要出勤",)
    elif not gate.allowed:
        status, reason, details = "manual", "TRUST_REVIEW", gate.reasons
    elif priority <= 0:
        status, reason, details = "monitor", "BELOW_ACTION", ("预计收益未达到处置阈值",)
    if status == "candidate" and units * 15 > service_at:
        status, reason, details = (
            "held",
            "WINDOW_TOO_SHORT",
            ("完整作业时长超过许可窗口",),
        )
    if status == "candidate" and record.clock + units > 96:
        status, reason, details = "held", "CROSS_SHIFT", ("作业跨过本班日边界",)
    return Request(
        record.case_id,
        record.group,
        record.day if calendar_day is None else calendar_day,
        record.clock,
        record.group,
        units,
        round(score, 7),
        card.lower if gate.allowed else None,
        card.upper if gate.allowed else None,
        round(priority, 7),
        gate.source,
        status,
        reason,
        details,
        ACTION_LABEL,
    )


def resource_limit(day_budget: int) -> int:
    return max(1, day_budget // 2)
