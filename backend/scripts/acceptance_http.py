#!/usr/bin/env python3
"""S11 验收场景的 HTTP 端到端脚本（仅用标准库，可对运行中的后端执行）。

用法：
    # 先启动后端（例如）：
    WORKBENCH_DB=/tmp/s11-http.sqlite3 .venv/bin/uvicorn app.main:app --port 8011
    # 另开终端：
    .venv/bin/python scripts/acceptance_http.py http://127.0.0.1:8011

脚本按任务书顺序驱动：新版词表缺类别定义 → 运行批次看到版本不可用原因 →
修复规则 → 启用前恢复（旧版）→ 启用新版 → 启用后恢复（新版完整版本）→
人工确认一条 → 再次处理失败批次（原签字可查、不重复进待复核）。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"_http_error": exc.code, "_body": exc.read().decode("utf-8", "replace")}


def main() -> int:
    health = call("GET", "/api/health")
    check("健康检查", health.get("ok") is True, str(health.get("modules")))

    setup = call("POST", "/api/recovery/setup", {})
    check("验收场景搭建（新版缺违约责任类别）", setup.get("ok") is True, setup.get("message", ""))
    batch_id = setup["batch_id"]
    batch_no = setup["batch_no"]

    # 1) 运行一批（走统一资源动作接口，参数放在 params）。
    run = call("POST", f"/api/batch/{batch_id}/actions",
               {"action": "运行批次", "params": {}})
    check("运行批次接口 ok", run.get("ok") is True, run.get("message", ""))
    case = run["entry"]["recovery"]
    s = case["summary"]
    check("2 条运行故障 / 1 条明确结论 / 1 条模型未知",
          (s["failed"], s["success"], s["model_unknown"]) == (2, 1, 1), str(s))

    c2 = next(c for c in case["clauses"] if c["clause_no"] == "CLAUSE-S11-02")
    c4 = next(c for c in case["clauses"] if c["clause_no"] == "CLAUSE-S11-04")
    check("失败原因明确含版本与缺失类别",
          "版本不可用" in c2["fail_reason"] and "违约责任" in c2["fail_reason"]
          and "WL-NEW-2.0.0+R-NEW-2.0.0" in c2["fail_reason"], c2["fail_reason"][:120])
    check("未知仅来自已跑完的推理",
          c4["last_outcome"] == "unknown" and c4["inference_completed"] is True
          and c4["risk_level"] == "未知", "")
    check("运行故障与模型未知分开记账",
          c2["fault_kind"] == "runtime_fault" and c4["fault_kind"] is None, "")

    lb = call("GET", f"/api/recovery/cases/{batch_no}/failures")
    check("评估失败可回查（2 条失败账）", lb.get("failure_count") == 2, "")

    cred = case["credential"]
    token = cred["token"]
    cred_id = cred["credential_id"]
    check("异常批次办理凭据唯一签发", cred_id == f"CRED-{batch_no}" and token.startswith("EXC-"),
          f"{cred_id}/{token}")

    # 2) 修复规则。
    repair = call("POST", "/api/recovery/repair-rules", {})
    check("修复缺失类别定义", repair.get("ok") is True, repair.get("message", "")[:120])
    check("修复后新版可用但尚未启用",
          repair["versions"]["VOCAB-NEW-2.0"]["valid"] is True
          and repair["versions"]["VOCAB-NEW-2.0"]["enabled"] is False, "")

    # 3) 第一个恢复请求：新版启用之前（走统一动作接口，平铺 credential 验证合并）。
    r1 = call("POST", f"/api/batch/{batch_id}/actions", {
        "action": "恢复办理",
        "credential": token,
        "request_id": "HTTP-REC-BEFORE",
    })
    check("启用前恢复 ok", r1.get("ok") is True, r1.get("message", ""))
    case1 = r1["entry"]["recovery"]
    u1 = case1["credential"]["uses"][-1]
    check("启用前恢复采用可运行旧版完整规则版本",
          u1["policy"] == "legacy_fallback"
          and u1["complete_version"] == "WL-LEGACY-1.0.0+R-LEGACY-1.0.0"
          and u1["processed"] == ["CLAUSE-S11-02", "CLAUSE-S11-03"],
          u1["complete_version"])
    c1_before = next(c for c in case1["clauses"] if c["clause_no"] == "CLAUSE-S11-01")
    check("仅续跑失败条款：C1 尝试次数仍为 1 且版本仍为新版",
          c1_before["attempt_count"] == 1
          and c1_before["adopted_complete_version"] == "WL-NEW-2.0.0+R-NEW-2.0.0", "")

    # 幂等重放同一请求。
    r1_again = call("POST", f"/api/batch/{batch_id}/actions", {
        "action": "恢复办理", "credential": token, "request_id": "HTTP-REC-BEFORE",
    })
    check("同一恢复请求幂等不重复办理",
          r1_again["entry"]["recovery"]["last_receipt"].get("idempotent_replay") is True,
          r1_again.get("message", "")[:80])

    # 4) 启用新版。
    en = call("POST", "/api/recovery/enable-version", {"version": "VOCAB-NEW-2.0"})
    check("新版启用成功", en.get("ok") is True, en.get("message", "")[:120])

    # 5) 第二个恢复请求：启用之后（走专用 recover 端点，用凭据编号）。
    r2 = call("POST", f"/api/recovery/batches/{batch_id}/recover", {
        "params": {"credential": cred_id, "request_id": "HTTP-REC-AFTER"},
    })
    check("启用后恢复 ok", r2.get("ok") is True, r2.get("message", ""))
    case2 = r2["entry"]["recovery"]
    c2f = next(c for c in case2["clauses"] if c["clause_no"] == "CLAUSE-S11-02")
    c3f = next(c for c in case2["clauses"] if c["clause_no"] == "CLAUSE-S11-03")
    check("失败条款最终采用新版完整规则版本",
          c2f["adopted_complete_version"] == "WL-NEW-2.0.0+R-NEW-2.0.0"
          and c3f["adopted_complete_version"] == "WL-NEW-2.0.0+R-NEW-2.0.0",
          f"{c2f['adopted_complete_version']} / {c3f['adopted_complete_version']}")
    uses = case2["credential"]["uses"]
    check("两个恢复请求共用同一枚凭据且版本快照旧→新",
          case2["credential"]["credential_id"] == f"CRED-{batch_no}"
          and len(uses) == 2
          and uses[0]["complete_version"] == "WL-LEGACY-1.0.0+R-LEGACY-1.0.0"
          and uses[1]["complete_version"] == "WL-NEW-2.0.0+R-NEW-2.0.0",
          f"uses={[u['complete_version'] for u in uses]}")
    check("版本切换冲突已回查落账",
          len(case2["conflicts"]) >= 2 and
          all(x["to_complete_version"] == "WL-NEW-2.0.0+R-NEW-2.0.0" for x in case2["conflicts"]),
          f"{len(case2['conflicts'])} conflicts")

    pending = call("GET", "/api/recovery/pending-reviews?batch_no=" + batch_no)
    pending_nos = {p["review_no"] for p in pending["items"]}
    check("启用后待复核为 REVI-S11-02/03/04",
          pending_nos == {"REVI-S11-02", "REVI-S11-03", "REVI-S11-04"}, str(pending_nos))

    # 6) 人工确认 REVI-S11-02（先从列表找到 review id）。
    reviews = call("GET", "/api/review?size=200")
    revi02 = next(r for r in reviews["items"] if r.get("复核编号") == "REVI-S11-02")
    conf = call("POST", f"/api/review/{revi02['id']}/actions", {
        "action": "复核确认",
        "params": {"signer": "法务-林砚", "opinion": "违约金条款风险属实，按高风险口径确认。"},
    })
    check("人工确认 REVI-S11-02 并留存原签字",
          conf.get("ok") is True and bool(conf["entry"].get("signature", {}).get("签字编号")),
          conf.get("message", "")[:100])
    sig_id = conf["entry"]["signature"]["签字编号"]

    sig_trace = call("GET", f"/api/recovery/reviews/{revi02['id']}/signature")
    check("原签字可回查（人、时间、摘要、原文）",
          sig_trace.get("ok") and sig_trace["signature"]["签字编号"] == sig_id
          and sig_trace["signature"]["签字人"] == "法务-林砚"
          and sig_trace.get("original_text", "").startswith("乙方逾期交货"), sig_id)

    # 7) 再次处理失败批次（显式 scope=all 并点名已确认条款，验证不可领取）。
    r3 = call("POST", f"/api/batch/{batch_id}/actions", {
        "action": "恢复办理",
        "params": {
            "credential": token,
            "request_id": "HTTP-REC-FINAL",
            "scope": "all",
            "clause_nos": ["CLAUSE-S11-02"],
        },
    })
    check("再次处理失败批次 ok", r3.get("ok") is True, r3.get("message", ""))
    protected = r3["entry"]["recovery"]["last_receipt"].get("protected_skipped", [])
    check("人工已确认项目被保护、不能被恢复领取",
          len(protected) == 1 and protected[0]["clause_no"] == "CLAUSE-S11-02"
          and protected[0]["signature_id"] == sig_id, str(protected))

    pending2 = call("GET", "/api/recovery/pending-reviews?batch_no=" + batch_no)
    pending_nos2 = {p["review_no"] for p in pending2["items"]}
    check("确认条不再出现在待复核，且无重复复核单",
          "REVI-S11-02" not in pending_nos2
          and pending_nos2 == {"REVI-S11-03", "REVI-S11-04"}, str(pending_nos2))

    reviews2 = call("GET", "/api/review?size=200")
    revi02_after = next(r for r in reviews2["items"] if r.get("复核编号") == "REVI-S11-02")
    check("原签字与意见在原处未回退",
          revi02_after["status"] == "已确认"
          and revi02_after["signature"]["签字编号"] == sig_id
          and "风险属实" in revi02_after["复核意见"], "")

    bad = call("POST", f"/api/batch/{batch_id}/actions", {
        "action": "恢复办理", "params": {"credential": "WRONG-CRED"},
    })
    check("无效凭据被拒绝", bad.get("ok") is False and "无效" in bad.get("message", ""),
          bad.get("message", "")[:80])

    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"\n共 {len(CHECKS)} 项检查，失败 {len(failed)} 项。")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("S11 HTTP 验收场景全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
