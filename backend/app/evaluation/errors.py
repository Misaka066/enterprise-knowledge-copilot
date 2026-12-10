"""评测预算拒绝必须穿过规划器、核验器与 Judge 的普通错误降级。"""
from datetime import datetime, timezone
from app.observability.budget import ModelBudgetExceededError


class EvaluationBudgetExceededError(ModelBudgetExceededError):
    def __init__(self, code, *, limit, spent, reserved, requested):
        super().__init__(budget_date=datetime.now(timezone.utc).date(), limit=limit,
                         spent=spent, reserved=reserved, requested=requested)
        self.code = code

    def __str__(self):
        return self.code
