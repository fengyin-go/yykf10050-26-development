"""风险模型领域服务：字段、状态和动作来自业务配置；词表版本治理动作分派恢复引擎。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.recovery import MODEL_ACTION_ALIASES, recovery_engine


class RiskModelService(BaseModuleService):
    MODULE = "risk_model"
    ENTITY = "风险模型"
    OPERATION_TERM = "模型确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["模型版本", "训练样本", "准确率值", "部署日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["模型版本", "训练样本", "准确率值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"模型确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self,
        entry_id: int,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        # 候选词表/规则版本的修复与启用是跨模块流程，交给恢复引擎统一记账。
        if action in MODEL_ACTION_ALIASES:
            return recovery_engine.dispatch_model_action(entry_id, action, params or {})
        return super().run_action(entry_id, action, params)
