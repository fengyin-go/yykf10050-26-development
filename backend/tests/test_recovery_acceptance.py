"""S11 验收场景：候选词表不可用时的批次继续办理、失败回查与按原范围恢复。

这些用例直接驱动领域服务与路由函数（与 HTTP 入口共享同一引擎），完整覆盖
任务书的验收脚本：

1. 新版词表缺一个类别定义 → 运行批次看到明确版本不可用原因；未知只来自跑完的推理；
2. 修复规则后仅续跑失败条款，既有结果编号与复核状态不动；
3. 两个恢复请求分别放在新版启用前后，失败条款最终采用完整规则版本、同一枚办理凭据；
4. 人工已确认项目不能被恢复领取，原签字可查、不再出现在待复核；
5. 运行故障与模型判未知分别记账；同一原文恢复不重复提交复核；单条失败可恢复。
"""
from __future__ import annotations

import os

# 允许通过环境变量指定独立数据库；默认仍走 backend/runtime（已被 .gitignore 忽略）。
os.environ.setdefault("WORKBENCH_DB", "/tmp/s11_recovery_pytest.sqlite3")

import pytest

from app.schemas import ActionPayload
from app.services import SERVICES
from app.services.recovery import (
    FAULT_VERSION_UNAVAILABLE,
    LEGACY_VERSION_ID,
    NEW_VERSION_ID,
    MISSING_CATEGORY,
    SCENARIO_BATCH_NO,
    recovery_engine as eng,
)
from app.store import store
from app.routers import resource as resource_router
from app.routers import recovery as recovery_router

BATCH = SERVICES["batch"]
REVIEW = SERVICES["review"]
RISK_MODEL = SERVICES["risk_model"]

LEGACY_FULL = "WL-LEGACY-1.0.0+R-LEGACY-1.0.0"
NEW_FULL = "WL-NEW-2.0.0+R-NEW-2.0.0"
C2 = "CLAUSE-S11-02"
C3 = "CLAUSE-S11-03"
C4 = "CLAUSE-S11-04"


@pytest.fixture()
def scenario():
    """每个用例都从验收初始态开始：重置状态、登记固定批次（不运行）。"""
    setup = eng.setup_acceptance({})
    assert setup["ok"] is True
    batch_id = setup["batch_id"]
    yield {"batch_id": batch_id, "batch_no": SCENARIO_BATCH_NO}
    # 用例结束后回到干净验收态，避免影响同进程其他测试。
    eng.reset()


def run_batch(ctx, params=None):
    entry, message = BATCH.run_action(ctx["batch_id"], "运行批次", params or {})
    assert entry is not None, message
    return entry, message


def recover(ctx, params):
    entry, message = BATCH.run_action(ctx["batch_id"], "恢复办理", params)
    return entry, message


def case_of(entry):
    return entry["recovery"]


def clause(case, clause_no):
    return next(c for c in case["clauses"] if c["clause_no"] == clause_no)


def s11_reviews():
    return [
        r for r in store.rows("review")
        if str(r.get("复核编号", "")).startswith("REVI-S11-")
    ]


def review_by_no(no):
    return next(r for r in s11_reviews() if r["复核编号"] == no)


# ---------------------------------------------------------------------------
# 验收第一步：新版词表缺类别定义，批次运行出明确的版本不可用原因
# ---------------------------------------------------------------------------

class TestBrokenVocabInitialRun:
    def test_registry_starts_with_missing_category(self, scenario):
        state = eng.public_state()
        new = state["versions"][NEW_VERSION_ID]
        legacy = state["versions"][LEGACY_VERSION_ID]
        assert new["valid"] is False
        assert MISSING_CATEGORY in new["missing_categories"]
        assert new["status"] == "不可用"
        assert legacy["valid"] is True
        assert legacy["enabled"] is True

    def test_batch_records_version_unavailable_and_model_unknown_separately(self, scenario):
        entry, message = run_batch(scenario)
        case = case_of(entry)
        summary = case["summary"]

        # 4 条原文：2 条落在缺失类别（运行故障），1 条明确结论，1 条跑完判未知。
        assert summary["scope_total"] == 4
        assert summary["failed"] == 2
        assert summary["runtime_fault_total"] == 2
        assert summary["success"] == 1
        assert summary["model_unknown"] == 1

        c2 = clause(case, C2)
        c3 = clause(case, C3)
        c4 = clause(case, C4)
        c1 = clause(case, "CLAUSE-S11-01")

        for c in (c2, c3):
            assert c["last_outcome"] == "failed"
            assert c["inference_completed"] is False
            assert c["fault_kind"] == "runtime_fault"
            assert c["fault_code"] == FAULT_VERSION_UNAVAILABLE
            assert c["risk_level"] is None  # 失败条款绝不能被写成「未知」
            assert "版本不可用" in c["fail_reason"]
            assert "新版候选词表" in c["fail_reason"]
            assert MISSING_CATEGORY in c["fail_reason"]
            assert NEW_FULL in c["fail_reason"]
            assert c["attempts"][-1]["outcome"] == "failed"

        # 未知只可能来自已经跑完的推理。
        assert c4["last_outcome"] == "unknown"
        assert c4["inference_completed"] is True
        assert c4["risk_level"] == "未知"
        assert c4["fault_kind"] is None
        assert c4["adopted_complete_version"] == NEW_FULL

        assert c1["last_outcome"] == "success"
        assert c1["risk_level"] == "高风险"
        assert c1["adopted_complete_version"] == NEW_FULL

        # 回查接口能拿到完整失败账。
        lookback = eng.lookup_failures(SCENARIO_BATCH_NO)
        assert lookback["failure_count"] == 2
        reasons = {f["clause_no"]: f["fail_reason"] for f in lookback["failures"]}
        assert MISSING_CATEGORY in reasons[C2] and MISSING_CATEGORY in reasons[C3]
        assert all(len(f["failed_attempts"]) == 1 for f in lookback["failures"])

        # 异常批次凭据每批仅一枚，绑定原业务范围。
        cred = case["credential"]
        assert cred["credential_id"] == f"CRED-{SCENARIO_BATCH_NO}"
        assert cred["token"].startswith("EXC-")
        assert set(cred["scope"]["clause_nos"]) == {
            "CLAUSE-S11-01", C2, C3, C4
        }
        # 整个案例只有一枚凭据对象（不是凭据内字段数）。
        live_cred = eng.state["cases"][SCENARIO_BATCH_NO]["credential"]
        assert live_cred["credential_id"] == cred["credential_id"]
        assert len(eng.state["cases"]) == 1

        # 已跑完推理的条款有稳定评估编号；失败条款此时尚无结果编号投影。
        risk_rows = {r["评估编号"]: r for r in store.rows("risk_result")}
        assert "RISK-S11-01" in risk_rows and "RISK-S11-04" in risk_rows
        assert "RISK-S11-02" not in risk_rows and "RISK-S11-03" not in risk_rows
        assert risk_rows["RISK-S11-04"]["风险等级"] == "未知"
        assert risk_rows["RISK-S11-04"]["完整规则版本"] == NEW_FULL

        # 未知条款自动进入待复核，且按原文去重键登记。
        pending = eng.pending_reviews(SCENARIO_BATCH_NO)
        assert [(p["review_no"], p["clause_no"]) for p in pending] == [
            ("REVI-S11-04", "CLAUSE-S11-04")
        ]
        assert review_by_no("REVI-S11-04")["status"] == "待确认"

        # 批次行本身在统一列表中带有 recovery 快照与凭据号。
        batch_row = store.find("batch", scenario["batch_id"])
        assert batch_row["abnormal"] is True
        assert batch_row["办理凭据"] == cred["credential_id"]
        assert "版本不可用" in message or "运行故障 2 条" in message


# ---------------------------------------------------------------------------
# 验收第二步：修复规则后仅续跑失败条款，旧编号与复核状态不动
# ---------------------------------------------------------------------------

class TestRepairAndScopedResume:
    def test_repair_then_recovery_before_enable_uses_legacy_and_keeps_ids(self, scenario):
        entry, _ = run_batch(scenario)
        case = case_of(entry)
        token = case["credential"]["token"]

        # 记录修复前的结果编号/复核状态基线。
        risk_before = {
            r["评估编号"]: dict(r)
            for r in store.rows("risk_result")
            if str(r.get("评估编号", "")).startswith("RISK-S11-")
        }
        review_before = {r["复核编号"]: dict(r) for r in s11_reviews()}
        c1_attempts_before = clause(case, "CLAUSE-S11-01")["attempt_count"]
        c4_attempts_before = clause(case, C4)["attempt_count"]

        ok, repair_msg, versions = eng.registry_action("repair", {})
        assert ok is True
        assert versions[NEW_VERSION_ID]["valid"] is True
        assert versions[NEW_VERSION_ID]["missing_categories"] == []
        # 修复 ≠ 启用：新版仍未启用，恢复按受理时刻状态回退旧版。
        assert versions[NEW_VERSION_ID]["enabled"] is False
        assert "违约责任" in repair_msg

        entry, message = recover(
            scenario,
            {"credential": token, "request_id": "REC-BEFORE-ENABLE"},
        )
        case = case_of(entry)
        receipt = case["last_receipt"]

        # 只办理两条失败条款；C1/C4 连尝试次数都不增加。
        processed = {r["clause_no"] for r in receipt["results"]}
        assert processed == {C2, C3}
        assert receipt["unchanged_scope"] == ["CLAUSE-S11-01", C4]
        c1 = clause(case, "CLAUSE-S11-01")
        c4 = clause(case, C4)
        assert c1["attempt_count"] == c1_attempts_before == 1
        assert c4["attempt_count"] == c4_attempts_before == 1
        assert c1["adopted_complete_version"] == NEW_FULL  # 未被恢复改写

        # 启用前的恢复采用可运行旧版完整规则版本。
        assert receipt["policy"] == "legacy_fallback"
        assert receipt["rule_version"] == LEGACY_FULL
        assert clause(case, C2)["adopted_complete_version"] == LEGACY_FULL
        assert clause(case, C3)["adopted_complete_version"] == LEGACY_FULL

        # 失败条款首次取得稳定结果编号并投影；两条模糊结论进入复核。
        risk_after = {
            r["评估编号"]: r for r in store.rows("risk_result")
            if str(r.get("评估编号", "")).startswith("RISK-S11-")
        }
        assert set(risk_after) == {"RISK-S11-01", "RISK-S11-02", "RISK-S11-03", "RISK-S11-04"}
        assert risk_after["RISK-S11-02"]["完整规则版本"] == LEGACY_FULL
        assert risk_after["RISK-S11-03"]["完整规则版本"] == LEGACY_FULL

        reviews = {r["复核编号"]: r for r in s11_reviews()}
        assert set(reviews) == {"REVI-S11-02", "REVI-S11-03", "REVI-S11-04"}
        assert reviews["REVI-S11-02"]["status"] == "待确认"
        assert reviews["REVI-S11-03"]["status"] == "待确认"
        # 既有 REVI-S11-04 的编号与状态不动。
        assert reviews["REVI-S11-04"]["id"] == review_before["REVI-S11-04"]["id"]
        assert reviews["REVI-S11-04"]["status"] == "待确认"
        assert risk_after["RISK-S11-01"]["id"] == risk_before["RISK-S11-01"]["id"]
        assert risk_after["RISK-S11-04"]["id"] == risk_before["RISK-S11-04"]["id"]

        # 同一 request_id 重放：幂等返回原回执，不新增凭据使用、不重复评估。
        uses_before = len(case["credential"]["uses"])
        entry2, msg2 = recover(
            scenario,
            {"credential": token, "request_id": "REC-BEFORE-ENABLE"},
        )
        case2 = case_of(entry2)
        assert len(case2["credential"]["uses"]) == uses_before
        assert case2["last_receipt"].get("idempotent_replay") is True
        assert "已受理" in msg2

        # 凭据始终只有一枚，第一次使用记录了启用前的旧版定版。
        assert case["credential"]["credential_id"] == f"CRED-{SCENARIO_BATCH_NO}"
        assert len(eng.state["cases"][SCENARIO_BATCH_NO]["credential"]["uses"]) == 1
        use1 = case["credential"]["uses"][0]
        assert use1["use_seq"] == 1
        assert use1["request_id"] == "REC-BEFORE-ENABLE"
        assert use1["complete_version"] == LEGACY_FULL


# ---------------------------------------------------------------------------
# 验收第三步：两个恢复请求分置新版启用前后，核对最终版本与同一凭据
# ---------------------------------------------------------------------------

class TestTwoRecoveryRequestsAroundEnable:
    def _prepare_to_r1(self, scenario):
        entry, _ = run_batch(scenario)
        token = case_of(entry)["credential"]["token"]
        eng.registry_action("repair", {})
        entry, _ = recover(
            scenario, {"credential": token, "request_id": "REC-BEFORE-ENABLE"}
        )
        return token

    def test_before_and_after_enable_adopt_complete_versions_with_one_credential(self, scenario):
        token = self._prepare_to_r1(scenario)

        # 启用新版（修复后校验通过）。
        ok, enable_msg, versions = eng.registry_action("enable_new", {})
        assert ok is True
        assert versions[NEW_VERSION_ID]["enabled"] is True
        assert versions[LEGACY_VERSION_ID]["enabled"] is False
        assert NEW_FULL in enable_msg

        # 第二个恢复请求放在启用之后，用凭据编号而非 token 也能受理。
        cred_id = f"CRED-{SCENARIO_BATCH_NO}"
        entry, message = recover(
            scenario, {"credential": cred_id, "request_id": "REC-AFTER-ENABLE"}
        )
        case = case_of(entry)
        receipt = case["last_receipt"]

        assert receipt["policy"] == "new_active"
        assert receipt["rule_version"] == NEW_FULL
        processed = {r["clause_no"] for r in receipt["results"]}
        assert processed == {C2, C3}

        # 失败条款最终采用的完整规则版本 = 新版完整版本。
        assert clause(case, C2)["adopted_complete_version"] == NEW_FULL
        assert clause(case, C3)["adopted_complete_version"] == NEW_FULL
        assert clause(case, C2)["risk_level"] == "高风险"  # 新版精细词表强命中

        # 同一结果编号原地刷新：RISK-S11-02/03 的模块行 id 与评估编号不变。
        risk_rows = {r["评估编号"]: r for r in store.rows("risk_result")}
        assert risk_rows["RISK-S11-02"]["完整规则版本"] == NEW_FULL
        assert risk_rows["RISK-S11-03"]["完整规则版本"] == NEW_FULL

        # 同一原文的复核不重复提交：每条原文仍只有一张复核单，状态保持待确认。
        for no, text_key in [("REVI-S11-02", C2), ("REVI-S11-03", C3)]:
            rows = [r for r in s11_reviews() if r.get("关联条款") == text_key]
            assert len(rows) == 1
            assert rows[0]["复核编号"] == no
            assert rows[0]["status"] == "待确认"
        assert len(s11_reviews()) == 3

        # 两枚恢复请求共用同一枚办理凭据，两次使用的版本快照分别为旧/新。
        cred = case["credential"]
        assert cred["credential_id"] == f"CRED-{SCENARIO_BATCH_NO}"
        assert cred["use_count"] == 2
        uses = cred["uses"]
        assert [u["request_id"] for u in uses] == [
            "REC-BEFORE-ENABLE", "REC-AFTER-ENABLE"
        ]
        assert uses[0]["complete_version"] == LEGACY_FULL
        assert uses[1]["complete_version"] == NEW_FULL
        # 两次使用都挂在同一枚凭据下，凭据对象全批只有一个。
        assert cred["credential_id"] == f"CRED-{SCENARIO_BATCH_NO}"
        assert len(eng.state["cases"][SCENARIO_BATCH_NO]["credential"]["uses"]) == 2

        # 版本切换冲突已落账，且处置结论明确（按受理时刻启用版本定版）。
        conflicts = case["conflicts"]
        switch = {c["clause_no"]: c for c in conflicts if c["type"] == "rule_version_conflict"}
        assert set(switch) == {C2, C3}
        assert switch[C2]["from_complete_version"] == LEGACY_FULL
        assert switch[C2]["to_complete_version"] == NEW_FULL
        assert "启用版本快照" in switch[C2]["resolution"]

        # 批量审核待复核清单包含三张待确认复核（含首批未知条款）。
        pending_nos = {p["review_no"] for p in eng.pending_reviews(SCENARIO_BATCH_NO)}
        assert pending_nos == {"REVI-S11-02", "REVI-S11-03", "REVI-S11-04"}

        # 错误凭据被拒绝。
        entry_bad, msg_bad = recover(scenario, {"credential": "EXC-NOPE"})
        assert entry_bad is None
        assert "无效" in msg_bad


# ---------------------------------------------------------------------------
# 验收第四步：人工确认一条后再次处理失败批次，原签字可查且不再进待复核
# ---------------------------------------------------------------------------

class TestHumanConfirmedProtected:
    def _run_through_r2(self, scenario):
        entry, _ = run_batch(scenario)
        token = case_of(entry)["credential"]["token"]
        eng.registry_action("repair", {})
        recover(scenario, {"credential": token, "request_id": "REC-BEFORE-ENABLE"})
        eng.registry_action("enable_new", {})
        entry, _ = recover(
            scenario,
            {"credential": f"CRED-{SCENARIO_BATCH_NO}", "request_id": "REC-AFTER-ENABLE"},
        )
        return entry

    def test_confirmed_item_has_original_signature_and_is_not_reclaimed(self, scenario):
        self._run_through_r2(scenario)
        c2_review = review_by_no("REVI-S11-02")

        # 人工确认 C2 的复核意见（带签字人）。
        confirmed, message = REVIEW.run_action(
            c2_review["id"],
            "复核确认",
            {"signer": "法务-林砚", "opinion": "违约金条款风险属实，按高风险口径确认。"},
        )
        assert confirmed is not None, message
        sig = confirmed["signature"]
        assert sig["签字编号"].startswith("SIG-REVI-S11-02-")
        assert sig["签字人"] == "法务-林砚"
        assert sig["签字时间"]
        assert len(sig["签字摘要"]) == 16
        assert confirmed["status"] == "已确认"
        assert confirmed["复核意见"] == "违约金条款风险属实，按高风险口径确认。"

        # 引擎侧条款进入受保护状态。
        case = eng.state["cases"][SCENARIO_BATCH_NO]
        c2 = clause(case, C2)
        assert c2["human_confirmed"] is True
        assert c2["recovery_state"] == "protected"
        assert c2["signature"]["签字编号"] == sig["签字编号"]
        assert case["confirmed_conclusions"][0]["signature"]["签字编号"] == sig["签字编号"]

        # 再次处理失败批次（默认 open 范围）：已确认项被保护跳过，不被领取。
        entry, message = recover(
            scenario,
            {"credential": f"CRED-{SCENARIO_BATCH_NO}", "request_id": "REC-FINAL-PASS"},
        )
        receipt = case_of(entry)["last_receipt"]
        protected = receipt["protected_skipped"]
        assert [p["clause_no"] for p in protected] == [C2]
        assert protected[0]["signature_id"] == sig["签字编号"]
        assert receipt["results"] == []  # 其余失败条款此前均已恢复且版本最新

        # 即使显式点名领取该条款（scope=all + clause_nos），仍然跳过。
        entry2, _ = recover(
            scenario,
            {
                "credential": f"CRED-{SCENARIO_BATCH_NO}",
                "request_id": "REC-CLAIM-C2",
                "scope": "all",
                "clause_nos": [C2],
            },
        )
        receipt2 = case_of(entry2)["last_receipt"]
        assert [p["clause_no"] for p in receipt2["protected_skipped"]] == [C2]
        assert {r["clause_no"] for r in receipt2["results"]} == set()

        # 原签字仍在原处、字节级不变，意见未回退。
        c2_row = store.find("review", c2_review["id"])
        assert c2_row["status"] == "已确认"
        assert c2_row["signature"] == sig
        assert c2_row["复核意见"] == "违约金条款风险属实，按高风险口径确认。"

        # 重复确认同一复核：幂等返回原签字，不重新签署。
        again, msg_again = REVIEW.run_action(c2_review["id"], "复核确认", {"signer": "别人"})
        assert again["signature"]["签字编号"] == sig["签字编号"]
        assert "保持不变" in msg_again

        # 待复核清单不再出现 REVI-S11-02，且同一原文没有第二张复核单。
        pending = eng.pending_reviews(SCENARIO_BATCH_NO)
        pending_nos = {p["review_no"] for p in pending}
        assert "REVI-S11-02" not in pending_nos
        assert pending_nos == {"REVI-S11-03", "REVI-S11-04"}
        c2_review_rows = [r for r in s11_reviews() if r.get("关联条款") == C2]
        assert len(c2_review_rows) == 1
        assert c2_review_rows[0]["status"] == "已确认"

        # 原签字可回查（含原文与最终采用版本）。
        trace = eng.signature_trace(sig["签字编号"])
        assert trace["found"] is True
        assert trace["clause_no"] == C2
        assert trace["signature"]["签字人"] == "法务-林砚"
        assert trace["original_text"].startswith("乙方逾期交货")
        assert trace["adopted_complete_version"] == NEW_FULL

        # 案例汇总：人工确认 1、受保护 1、待复核 2。
        case_after = eng.state["cases"][SCENARIO_BATCH_NO]
        eng._recompute_summary(case_after)
        assert case_after["summary"]["review_confirmed"] == 1
        assert case_after["summary"]["human_confirmed_protected"] == 1
        assert case_after["summary"]["review_pending"] == 2


# ---------------------------------------------------------------------------
# 单条失败恢复 + 失败回查历史保留
# ---------------------------------------------------------------------------

class TestSingleClauseRecovery:
    def test_recover_one_failed_clause_only(self, scenario):
        entry, _ = run_batch(scenario)
        token = case_of(entry)["credential"]["token"]

        # 只恢复 C3 单条（启用前 → 旧版）。
        entry, _ = recover(
            scenario,
            {"credential": token, "request_id": "REC-C3-ONLY", "clause_nos": [C3]},
        )
        case = case_of(entry)
        assert {r["clause_no"] for r in case["last_receipt"]["results"]} == {C3}
        assert clause(case, C3)["last_outcome"] == "success"
        assert clause(case, C3)["adopted_complete_version"] == LEGACY_FULL
        assert clause(case, C2)["last_outcome"] == "failed"  # C2 仍待恢复
        assert clause(case, C2)["attempt_count"] == 1

        # 回查仍能看到 C2 的失败原因与 C3 的历史失败尝试。
        lookback = eng.lookup_failures(SCENARIO_BATCH_NO)
        nos = {f["clause_no"]: f for f in lookback["failures"]}
        assert C2 in nos and C3 in nos
        assert nos[C2]["current_state"] == "失败"
        assert len(nos[C3]["failed_attempts"]) == 1  # 首批失败记录保留可回查

        # 再恢复 C2，全部失败清零。
        entry, _ = recover(
            scenario,
            {"credential": token, "request_id": "REC-C2-ONLY", "clause_nos": [C2]},
        )
        case = case_of(entry)
        assert clause(case, C2)["last_outcome"] == "success"
        assert case["summary"]["failed"] == 0
        lookback = eng.lookup_failures(SCENARIO_BATCH_NO)
        # 历史失败账仍在（回查不抹除），但当前无失败条款。
        assert lookback["failure_count"] == 2


# ---------------------------------------------------------------------------
# 在途重试与启用请求冲突
# ---------------------------------------------------------------------------

class TestPendingRetryConflict:
    def test_retry_in_flight_across_enable_resolves_to_new_version(self, scenario):
        entry, _ = run_batch(scenario)
        token = case_of(entry)["credential"]["token"]

        # 同一失败条款的重试请求先提交，尚未返回。
        req, err = eng.submit_retry_request(
            batch_id=scenario["batch_id"],
            clause_no=C2,
            params={"request_id": "REQ-C2-RACE", "credential": token},
        )
        assert err is None and req["status"] == "pending"
        assert req["batch_no"] == SCENARIO_BATCH_NO

        # 修复并启用新版时，在途重试被标记冲突并落冲突账。
        eng.registry_action("repair", {})
        ok, _, _ = eng.registry_action("enable_new", {})
        assert ok is True
        pending = eng.public_state()["pending_requests"]
        race = next(r for r in pending if r["request_id"] == "REQ-C2-RACE")
        assert race["conflicted"] is True

        case = eng.state["cases"][SCENARIO_BATCH_NO]
        conflict = next(
            c for c in case["conflicts"]
            if c["trigger"] == "enable_during_pending_retry" and c["clause_no"] == C2
        )
        assert conflict["to_complete_version"] == NEW_FULL

        # 重试请求此时返回：按启用后的新版快照定版。
        done, err = eng.complete_retry_request("REQ-C2-RACE", {})
        assert err is None
        assert done["status"] == "completed"
        assert done["result"]["complete_version"] == NEW_FULL
        assert clause(case, C2)["adopted_complete_version"] == NEW_FULL

        # 重复完成幂等。
        again, _ = eng.complete_retry_request("REQ-C2-RACE", {})
        assert again["status"] == "completed"


# ---------------------------------------------------------------------------
# 通用 HTTP 动作契约（路由函数直调，覆盖 params/平铺参数合并）
# ---------------------------------------------------------------------------

class TestHttpActionContract:
    def test_generic_action_route_accepts_params_and_flat_credential(self, scenario):
        bid = scenario["batch_id"]
        # 走统一资源路由：POST /api/batch/{id}/actions 的处理函数。
        payload = ActionPayload(action="运行批次", params={})
        result = resource_router.run_action("batch", bid, payload)
        assert result.ok is True
        assert result.entry["recovery"]["summary"]["runtime_fault_total"] == 2
        token = result.entry["recovery"]["credential"]["token"]

        # 平铺 credential 字段（extra=allow）也能被路由合并进 params。
        payload2 = ActionPayload(
            action="恢复办理",
            credential=token,
            request_id="HTTP-FLAT-R1",
        )
        result2 = resource_router.run_action("batch", bid, payload2)
        assert result2.ok is True
        assert result2.entry["recovery"]["last_receipt"]["policy"] == "legacy_fallback"

        # 专用恢复路由：失败回查与待复核清单。
        lb = recovery_router.lookup_failures(SCENARIO_BATCH_NO)
        assert lb["ok"] is True and lb["failure_count"] == 2
        pr = recovery_router.pending_reviews(SCENARIO_BATCH_NO)
        assert pr["ok"] is True and pr["total"] >= 1

        # 风险模型模块上的「启用新版规则」动作也能驱动同一引擎（先修复）。
        eng.registry_action("repair", {})
        model_rows = store.rows("risk_model")
        model_id = model_rows[0]["id"]
        mr = resource_router.run_action(
            "risk_model", model_id, ActionPayload(action="启用新版规则", params={})
        )
        assert mr.ok is True
        assert mr.entry["recovery_registry"][NEW_VERSION_ID]["enabled"] is True

    def test_recovery_router_setup_and_state(self):
        setup = recovery_router.setup_acceptance()
        assert setup["ok"] is True
        assert setup["batch_no"] == SCENARIO_BATCH_NO
        state = recovery_router.recovery_state()
        assert state["scenario"]["missing_category"] == MISSING_CATEGORY
        recovery_router.reset_scenario()


class TestCustomBatchScope:
    def test_create_batch_with_own_clauses_and_single_clause_recovery(self):
        eng.reset()
        try:
            entry, missing = BATCH.create_entry(
                {
                    "批次编号": "BATCH-CUSTOM-01",
                    "合同数量": 2,
                    "审核进度": "待运行",
                    "clauses": [
                        {"clause_no": "CUSTOM-1", "category": MISSING_CATEGORY,
                         "text": "甲方违约的，应按约定支付违约金并赔偿损失。"},
                        {"clause_no": "CUSTOM-2", "category": "生效条件",
                         "text": "本合同自各方签署之日起成立，未尽事宜另行协商。"},
                    ],
                }
            )
            assert entry is not None and not missing
            assert entry["clauses"] and entry["recovery_scope_provided"] is True

            result = resource_router.run_action(
                "batch", entry["id"], ActionPayload(action="运行批次", params={})
            )
            assert result.ok is True, result.message
            case = result.entry["recovery"]
            nos = {c["clause_no"]: c for c in case["clauses"]}
            assert set(nos) == {"CUSTOM-1", "CUSTOM-2"}
            # 自定义范围同样落在验收环境的缺类别缺陷上。
            assert nos["CUSTOM-1"]["last_outcome"] == "failed"
            assert "版本不可用" in nos["CUSTOM-1"]["fail_reason"]
            assert MISSING_CATEGORY in nos["CUSTOM-1"]["fail_reason"]
            # 类别完整但无词项命中：推理跑完判未知，而不是版本故障。
            assert nos["CUSTOM-2"]["last_outcome"] == "unknown"
            assert nos["CUSTOM-2"]["inference_completed"] is True

            # 单条恢复 CUSTOM-1：启用前回退旧版，只处理点名条款。
            rec = resource_router.run_action(
                "batch",
                entry["id"],
                ActionPayload(action="恢复办理", params={"clause_nos": ["CUSTOM-1"]}),
            )
            assert rec.ok is True, rec.message
            rec_case = rec.entry["recovery"]
            processed = {r["clause_no"] for r in rec_case["last_receipt"]["results"]}
            assert processed == {"CUSTOM-1"}
            c1 = next(c for c in rec_case["clauses"] if c["clause_no"] == "CUSTOM-1")
            assert c1["last_outcome"] == "success"
            assert c1["adopted_complete_version"] == LEGACY_FULL
            c2 = next(c for c in rec_case["clauses"] if c["clause_no"] == "CUSTOM-2")
            assert c2["attempt_count"] == 1  # 未被恢复动作触碰
        finally:
            eng.reset()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
