"""批量审核领域服务：通用状态流转骨架 + 异常批次恢复动作分派。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.recovery import BATCH_ACTION_ALIASES, recovery_engine


class BatchService(BaseModuleService):
    MODULE = "batch"
    ENTITY = "批量审核"
    OPERATION_TERM = "批次确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["批次编号", "合同数量", "审核进度", "完成状态", "负责人", "附注"]
    REQUIRED_FIELDS = ["批次编号", "合同数量", "审核进度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"批次确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self,
        entry_id: int,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        # 异常批次恢复链路的动作（运行/续跑/恢复/回查/凭据/版本治理）由引擎处理，
        # 其余通用状态动作仍走基类的状态流转。
        if action in BATCH_ACTION_ALIASES:
            return recovery_engine.dispatch_batch_action(entry_id, action, params or {})
        return super().run_action(entry_id, action, params)

    def _create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            # 允许登记批次时附带原业务范围条款（clauses / 条款清单），
            # 恢复引擎按该范围办理；缺省时使用 S11 固定验收条款集。
            clauses = (
                values.get("clauses")
                or values.get("条款清单")
                or values.get("scope_clauses")
            )
            if clauses:
                entry["clauses"] = clauses
                entry["recovery_scope_provided"] = True
        return entry, missing
