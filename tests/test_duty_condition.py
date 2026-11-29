from dataclasses import replace

import pytest

from broomlife.brush_usage.contracts import Observation
from broomlife.duty_condition.policy import (
    ALREADY_OVER,
    NO_CONDITION,
    NO_CROSSING,
    REPLAY_BLOCKED,
    TRUST_BLOCKED,
    crosses,
    retune,
)
from broomlife.duty_condition.service import (
    DutyLibrary,
    planned_hours,
    projected,
)
from broomlife.route_holdout.service import backcheck, score_card
from broomlife.settings import (
    FIELD_BOUNDS,
    MIN_CONDITION_SUPPORT,
    SHIFT_TICKS,
    TICK_HOURS,
    WEAR_LINE_MM,
)
from broomlife.sweep_duty.domain import combined_load, domain_factors, load_of
from broomlife.sweep_duty.service import encode, frozen_history


@pytest.fixture(scope="module")
def duty(learning):
    book, fold, bank, signals, history, model = learning
    library = DutyLibrary(
        frozen_history([s.record for s in history], fold.train_before), bank
    )
    assessment = backcheck(signals, book, fold, model)
    scorer = lambda item: score_card(model, assessment, item).estimate
    ready = {
        s.record.case_id: s
        for s in signals
        if fold.validate_before <= s.record.day <= fold.snapshot
    }
    return library, ready, scorer, assessment


def test_line_comparison_includes_rounded_near_line():
    # 舍入误差让越线预测看起来刚压线时，仍算越线。
    assert crosses(WEAR_LINE_MM - 0.001)
    assert crosses(WEAR_LINE_MM)
    assert crosses(WEAR_LINE_MM + 3)
    assert crosses(25.0 - 0.5 * 10**-2)
    assert not crosses(WEAR_LINE_MM - 0.02)
    assert crosses(24.996)


def test_planned_hours_respect_shift_clock():
    record = Observation("X", "环线重扫", 1, 1, 1, 0, {"service_at": 30})
    assert planned_hours(record) == SHIFT_TICKS * TICK_HOURS
    assert planned_hours(replace(record, clock=SHIFT_TICKS)) == 0
    assert planned_hours(replace(record, clock=20)) == (SHIFT_TICKS - 20) * TICK_HOURS
    # 出勤距离只约束换前核验窗口，不缩短本班实际作业时长。
    assert planned_hours(replace(record, clock=10)) == (SHIFT_TICKS - 10) * TICK_HOURS


def test_projection_with_no_planned_hours_equals_plain_estimate(duty):
    library, ready, scorer, _ = duty
    signal = ready["BROOM-133-04"]
    plain = scorer(signal)
    assert projected(signal, library, scorer, 0.0, 50.0, 30.0) == pytest.approx(plain)


def test_projection_only_moves_the_planned_slice(duty):
    library, ready, scorer, _ = duty
    signal = ready["BROOM-133-04"]
    reported = signal.record.reported
    planned = planned_hours(signal.record)
    baseline = projected(
        signal, library, scorer, planned, reported["rpm"], reported["downforce"]
    )
    slower = projected(signal, library, scorer, planned, 60.0, reported["downforce"])
    lighter = projected(signal, library, scorer, planned, reported["rpm"], 40.0)
    # 换工况只改计划工时内的新增磨耗，降转速和减压力都会压低这段增量。
    assert slower < baseline
    assert lighter < baseline


def test_projection_keeps_current_estimate_untouched(duty):
    library, ready, scorer, _ = duty
    signal = ready["BROOM-133-04"]
    reported = signal.record.reported
    planned = planned_hours(signal.record)
    current = scorer(signal)
    # 用原工况投影时必须能回到“当前估计 + 原工况在计划工时内的增量”。
    same = projected(
        signal, library, scorer, planned, reported["rpm"], reported["downforce"]
    )
    assert same > current
    # 当前读数本身没有被投影改写。
    assert scorer(signal) == current


def test_library_floors_come_from_frozen_readings(duty):
    library, _, _, _ = duty
    for group, (rpm, downforce) in library.floors.items():
        assert FIELD_BOUNDS["rpm"][0] <= rpm <= FIELD_BOUNDS["rpm"][1]
        assert FIELD_BOUNDS["downforce"][0] <= downforce <= FIELD_BOUNDS["downforce"][1]
    conditions = library.conditions("环线重扫", 235.0, 220.0)
    floor_rpm, floor_downforce = library.floor("环线重扫")
    assert conditions and all(c.rpm >= floor_rpm for c in conditions)
    assert all(c.downforce >= floor_downforce for c in conditions)
    assert all(c.support >= MIN_CONDITION_SUPPORT for c in conditions)
    assert [c.rpm for c in conditions] == sorted((c.rpm for c in conditions), reverse=True)


def test_conditions_never_exceed_the_original_duty(duty):
    library, _, _, _ = duty
    for condition in library.conditions("环线重扫", 180.0, 120.0):
        assert condition.rpm <= 180.0
        assert condition.downforce <= 120.0


def test_replay_gate_failure_keeps_working_duty(duty):
    library, ready, _, _ = duty
    result = retune(ready["BROOM-133-04"], library, lambda item: 99.0, gate_ok=False)
    assert not result.applied
    assert result.reason == REPLAY_BLOCKED
    assert result.chosen is None


def test_trust_block_keeps_original_duty_for_recheck(duty):
    library, ready, _, _ = duty
    result = retune(
        ready["BROOM-133-04"], library, lambda item: 99.0, gate_ok=True, trust_ok=False
    )
    assert not result.applied and result.reason == TRUST_BLOCKED


def test_no_crossing_does_not_touch_duty(duty):
    library, ready, _, _ = duty
    result = retune(ready["BROOM-133-04"], library, lambda item: 1.0, gate_ok=True)
    assert not result.applied and result.reason == NO_CROSSING


def test_already_over_line_is_not_rescued_by_condition(duty):
    library, ready, _, _ = duty
    result = retune(
        ready["BROOM-133-04"], library, lambda item: WEAR_LINE_MM + 1.0, gate_ok=True
    )
    assert not result.applied and result.reason == ALREADY_OVER
    assert result.chosen is None


def test_missing_original_duty_falls_back(duty):
    library, ready, scorer, _ = duty
    signal = ready["BROOM-133-04"]
    blank = replace(signal, record=replace(signal.record, reported={}))
    result = retune(blank, library, scorer, gate_ok=True)
    assert not result.applied and result.chosen is None
    assert result.reason in {"ORIGINAL_READING_INCOMPLETE", "SHIFT_ENDED"}


def test_adopted_condition_keeps_the_highest_feasible_rpm(duty):
    library, ready, scorer, assessment = duty
    signal = ready["BROOM-133-04"]
    result = retune(signal, library, scorer, gate_ok=assessment.test_passed)
    assert result.applied and result.chosen is not None
    reported = signal.record.reported
    feasible = [
        condition
        for condition in library.conditions(
            signal.record.group, reported["rpm"], reported["downforce"]
        )
        if not crosses(
            projected(
                signal,
                library,
                scorer,
                result.planned_hours,
                condition.rpm,
                condition.downforce,
            )
        )
    ]
    # 只调一项不够时，选中的组合保住能不过换盘线的最高转速与最高压力。
    assert feasible
    assert result.chosen.rpm == max(c.rpm for c in feasible)
    assert result.chosen.downforce == max(
        c.downforce for c in feasible if c.rpm == result.chosen.rpm
    )
    assert result.projected_after < WEAR_LINE_MM
    assert result.chosen.rpm >= result.floor_rpm
    assert result.chosen.downforce >= result.floor_downforce


def test_no_feasible_condition_keeps_original_duty(duty):
    library, ready, scorer, _ = duty
    signal = ready["BROOM-133-04"]
    reported = signal.record.reported
    planned = planned_hours(signal.record)
    # 冻结样本里没有该路况的可用实测组合，自然找不到合格工况。
    empty = DutyLibrary((), library.bank)
    result = retune(signal, empty, scorer, gate_ok=True)
    assert result.projected_estimate is not None
    assert result.projected_estimate >= WEAR_LINE_MM - 0.005
    assert not result.applied
    assert result.reason == NO_CONDITION
    assert result.chosen is None
    assert result.planned_hours == planned
    assert result.original_rpm == reported["rpm"]


def test_projection_reuses_training_load_conversion(duty):
    library, ready, scorer, _ = duty
    signal = ready["BROOM-133-04"]
    reported = dict(signal.record.reported)
    planned = planned_hours(signal.record)
    end = reported["hours"] + planned
    # 原工况下，投影必须与“把累计作业推进计划工时后重新编码”完全一致，
    # 说明训练与在线推理共用同一处负载换算。
    direct = scorer(encode(replace(signal.record, reported={**reported, "hours": end}), library.bank))
    assert projected(
        signal, library, scorer, planned, reported["rpm"], reported["downforce"]
    ) == pytest.approx(direct)


def test_same_condition_maps_to_same_load_everywhere():
    filled = {
        "hours": 180.0,
        "abrasive": 55.0,
        "rpm": 160.0,
        "downforce": 140.0,
        "grit": 12.0,
        "service_at": 70.0,
        "compatible": 1.0,
    }
    assert load_of(filled) == combined_load(domain_factors(filled))
    from broomlife.wear_isotonic.estimator import _load
    from broomlife.sweep_duty.contracts import Signal

    record = Observation("X", "环线重扫", 1, 1, 1, 40, {**filled})
    signal = Signal(record, domain_factors(filled), (0.0, 0.0, 0.0, 0.0), (), "全域")
    assert _load(signal) == load_of(filled)
