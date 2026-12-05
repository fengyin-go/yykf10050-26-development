"""异常批次恢复专用接口：验收场景搭建、词表版本治理、回查、凭据与签字追溯。

这些接口与通用资源动作接口（``POST /api/{module}/{id}/actions``）共享同一个
恢复引擎，因此验收脚本无论走哪条入口，业务语义与持久化状态完全一致。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services import SERVICES
from app.services.recovery import recovery_engine

router = APIRouter(prefix="/api/recovery", tags=["异常批次恢复"])


class RecoveryBody(BaseModel):
    action: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    # 平铺便利字段，验收脚本可直接写在请求体顶层。
    credential: str | None = None
    request_id: str | None = None
    scope: str | None = None
    version: str | None = None
    version_id: str | None = None
    clause_no: str | None = None
    clause_nos: list[str] | None = None
    category: str | None = None
    signer: str | None = None
    opinion: str | None = None
    conclusion: str | None = None
    remark: str | None = None

    def merged_params(self) -> dict[str, Any]:
        params: dict[str, Any] = dict(self.params or {})
        for key in (
            "credential", "request_id", "scope", "version", "version_id",
            "clause_no", "clause_nos", "category", "signer", "opinion",
            "conclusion",
        ):
            value = getattr(self, key)
            if value is not None:
                params.setdefault(key, value)
        if self.remark and not params.get("opinion"):
            params.setdefault("opinion", self.remark)
        return params


@router.get("/state")
def recovery_state() -> dict[str, Any]:
    """读取词表版本、验收场景与全部异常批次案例快照。"""
    return recovery_engine.public_state()


@router.get("")
def list_recovery_cases(page: int = 1, size: int = 20) -> dict[str, Any]:
    """异常批次案例清单（兼容统一列表契约 ``{items,total,page,size}``）。"""
    cases = list(recovery_engine.state["cases"].values())
    total = len(cases)
    start = (page - 1) * size
    items = [recovery_engine.public_case(case) for case in cases[start:start + size]]
    return {"items": items, "total": total, "page": page, "size": size}


@router.get("/cases")
def list_cases() -> dict[str, Any]:
    """全部异常批次案例的摘要列表。"""
    cases = [
        {
            "batch_no": case["batch_no"],
            "batch_id": case["batch_id"],
            "phase": case["phase"],
            "summary": case.get("summary", {}),
            "credential_id": case.get("credential", {}).get("credential_id")
            if case.get("credential") else None,
        }
        for case in recovery_engine.state["cases"].values()
    ]
    return {"ok": True, "total": len(cases), "items": cases}


@router.post("/setup")
def setup_acceptance(body: RecoveryBody | None = None) -> dict[str, Any]:
    """重置为验收环境（新版词表缺一个类别定义）并登记固定验收批次。"""
    params = body.merged_params() if body is not None else {}
    return recovery_engine.setup_acceptance(params)


@router.post("/reset")
def reset_scenario() -> dict[str, Any]:
    """清空恢复链路状态与场景投影，回到验收初始态。"""
    return recovery_engine.reset()


@router.post("/repair-rules")
def repair_rules(body: RecoveryBody | None = None) -> dict[str, Any]:
    """修复/补全新版词表缺失的类别定义（修复后版本校验通过，但尚未启用）。"""
    params = body.merged_params() if body is not None else {}
    ok, message, versions = recovery_engine.registry_action("repair", params)
    return {"ok": ok, "message": message, "versions": versions}


@router.post("/enable-version")
def enable_version(body: RecoveryBody) -> dict[str, Any]:
    """启用指定词表/规则版本（默认启用修复后的新版）。"""
    params = body.merged_params()
    canonical = "enable_legacy" if str(params.get("version") or params.get("version_id") or "").startswith(
        "VOCAB-LEGACY"
    ) else "enable_new"
    ok, message, versions = recovery_engine.registry_action(canonical, params)
    return {"ok": ok, "message": message, "versions": versions}


@router.post("/disable-version")
def disable_version(body: RecoveryBody | None = None) -> dict[str, Any]:
    """停用全部版本的启用标记（仅用于演练冲突/回退）。"""
    state = recovery_engine.public_state()
    for vid, ver in state["versions"].items():
        ver["enabled"] = False
    reg = recovery_engine.state["registry"]
    for ver in reg["versions"].values():
        ver["enabled"] = False
    reg["active_version_id"] = None
    recovery_engine._persist()  # noqa: SLF001 - 同进程领域引擎的受控持久化
    return {"ok": True, "message": "已停用全部词表版本启用标记", "versions": recovery_engine.registry_public()}


@router.get("/cases/{batch_no}")
def get_case(batch_no: str) -> dict[str, Any]:
    case = recovery_engine.state["cases"].get(batch_no)
    if case is None:
        return {"ok": False, "message": f"未找到异常批次案例：{batch_no}"}
    return {"ok": True, "case": recovery_engine.public_case(case)}


@router.get("/cases/{batch_no}/failures")
def lookup_failures(batch_no: str) -> dict[str, Any]:
    """评估失败回查：失败条款、版本不可用原因、历次尝试与冲突账。"""
    result = recovery_engine.lookup_failures(batch_no)
    if result is None:
        return {"ok": False, "message": f"未找到异常批次案例：{batch_no}"}
    return {"ok": True, **result}


@router.get("/cases/{batch_no}/credential")
def get_credential(batch_no: str) -> dict[str, Any]:
    case = recovery_engine.state["cases"].get(batch_no)
    if case is None:
        return {"ok": False, "message": f"未找到异常批次案例：{batch_no}"}
    cred = case.get("credential")
    return {
        "ok": cred is not None,
        "credential": recovery_engine._credential_brief(cred),  # noqa: SLF001
        "message": "异常批次办理凭据" if cred else "该批次尚未签发办理凭据",
    }


@router.post("/batches/{batch_id}/actions")
def batch_action(batch_id: int, body: RecoveryBody) -> dict[str, Any]:
    """通用批次动作的专用入口：body.action 取引擎动作别名，参数走 merged_params。"""
    action = (body.action or "恢复办理").strip()
    entry, message = recovery_engine.dispatch_batch_action(
        batch_id, action, body.merged_params()
    )
    return {"ok": entry is not None, "message": message, "entry": entry}


@router.post("/batches/{batch_id}/run")
def run_batch(batch_id: int, body: RecoveryBody | None = None) -> dict[str, Any]:
    params = body.merged_params() if body is not None else {}
    entry, message = recovery_engine.dispatch_batch_action(batch_id, "运行批次", params)
    return {"ok": entry is not None, "message": message, "entry": entry}


@router.post("/batches/{batch_id}/recover")
def recover_batch(batch_id: int, body: RecoveryBody | None = None) -> dict[str, Any]:
    params = body.merged_params() if body is not None else {}
    entry, message = recovery_engine.dispatch_batch_action(batch_id, "恢复办理", params)
    return {"ok": entry is not None, "message": message, "entry": entry}


@router.get("/reviews/{review_id}/signature")
def trace_signature(review_id: int) -> dict[str, Any]:
    """按复核记录回查原签字（签字编号、签字人、时间、摘要与原文）。"""
    from app.store import store

    row = store.find("review", review_id)
    if row is None:
        return {"ok": False, "message": f"人工复核 {review_id} 不存在"}
    return {
        "ok": True,
        "review_id": review_id,
        "review_no": row.get("复核编号"),
        "status": row.get("status"),
        "signature": row.get("signature"),
        "review_opinion": row.get("复核意见"),
        "original_text": row.get("原文"),
        "text_hash": row.get("原文哈希"),
        "trace": recovery_engine.signature_trace(
            (row.get("signature") or {}).get("签字编号", "")
        ),
    }


@router.post("/reviews/{review_id}/confirm")
def confirm_review(review_id: int, body: RecoveryBody | None = None) -> dict[str, Any]:
    """通过恢复接口确认人工复核（留存原签字并保护对应条款不被恢复领取）。"""
    params = body.merged_params() if body is not None else {}
    entry, message = SERVICES["review"].run_action(review_id, "复核确认", params)
    return {"ok": entry is not None, "message": message, "entry": entry}


@router.get("/pending-reviews")
def pending_reviews(batch_no: str | None = None) -> dict[str, Any]:
    """批量审核中待重新判断/待复核项清单（按原文去重后的复核单）。"""
    items = recovery_engine.pending_reviews(batch_no)
    return {"ok": True, "total": len(items), "items": items}


class RetryRequestBody(BaseModel):
    batch_id: int | None = None
    batch_no: str | None = None
    clause_no: str
    request_id: str | None = None
    credential: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


@router.post("/requests")
def submit_retry(body: RetryRequestBody) -> dict[str, Any]:
    """提交同一失败条款的重试请求（登记为在途，可与版本启用形成冲突账）。"""
    params = dict(body.params or {})
    if body.request_id:
        params["request_id"] = body.request_id
    if body.credential:
        params["credential"] = body.credential
    req, error = recovery_engine.submit_retry_request(
        batch_id=body.batch_id,
        batch_no=body.batch_no,
        clause_no=body.clause_no,
        params=params,
    )
    if req is None:
        return {"ok": False, "message": error}
    return {"ok": True, "message": f"重试请求 {req['request_id']} 已提交，等待返回", "request": req}


@router.post("/requests/{request_id}/complete")
def complete_retry(request_id: str, body: RecoveryBody | None = None) -> dict[str, Any]:
    """让在途重试返回：按当前启用版本完成该单条条款恢复。"""
    params = body.merged_params() if body is not None else {}
    req, error = recovery_engine.complete_retry_request(request_id, params)
    if req is None:
        return {"ok": False, "message": error}
    return {
        "ok": req.get("status") == "completed",
        "message": f"重试请求 {request_id} 已返回：{req.get('result', {}).get('complete_version') or error or ''}",
        "request": req,
    }
