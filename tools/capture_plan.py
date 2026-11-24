"""Reproducible operator-side capture plans.

The plan is deliberately independent of Qt so it can be validated and tested
without a serial device. A plan owns the action order; the collector records
the actual timestamps and any deviation in the session manifest.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import random
from pathlib import Path
from typing import Any


PLAN_SCHEMA_VERSION = "csi-capture-plan/1.1"
PLAN_KINDS = {"A_block", "B_random", "C_common_test"}


@dataclass(frozen=True)
class PlanItem:
    trial_index: int
    label: str
    order_condition: str
    group_index: int
    seed: int | None


@dataclass(frozen=True)
class CapturePlan:
    protocol_id: str
    order_condition: str
    actions: tuple[str, ...]
    repeats_per_action: int
    groups: int
    duration_s: int
    rest_s: int
    seed: int
    items: tuple[PlanItem, ...]

    @property
    def trial_count(self) -> int:
        return len(self.items)

    @property
    def estimated_seconds(self) -> int:
        return self.trial_count * self.duration_s + max(0, self.trial_count - 1) * self.rest_s

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["actions"] = list(self.actions)
        result["items"] = [asdict(item) for item in self.items]
        result["schema_version"] = PLAN_SCHEMA_VERSION
        result["estimated_seconds"] = self.estimated_seconds
        return result


def _validate_actions(actions: list[str]) -> tuple[str, ...]:
    cleaned = tuple(str(action).strip() for action in actions if str(action).strip())
    if len(cleaned) < 2 or len(set(cleaned)) != len(cleaned):
        raise ValueError("采集计划至少需要两个不同动作")
    return cleaned


def build_plan(
    *,
    order_condition: str,
    actions: list[str],
    repeats_per_action: int = 6,
    groups: int = 1,
    duration_s: int = 10,
    rest_s: int = 10,
    seed: int = 20261024,
    protocol_id: str = "order_shortcut_pilot_v1",
) -> CapturePlan:
    if order_condition not in PLAN_KINDS:
        raise ValueError(f"不支持的采集顺序类型: {order_condition}")
    actions_tuple = _validate_actions(actions)
    if not 1 <= repeats_per_action <= 100 or not 1 <= groups <= 50:
        raise ValueError("重复次数和组数必须在 1 到 100/50 之间")
    if not 1 <= duration_s <= 3600 or not 0 <= rest_s <= 3600:
        raise ValueError("采集时长和休息时间超出范围")
    rng = random.Random(seed)
    items: list[PlanItem] = []
    trial_index = 0
    for group_index in range(1, groups + 1):
        labels = [action for action in actions_tuple for _ in range(repeats_per_action)]
        if order_condition in {"B_random", "C_common_test"}:
            # Short balanced blocks prevent long stretches with no examples
            # of a class. With three classes and six repeats this is 3 x 6
            # trials, each block containing two examples of every class.
            labels = []
            remaining = repeats_per_action
            while remaining:
                block_repeats = min(2, remaining)
                block = [action for action in actions_tuple for _ in range(block_repeats)]
                rng.shuffle(block)
                labels.extend(block)
                remaining -= block_repeats
        for label in labels:
            trial_index += 1
            items.append(PlanItem(trial_index, label, order_condition, group_index, seed))
    return CapturePlan(
        protocol_id=protocol_id,
        order_condition=order_condition,
        actions=actions_tuple,
        repeats_per_action=repeats_per_action,
        groups=groups,
        duration_s=duration_s,
        rest_s=rest_s,
        seed=seed,
        items=tuple(items),
    )


def save_plan(plan: CapturePlan, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return target
