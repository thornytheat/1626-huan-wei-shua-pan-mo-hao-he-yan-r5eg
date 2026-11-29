from dataclasses import dataclass


@dataclass(frozen=True)
class Condition:
    """一个可直接出勤的转速与压力组合，附带冻结前的同路况实测支持。"""

    rpm: float
    downforce: float
    support: int


@dataclass(frozen=True)
class Retune:
    """单笔刷盘的换工况裁决，供分派与追溯共用同一份证据。"""

    applied: bool
    reason: str
    line: float
    planned_hours: float | None
    current_estimate: float
    projected_estimate: float | None
    original_rpm: float | None
    original_downforce: float | None
    floor_rpm: float | None
    floor_downforce: float | None
    chosen: Condition | None
    projected_after: float | None
