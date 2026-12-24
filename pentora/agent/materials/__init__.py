"""本地合成材料的只读数据、规则、工具与持久化边界。不包含正式 Agent。"""

from .contracts import (
    MaterialCase,
    MaterialGoal,
    MaterialGoalDraft,
    MaterialGoalsDraft,
    MaterialObservation,
    MaterialPlanDraft,
    MaterialWorkerDraft,
    MockData,
    MockTable,
    WorkSpec,
)
from .tools import MockTool

__all__ = [
    "MaterialCase", "MaterialGoal", "MaterialGoalDraft", "MaterialGoalsDraft",
    "MaterialObservation", "MaterialPlanDraft", "MaterialWorkerDraft", "MockData",
    "MockTable", "MockTool", "WorkSpec",
]
