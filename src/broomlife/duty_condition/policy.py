from ..settings import CONDITION_REASON_LABEL, WEAR_DECIMALS, WEAR_LINE_MM
from .contracts import Retune
from .service import (
    DutyLibrary,
    fits_window,
    planned_hours,
    projected,
    units_for,
)


ADOPTED = "CONDITION_ADOPTED"
NO_CROSSING = "NO_LINE_CROSSING"
ALREADY_OVER = "ALREADY_OVER_LINE"
NO_CONDITION = "NO_CONDITION_FOUND"
INCOMPLETE = "ORIGINAL_READING_INCOMPLETE"
REPLAY_BLOCKED = "REPLAY_GATE_FAILED"
TRUST_BLOCKED = "TRUST_GATE_FAILED"
BUSINESS_LOCKED = "BUSINESS_LOCK"
NO_SHIFT = "SHIFT_ENDED"


def crosses(estimate: float, line: float = WEAR_LINE_MM) -> bool:
    """磨耗按设定小数位回读；四舍五入后正好压在换盘线上仍算越线。

    直接比较原始差值会漏掉“看起来刚压线”的预测，因此按半个回读单位
    留出容差，而不是依赖浮点 round 的银行家舍入。
    """
    half = 0.5 * 10**-WEAR_DECIMALS
    return estimate >= line - half


def _result(signal, **values) -> Retune:
    record = signal.record
    base = dict(
        applied=False,
        reason=NO_CROSSING,
        line=WEAR_LINE_MM,
        planned_hours=None,
        current_estimate=0.0,
        projected_estimate=None,
        original_rpm=record.reported.get("rpm"),
        original_downforce=record.reported.get("downforce"),
        floor_rpm=None,
        floor_downforce=None,
        chosen=None,
        projected_after=None,
    )
    base.update(values)
    return Retune(**base)


def retune(
    signal,
    library: DutyLibrary,
    scorer,
    *,
    gate_ok: bool,
    trust_ok: bool = True,
    locked: bool = False,
    line: float = WEAR_LINE_MM,
) -> Retune:
    """给预计本班越线的刷盘挑一个仍不越过换盘线的出勤工况。

    转速和压力同时不低于该路况的清扫下限，组合还要在训练冻结前有实测
    支持。能只降转速就够时不再减压力；单减压力扫不净的工况不采信。
    回放未通过或找不到合格工况，就保留原工况交回换前核验分派。
    """
    record = signal.record
    group = record.group
    current = scorer(signal)
    floor_rpm, floor_downforce = library.floor(group)
    planned = planned_hours(record)
    common = dict(
        current_estimate=current,
        floor_rpm=floor_rpm,
        floor_downforce=floor_downforce,
        planned_hours=planned,
    )
    if locked:
        # 业务锁优先：无适配备件或即刻需要出勤，照原工况走换前核验分派。
        return _result(signal, **common, reason=BUSINESS_LOCKED)
    if not gate_ok:
        return _result(signal, **common, reason=REPLAY_BLOCKED)
    if not trust_ok:
        # 人工复核单据不换工况，照原工况走换前核验分派。
        return _result(signal, **common, reason=TRUST_BLOCKED)
    rpm = record.reported.get("rpm")
    downforce = record.reported.get("downforce")
    hours = record.reported.get("hours")
    if rpm is None or downforce is None or hours is None:
        return _result(signal, **common, reason=INCOMPLETE)
    if planned <= 0:
        return _result(signal, **common, reason=NO_SHIFT)
    baseline = projected(signal, library, scorer, planned, rpm, downforce)
    common["projected_estimate"] = baseline
    if not crosses(baseline, line):
        return _result(signal, **common, reason=NO_CROSSING)
    if crosses(current, line):
        # 已经越过换盘线：换工况只影响计划工时内的新增磨耗，救不回来。
        return _result(signal, **common, reason=ALREADY_OVER)
    for condition in library.conditions(group, rpm, downforce):
        if not fits_window(record, units_for(condition.rpm, condition.downforce)):
            continue
        estimate = projected(
            signal, library, scorer, planned, condition.rpm, condition.downforce
        )
        if not crosses(estimate, line):
            return _result(
                signal,
                **common,
                applied=True,
                reason=CONDITION_REASON_LABEL,
                chosen=condition,
                projected_after=estimate,
            )
    return _result(signal, **common, reason=NO_CONDITION)
