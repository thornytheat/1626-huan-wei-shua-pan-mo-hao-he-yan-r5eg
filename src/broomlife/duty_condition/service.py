from collections import defaultdict
from dataclasses import replace

from ..settings import (
    CONDITION_TOLERANCE,
    DUTY_FLOOR_QUANTILE,
    FIELD_BOUNDS,
    GROUPS,
    MIN_CONDITION_SUPPORT,
    MIN_CONDITION_TOLERANCE,
    SHIFT_TICKS,
    TICK_HOURS,
)
from ..sweep_duty.contracts import FeatureBank, Signal
from ..sweep_duty.domain import domain_factors, usable_report
from .contracts import Condition


def quantile(values: list[float], share: float, default: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return default
    if len(ordered) == 1:
        return ordered[0]
    rank = min(len(ordered) - 1, max(0, round(share * (len(ordered) - 1))))
    return ordered[rank]


class DutyLibrary:
    """冻结前该路况的实测工况库，与训练共用同一份冻结样本。"""

    def __init__(self, frozen, bank: FeatureBank):
        self.bank = bank
        readings = defaultdict(list)
        for row in frozen:
            scale = bank.group_scales.get(row.group, bank.global_scale)
            readings[row.group].append(usable_report(row.reported, scale.fills))
        self.pairs: dict[str, list[tuple[float, float]]] = {}
        self.floors: dict[str, tuple[float, float]] = {}
        self.radii: dict[str, tuple[float, float]] = {}
        for group in GROUPS:
            rows = readings.get(group, [])
            self.floors[group] = (
                round(
                    quantile(
                        [r["rpm"] for r in rows],
                        DUTY_FLOOR_QUANTILE,
                        FIELD_BOUNDS["rpm"][0],
                    ),
                    1,
                ),
                round(
                    quantile(
                        [r["downforce"] for r in rows],
                        DUTY_FLOOR_QUANTILE,
                        FIELD_BOUNDS["downforce"][0],
                    ),
                    1,
                ),
            )
            self.pairs[group] = [(r["rpm"], r["downforce"]) for r in rows]
            rpm_seen = [a for a, _ in self.pairs[group]]
            downforce_seen = [b for _, b in self.pairs[group]]
            self.radii[group] = (
                max(
                    MIN_CONDITION_TOLERANCE,
                    CONDITION_TOLERANCE
                    * (max(rpm_seen, default=0.0) - min(rpm_seen, default=0.0)),
                ),
                max(
                    MIN_CONDITION_TOLERANCE,
                    CONDITION_TOLERANCE
                    * (
                        max(downforce_seen, default=0.0)
                        - min(downforce_seen, default=0.0)
                    ),
                ),
            )

    def floor(self, group: str) -> tuple[float, float]:
        return self.floors.get(
            group,
            (FIELD_BOUNDS["rpm"][0], FIELD_BOUNDS["downforce"][0]),
        )

    def support(self, group: str, rpm: float, downforce: float) -> int:
        tol_rpm, tol_downforce = self.radii.get(
            group, (MIN_CONDITION_TOLERANCE, MIN_CONDITION_TOLERANCE)
        )
        return sum(
            abs(a - rpm) <= tol_rpm and abs(b - downforce) <= tol_downforce
            for a, b in self.pairs.get(group, ())
        )

    def conditions(
        self, group: str, rpm_limit: float, downforce_limit: float
    ) -> list[Condition]:
        """该路况清扫下限与原工况之间的实测组合，按“保住最高转速”排序。

        转速优先：降转速会少扫一段路，所以转速降得越少越靠前；同一转速下
        压力保留得越高（清扫更彻底）越靠前。两个维度都不会低于该路况的
        清扫下限，并且组合必须在冻结前有实测支持。
        """
        floor_rpm, floor_downforce = self.floor(group)
        seen = set()
        found = []
        for rpm, downforce in self.pairs.get(group, ()):
            if not floor_rpm <= rpm <= rpm_limit:
                continue
            if not floor_downforce <= downforce <= downforce_limit:
                continue
            key = (round(rpm, 1), round(downforce, 1))
            if key in seen:
                continue
            seen.add(key)
            support = self.support(group, key[0], key[1])
            if support >= MIN_CONDITION_SUPPORT:
                found.append(Condition(key[0], key[1], support))
        return sorted(found, key=lambda c: (-c.rpm, -c.downforce, -c.support))


def planned_hours(record) -> float:
    """本班计划工时：从当前时段到换班的剩余可作业时长。"""
    return max(0.0, (SHIFT_TICKS - record.clock) * TICK_HOURS)


def units_for(rpm: float, downforce: float) -> int:
    """换前核验工位占用：基础一格，高压或高转速各加一格。"""
    return 1 + int(downforce > 150) + int(rpm > 175)


def fits_window(record, units: int) -> bool:
    """换工况后的作业时长必须在本班剩余时段和出勤窗口内完成。"""
    if record.clock + units > SHIFT_TICKS:
        return False
    service = record.reported.get("service_at")
    if service is not None and units * 15 > service:
        return False
    return True


def _estimate_at(
    signal: Signal, bank, scorer, hours: float, rpm: float, downforce: float
) -> float:
    """按给定作业时点与工况回读模型，负载换算与训练、回放同源。"""
    scale = bank.group_scales.get(signal.record.group, bank.global_scale)
    readings = usable_report(signal.record.reported, scale.fills)
    readings["hours"] = hours
    readings["rpm"] = rpm
    readings["downforce"] = downforce
    raw = domain_factors(readings)
    normalized = tuple(
        max(-12.0, min(12.0, (value - center) / step))
        for value, center, step in zip(
            raw, bank.global_scale.centers, bank.global_scale.slopes
        )
    )
    return scorer(replace(signal, vector=raw, normalized=normalized))


def projected(
    signal: Signal,
    library: DutyLibrary,
    scorer,
    planned: float,
    rpm: float,
    downforce: float,
) -> float:
    """本班收班时的预计磨耗：当前估计加计划工时内按新工况产生的磨耗。

    本笔刷盘的本次作业时长是 `planned`。换工况只影响这段新增作业：
    以当前累计作业量起步、把时点推进 `planned` 小时，收班读数与当前读数
    之差就是新增磨耗，转速和压力都按新工况参与这段换算。当前估计、历史
    测量和已入账的作业量都不改写。

    训练、回放和这里共用 `domain_factors` 与单调回归的同一处负载换算，
    同一工况在任何环节都会得到同一个负载。
    """
    bank = library.bank
    if planned <= 0:
        # 计划工时内没有新增磨耗，换工况不产生影响。
        return scorer(signal)
    scale = bank.group_scales.get(signal.record.group, bank.global_scale)
    start = usable_report(signal.record.reported, scale.fills)["hours"]
    current = scorer(signal)
    at_start = _estimate_at(signal, bank, scorer, start, rpm, downforce)
    at_end = _estimate_at(signal, bank, scorer, start + planned, rpm, downforce)
    return current + (at_end - at_start)
