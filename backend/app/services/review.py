"""人工复核领域服务：通用复核流转 + 确认时留存原签字并通知恢复引擎。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.recovery import build_review_signature, recovery_engine
from app.store import store


class ReviewService(BaseModuleService):
    MODULE = "review"
    ENTITY = "人工复核"
    OPERATION_TERM = "复核确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["复核编号", "原评估结果", "复核意见", "最终结论", "负责人", "附注"]
    REQUIRED_FIELDS = ["复核编号", "原评估结果", "复核意见"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"复核确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self,
        entry_id: int,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        params = params or {}
        if action != "复核确认":
            return super().run_action(entry_id, action, params)

        # 复核确认：状态流转与原签字在同一个模块事务内落库，事务提交后再通知
        # 恢复引擎把对应条款标记为「人工已确认、恢复不得领取」。
        with store.edit(self.MODULE) as _:
            entry = store.find(self.MODULE, int(entry_id))
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            existing_sig = entry.get("signature")
            if entry.get("status") == "已确认" and existing_sig:
                return entry, (
                    f"复核 {entry.get('复核编号')} 已确认，原签字 "
                    f"{existing_sig.get('签字编号')} 保持不变，不重复签署"
                )

            opinion = str(
                params.get("opinion")
                or params.get("复核意见")
                or entry.get("复核意见")
                or ""
            ).strip()
            signer = str(
                params.get("signer")
                or params.get("签字人")
                or entry.get("负责人")
                or "人工复核员"
            ).strip()
            conclusion = str(
                params.get("conclusion") or params.get("最终结论") or ""
            ).strip()

            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            if opinion:
                entry["复核意见"] = opinion
            if conclusion:
                entry["最终结论"] = conclusion
            signature = build_review_signature(entry, signer, opinion or str(entry.get("复核意见") or ""))
            entry["signature"] = signature
            entry["签字编号"] = signature["签字编号"]
            entry["签字人"] = signer
            returned = dict(entry)

        recovery_engine.on_review_confirmed(int(entry_id), signature)
        return returned, (
            f"人工复核已确认：{entry.get('复核编号')} 原签字 {signature['签字编号']}"
            f"（签字人 {signer}）已留存；异常批次再次恢复不会领取该条或回退意见"
        )
