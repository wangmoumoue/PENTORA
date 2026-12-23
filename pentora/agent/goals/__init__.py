"""仅处理已批准的合成文档交付物。"""

from .agent import GoalsAgent
from .models import DocumentCase, GoalBatchDraft, GoalError, GoalRef

__all__ = ["DocumentCase", "GoalBatchDraft", "GoalError", "GoalRef", "GoalsAgent"]
