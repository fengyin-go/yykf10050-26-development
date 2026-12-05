"""异常批次恢复领域引擎。

业务背景
--------
风险模型按「候选词表版本 + 判定规则版本」对合同条款做本地 NLP 评估。
验收环境中新版候选词表 ``VOCAB-NEW-2.0`` 故意缺少一个类别定义（违约责任），
导致整批中命中该类别的条款在**版本解析阶段**就失败（运行故障），而不是模型
推理后给出「未知」。

本引擎在通用资源骨架之外提供一条完整的异常批次办理链路：

1. 批次运行：逐条评估，运行故障（版本不可用）与模型判未知分别记账；
2. 异常批次办理凭据：每个异常批次只签发一枚凭据，凭据绑定原业务范围
   （批次、条款编号、原文哈希集合），后续恢复请求凭凭据受理；
3. 评估失败回查：保留每次尝试的版本、原因、依据与结果编号；
4. 按原业务范围恢复：只处理原批次内的失败/待重判条款，不扩大范围；
   恢复时以请求受理时刻的启用版本快照定版——新版启用前回退可运行旧版词表，
   新版启用且修复后采用新版完整规则版本；
5. 同一原文结果的恢复按原文哈希去重，不重复提交人工复核；
6. 人工已确认的复核结论（含原签字）原地保留，恢复不得领取/回退。

状态保存在 sqlite 的 ``app_state`` KV 表中；风险评估与人工复核同时投影到
``risk_result`` / ``review`` 模块行，沿用统一列表、详情与确认动作。
"""
from __future__ import annotations

import copy
import hashlib
import threading
from datetime import datetime
from typing import Any

from app.store import store

STATE_KEY = "recovery_engine_v1"

#: 验收场景固定业务编号，保证重复运行/多轮验收时编号稳定、可回查。
SCENARIO_BATCH_NO = "BATCH-S11-REC-01"
SCENARIO_BATCH_TITLE = "S11 异常批次恢复验收批"
MISSING_CATEGORY = "违约责任"

LEGACY_VERSION_ID = "VOCAB-LEGACY-1.0"
NEW_VERSION_ID = "VOCAB-NEW-2.0"

REVIEW_PENDING = "待确认"
REVIEW_CONFIRMED = "已确认"

#: 置信度低于该阈值的已完成推理也会交给人工复核（模糊条款）。
REVIEW_CONFIDENCE_THRESHOLD = 0.80

FAULT_RUNTIME = "runtime_fault"
FAULT_VERSION_UNAVAILABLE = "VERSION_UNAVAILABLE"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def text_hash(text: str) -> str:
    """原文指纹：同一原文在任意恢复轮次中都得到同一个哈希。"""
    normalized = "".join(str(text or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _full_version(vocab_version: str, rule_version: str) -> str:
    return f"{vocab_version}+{rule_version}"


def build_review_signature(review_row: dict[str, Any], signer: str, opinion: str) -> dict[str, Any]:
    """为人工复核确认生成不可变的「原签字」记录（签字编号 + 摘要指纹）。"""
    signed_at = now_text()
    review_no = str(review_row.get("复核编号") or review_row.get("id") or "REVIEW")
    seed = "|".join(
        [
            review_no,
            str(review_row.get("原文哈希") or ""),
            signer,
            opinion or "",
            signed_at,
        ]
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return {
        "签字编号": f"SIG-{review_no}-{digest[:8].upper()}",
        "签字人": signer,
        "签字时间": signed_at,
        "签字摘要": digest[:16],
        "签字方式": "复核确认动作留存（原签字，恢复不回退）",
        "签字内容": opinion or str(review_row.get("复核意见") or ""),
    }


# ---------------------------------------------------------------------------
# 词表 / 规则版本夹具
# ---------------------------------------------------------------------------

def _legacy_registry() -> dict[str, Any]:
    """可运行的旧版词表 + 旧版判定规则：类别定义完整，权重较粗。"""
    return {
        "version_id": LEGACY_VERSION_ID,
        "name": "旧版候选词表",
        "vocab_version": "WL-LEGACY-1.0.0",
        "rule_version_id": "RULE-LEGACY-1.0",
        "rule_name": "旧版判定规则",
        "rule_version": "R-LEGACY-1.0.0",
        "full_version": _full_version("WL-LEGACY-1.0.0", "R-LEGACY-1.0.0"),
        "status": "可用",
        "valid": True,
        "enabled": True,
        "missing_categories": [],
        "description": "故障恢复时可运行的旧版候选词表，类别定义完整、覆盖较粗。",
        "required_categories": [
            "付款条件", "违约责任", "争议解决", "保密义务", "生效条件",
        ],
        "categories": {
            "付款条件": {
                "definition": "约定款项支付时间、方式及逾期责任的条款类别。",
                "terms": {
                    "付款": ["低风险", 0.50],
                    "支付": ["低风险", 0.55],
                    "30日": ["低风险", 0.60],
                    "逾期支付": ["高风险", 0.90],
                },
            },
            "违约责任": {
                "definition": "约定违约情形、违约金与损失赔偿责任的条款类别。",
                "terms": {
                    "违约": ["中风险", 0.60],
                    "违约金": ["中风险", 0.62],
                    "赔偿": ["中风险", 0.55],
                    "损失": ["中风险", 0.50],
                },
            },
            "争议解决": {
                "definition": "约定争议解决方式与管辖机构的条款类别。",
                "terms": {
                    "争议": ["中风险", 0.60],
                    "管辖": ["高风险", 0.85],
                    "诉讼": ["高风险", 0.90],
                    "仲裁": ["高风险", 0.88],
                },
            },
            "保密义务": {
                "definition": "约定保密信息范围与泄露责任的条款类别。",
                "terms": {
                    "保密": ["中风险", 0.70],
                    "泄露": ["高风险", 0.90],
                    "商业秘密": ["高风险", 0.92],
                },
            },
            "生效条件": {
                "definition": "约定合同成立、生效条件与签署方式的条款类别。",
                "terms": {
                    "签字盖章": ["低风险", 0.40],
                    "盖章": ["低风险", 0.45],
                    "生效": ["低风险", 0.50],
                },
            },
        },
    }


def _new_registry() -> dict[str, Any]:
    """新版候选词表 + 新版判定规则：验收初始状态缺少「违约责任」类别定义。"""
    full_categories = {
        "付款条件": {
            "definition": "约定款项支付时间、方式及逾期责任的条款类别（新版细颗粒权重）。",
            "terms": {
                "逾期支付": ["高风险", 0.93],
                "滞纳金": ["高风险", 0.90],
                "支付": ["低风险", 0.55],
                "30日": ["低风险", 0.65],
            },
        },
        "违约责任": {
            "definition": "约定违约情形、违约金比例与损失赔偿责任的条款类别（新版补全定义）。",
            "terms": {
                "违约金": ["高风险", 0.95],
                "千分之五": ["高风险", 0.92],
                "赔偿损失": ["高风险", 0.88],
                "赔偿责任": ["中风险", 0.86],
                "违约": ["中风险", 0.72],
                "赔偿": ["中风险", 0.78],
                "损失": ["中风险", 0.70],
            },
        },
        "争议解决": {
            "definition": "约定争议解决方式与管辖机构的条款类别。",
            "terms": {
                "争议": ["中风险", 0.65],
                "管辖": ["高风险", 0.88],
                "诉讼": ["高风险", 0.92],
                "仲裁": ["高风险", 0.90],
            },
        },
        "保密义务": {
            "definition": "约定保密信息范围与泄露责任的条款类别。",
            "terms": {
                "保密": ["中风险", 0.72],
                "泄露": ["高风险", 0.92],
                "商业秘密": ["高风险", 0.95],
            },
        },
        "生效条件": {
            "definition": "约定合同成立、生效条件与签署方式的条款类别。",
            "terms": {
                "签字盖章": ["低风险", 0.42],
                "加盖公章": ["低风险", 0.48],
                "生效": ["低风险", 0.52],
            },
        },
    }
    registry = {
        "version_id": NEW_VERSION_ID,
        "name": "新版候选词表",
        "vocab_version": "WL-NEW-2.0.0",
        "rule_version_id": "RULE-NEW-2.0",
        "rule_name": "新版判定规则",
        "rule_version": "R-NEW-2.0.0",
        "full_version": _full_version("WL-NEW-2.0.0", "R-NEW-2.0.0"),
        "status": "不可用",
        "valid": False,
        "enabled": False,
        # 验收环境注入的缺陷：新版词表缺一个类别定义。
        "missing_categories": [MISSING_CATEGORY],
        "description": "新版候选词表；验收初始缺少「违约责任」类别定义，版本校验不通过。",
        "required_categories": list(full_categories.keys()),
        # 修复时用这份完整定义补回。
        "_full_categories": full_categories,
        # 初始可见类别（故意不含违约责任）。
        "categories": {
            key: value for key, value in full_categories.items() if key != MISSING_CATEGORY
        },
    }
    return registry


def _scenario_clauses() -> list[dict[str, Any]]:
    """验收批次的固定原文范围：4 条条款覆盖三种结局。

    - S11-01：新版词表中类别完整，推理正常完成，结论明确（高风险）；
    - S11-02 / S11-03：落在缺失类别「违约责任」，首批运行版本不可用；
    - S11-04：类别完整但无词项命中，推理跑完后模型判「未知」。
    """
    return [
        {
            "clause_no": "CLAUSE-S11-01",
            "category": "付款条件",
            "text": "甲方应于合同签订后30日内支付全部合同款项，逾期支付的，每日按应付金额的万分之五支付滞纳金。",
            "result_no": "RISK-S11-01",
            "review_no": "REVI-S11-01",
        },
        {
            "clause_no": "CLAUSE-S11-02",
            "category": MISSING_CATEGORY,
            "text": "乙方逾期交货的，应按每日千分之五向甲方支付违约金；造成损失的，还应赔偿全部损失。",
            "result_no": "RISK-S11-02",
            "review_no": "REVI-S11-02",
        },
        {
            "clause_no": "CLAUSE-S11-03",
            "category": MISSING_CATEGORY,
            "text": "任何一方违反合同约定造成对方损失的，应当承担相应赔偿责任。",
            "result_no": "RISK-S11-03",
            "review_no": "REVI-S11-03",
        },
        {
            "clause_no": "CLAUSE-S11-04",
            "category": "生效条件",
            "text": "本合同一式肆份，具有同等法律效力，自各方签署之日起成立。",
            "result_no": "RISK-S11-04",
            "review_no": "REVI-S11-04",
        },
    ]


#: 批量审核动作别名 → 引擎标准操作。任何一个别名都走同一条业务链路。
BATCH_ACTION_ALIASES: dict[str, str] = {
    "运行批次": "run",
    "执行批次": "run",
    "运行批量审核": "run",
    "执行批量审核": "run",
    "开始批量审核": "run",
    "批量运行": "run",
    "续跑失败条款": "resume",
    "续跑": "resume",
    "继续办理": "resume",
    "按原业务范围续跑": "resume",
    "恢复办理": "recover",
    "恢复": "recover",
    "异常批次恢复": "recover",
    "失败恢复": "recover",
    "恢复失败条款": "recover",
    "评估失败恢复": "recover",
    "重试失败条款": "recover",
    "重试": "recover",
    "按原范围恢复": "recover",
    "按原业务范围恢复": "recover",
    "失败回查": "lookup",
    "评估失败回查": "lookup",
    "异常回查": "lookup",
    "失败条款回查": "lookup",
    "回查": "lookup",
    "凭据": "credential",
    "办理凭据": "credential",
    "发放办理凭据": "credential",
    "领取办理凭据": "credential",
    "领取凭据": "credential",
    "异常批次凭据": "credential",
    "异常登记": "mark_exception",
    "修复规则": "repair",
    "修复": "repair",
    "修复词表": "repair",
    "修复新版词表": "repair",
    "补全类别定义": "repair",
    "修复缺失类别": "repair",
    "启用新版规则": "enable_new",
    "启用新版词表": "enable_new",
    "启用新版本": "enable_new",
    "启用新版": "enable_new",
    "新版启用": "enable_new",
    "启用规则": "enable_new",
    "启用旧版词表": "enable_legacy",
    "回退旧版词表": "enable_legacy",
    "启用旧版规则": "enable_legacy",
}

#: 风险模型模块上也允许直接发起词表版本治理动作。
MODEL_ACTION_ALIASES: dict[str, str] = {
    "修复规则": "repair",
    "修复词表": "repair",
    "修复新版词表": "repair",
    "补全类别定义": "repair",
    "修复缺失类别": "repair",
    "启用新版规则": "enable_new",
    "启用新版词表": "enable_new",
    "启用新版本": "enable_new",
    "启用新版": "enable_new",
    "新版启用": "enable_new",
    "启用旧版词表": "enable_legacy",
    "回退旧版词表": "enable_legacy",
    "查看词表版本": "state",
    "词表版本快照": "state",
}


class VersionUnavailable(Exception):
    """候选词表/规则版本不可用：评估未进入推理阶段。"""

    def __init__(self, code: str, reason: str, version_id: str, complete_version: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.version_id = version_id
        self.complete_version = complete_version


# ---------------------------------------------------------------------------
# 本地 NLP 评分（确定性、可回查判断依据）
# ---------------------------------------------------------------------------

SEVERITY_ORDER = {"高风险": 3, "中风险": 2, "低风险": 1, "未知": 0}


def classify_clause(text: str, category_def: dict[str, Any]) -> dict[str, Any]:
    """按类别词表做候选词匹配，输出风险等级、置信度与判断依据。

    没有任何词项命中时，说明推理流程已经跑完但模型无法判定，返回 ``未知``
    （这是模型结论，不是版本故障）。
    """
    terms = category_def.get("terms", {})
    hits: list[dict[str, Any]] = []
    best: tuple[int, float, str] | None = None  # (severity, weight, term)
    for term, spec in terms.items():
        level, weight = spec[0], float(spec[1])
        if term and term in text:
            hits.append({"词项": term, "风险等级": level, "权重": weight})
            candidate = (SEVERITY_ORDER.get(level, 0), weight, term)
            if best is None or (candidate[0], candidate[1]) > (best[0], best[1]):
                best = candidate
    if not hits or best is None:
        return {
            "outcome": "unknown",
            "risk_level": "未知",
            "confidence": 0.0,
            "evidence": f"已完成推理：类别「{category_def.get('definition', '')[:0] or ''}」候选词表未命中任何风险词项，模型判为未知",
            "matched": [],
            "needs_review": True,
        }
    level = None
    for term, spec in terms.items():
        if term == best[2]:
            level = spec[0]
            break
    confidence = round(min(0.99, max(h["权重"] for h in hits)), 2)
    evidence = "；".join(
        f"命中「{h['词项']}」→{h['风险等级']}（权重{h['权重']:.2f}）" for h in hits
    )
    needs_review = level == "未知" or confidence < REVIEW_CONFIDENCE_THRESHOLD
    return {
        "outcome": "success",
        "risk_level": level or "未知",
        "confidence": confidence,
        "evidence": evidence,
        "matched": hits,
        "needs_review": needs_review,
    }


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------

class RecoveryEngine:
    """异常批次恢复状态机；单例，状态持久化在 Store KV 中。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.state: dict[str, Any] = store.load_kv(STATE_KEY) or self._default_state()
        # 兼容旧状态：补齐运行期索引。
        self.state.setdefault("cases", {})
        self.state.setdefault("batch_index", {})
        self.state.setdefault("review_index", {})
        self.state.setdefault("review_by_id", {})
        self.state.setdefault("pending_requests", [])
        self.state.setdefault("audit", [])

    # ----- 状态初始化 / 持久化 -------------------------------------------

    def _default_state(self) -> dict[str, Any]:
        legacy = _legacy_registry()
        new = _new_registry()
        return {
            "version": 1,
            "registry": {
                "active_version_id": LEGACY_VERSION_ID,
                "epoch": 0,
                "versions": {
                    LEGACY_VERSION_ID: legacy,
                    NEW_VERSION_ID: new,
                },
                "events": [
                    {
                        "at": now_text(),
                        "type": "fixture",
                        "message": (
                            f"验收环境就绪：新版候选词表 {new['full_version']} "
                            f"缺少类别定义「{MISSING_CATEGORY}」，状态不可用；"
                            f"旧版 {legacy['full_version']} 完整可运行并处于启用状态。"
                        ),
                    }
                ],
            },
            "cases": {},
            "batch_index": {},
            "review_index": {},
            "review_by_id": {},
            "pending_requests": [],
            "audit": [],
        }

    def _persist(self) -> None:
        store.save_kv(STATE_KEY, self.state)

    def reset(self) -> dict[str, Any]:
        """恢复到验收初始状态，并清理本流程投影到标准模块的场景记录。"""
        with self._lock:
            self.state = self._default_state()
            self._persist()
            self._purge_projections()
            return self.public_state()

    def _purge_projections(self) -> None:
        """删除恢复流程投影到标准模块的场景记录（固定 S11 编号或带流程追溯字段）。"""

        def purge(module: str, predicate) -> None:
            with store.edit(module) as _:
                rows = store.rows(module)
                rows[:] = [row for row in rows if not predicate(row)]

        purge(
            "risk_result",
            lambda r: str(r.get("评估编号", "")).startswith("RISK-S11-")
            or bool(r.get("原文哈希")),
        )
        purge(
            "review",
            lambda r: str(r.get("复核编号", "")).startswith("REVI-S11-")
            or bool(r.get("dedup_key")),
        )
        purge(
            "batch",
            lambda r: str(r.get("批次编号", "")) == SCENARIO_BATCH_NO
            or bool(r.get("recovery_scenario"))
            or bool(r.get("recovery_scope_provided")),
        )

    # ----- 对外快照 -------------------------------------------------------

    def public_state(self) -> dict[str, Any]:
        reg = self.state["registry"]
        versions = {}
        for vid, ver in reg["versions"].items():
            versions[vid] = {
                "version_id": vid,
                "name": ver["name"],
                "vocab_version": ver["vocab_version"],
                "rule_version_id": ver["rule_version_id"],
                "rule_name": ver["rule_name"],
                "rule_version": ver["rule_version"],
                "完整规则版本": ver["full_version"],
                "status": ver["status"],
                "valid": ver["valid"],
                "enabled": ver["enabled"],
                "missing_categories": list(ver.get("missing_categories", [])),
                "required_categories": list(ver.get("required_categories", [])),
                "category_count": len(ver.get("categories", {})),
                "description": ver.get("description", ""),
            }
        return {
            "ok": True,
            "scenario": {
                "batch_no": SCENARIO_BATCH_NO,
                "missing_category": MISSING_CATEGORY,
                "legacy_version": LEGACY_VERSION_ID,
                "new_version": NEW_VERSION_ID,
                "note": "新版词表缺一个类别定义；运行批次后版本不可用原因可回查，"
                "修复并启用新版后恢复采用完整新版规则版本。",
            },
            "active_version_id": reg["active_version_id"],
            "epoch": reg["epoch"],
            "versions": versions,
            "cases": {
                batch_no: self.public_case(case)
                for batch_no, case in self.state["cases"].items()
            },
            "pending_requests": list(self.state.get("pending_requests", [])),
            "audit_tail": list(self.state["audit"][-20:]),
        }

    def registry_public(self) -> dict[str, Any]:
        return self.public_state()["versions"]

    def public_case(self, case: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(case)
        # 对外快照里凭据只保留使用流水摘要（完整回执在 case.last_receipt /
        # 失败回查账中），避免同一回执在凭据 uses 里嵌套膨胀。
        cred = data.get("credential")
        if cred:
            cred["use_count"] = len(cred.get("uses", []))
            for use in cred.get("uses", []):
                use.pop("receipt", None)
        return data

    # ----- 验收场景搭建 ---------------------------------------------------

    def setup_acceptance(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """重置环境并登记固定验收批次（不运行），返回批次编号与 id。"""
        params = params or {}
        with self._lock:
            self.reset()
            batch_no = str(params.get("batch_no") or SCENARIO_BATCH_NO)
            batch_row = self._insert_batch_row(batch_no)
            case = self._build_case(batch_row, _scenario_clauses(), requested=NEW_VERSION_ID)
            self.state["cases"][batch_no] = case
            self.state["batch_index"][str(batch_row["id"])] = batch_no
            self._audit("setup", f"登记验收批次 {batch_no}（id={batch_row['id']}），范围 {len(case['clauses'])} 条原文")
            self._persist()
            return {
                "ok": True,
                "batch_id": batch_row["id"],
                "batch_no": batch_no,
                "message": f"验收场景已就绪：新版词表缺少「{MISSING_CATEGORY}」类别定义，可运行批次。",
                "registry": self.registry_public(),
                "clauses": [
                    {
                        "clause_no": c["clause_no"],
                        "category": c["category"],
                        "text": c["text"],
                        "text_hash": c["text_hash"],
                    }
                    for c in case["clauses"]
                ],
            }

    def _insert_batch_row(self, batch_no: str) -> dict[str, Any]:
        with store.edit("batch") as _:
            rows = store.rows("batch")
            batch_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            row = {
                "id": batch_id,
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "批次编号": batch_no,
                "合同数量": 4,
                "审核进度": "待运行",
                "完成状态": "已登记",
                "负责人": "批量审核台",
                "附注": "S11 验收场景：新版候选词表缺少类别定义",
                "recovery_scenario": True,
            }
            rows.append(row)
        return row

    # ----- 词表版本治理 ---------------------------------------------------

    def registry_action(
        self, canonical: str, params: dict[str, Any]
    ) -> tuple[bool, str, dict[str, Any]]:
        with self._lock:
            reg = self.state["registry"]
            if canonical == "state":
                return True, "词表版本快照已读取", self.registry_public()
            if canonical == "repair":
                return self._repair_new(params)
            if canonical == "enable_new":
                return self._enable_version(NEW_VERSION_ID, params)
            if canonical == "enable_legacy":
                return self._enable_version(LEGACY_VERSION_ID, params)
            return False, f"未知的词表治理动作：{canonical}", {}

    def _repair_new(self, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        reg = self.state["registry"]
        new = reg["versions"][NEW_VERSION_ID]
        params = params or {}
        raw_missing = params.get("category") or params.get("category_name") or MISSING_CATEGORY
        missing = [raw_missing] if isinstance(raw_missing, str) else list(raw_missing)
        full = new.pop("_full_categories", None) or _new_registry()["categories"]
        restored: list[str] = []
        for category in missing:
            if category in full and category not in new["categories"]:
                new["categories"][category] = copy.deepcopy(full[category])
                restored.append(category)
        # 以完整必需类别清单校验。
        still_missing = [c for c in new["required_categories"] if c not in new["categories"]]
        new["missing_categories"] = still_missing
        new["valid"] = not still_missing
        new["status"] = "可用" if new["valid"] else "不可用"
        reg["epoch"] += 1
        message = (
            f"新版候选词表 {new['full_version']} 已补全类别定义「{'、'.join(restored or missing)}」，"
            f"版本校验{'通过（尚未启用，恢复仍按启用状态选版）' if new['valid'] else '仍缺少：' + '、'.join(still_missing)}。"
        )
        reg["events"].append({"at": now_text(), "type": "repair", "message": message})
        self._audit("repair", message)
        self._persist()
        return (not still_missing), message, self.registry_public()

    def _enable_version(self, version_id: str, params: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        reg = self.state["registry"]
        version = reg["versions"].get(version_id)
        if version is None:
            return False, f"词表版本不存在：{version_id}", self.registry_public()
        if not version.get("valid"):
            reason = (
                f"版本 {version['name']} {version['full_version']} 仍不可用："
                f"缺少类别定义「{'、'.join(version.get('missing_categories', []))}」，不能启用。"
            )
            reg["events"].append({"at": now_text(), "type": "enable_rejected", "message": reason})
            self._persist()
            return False, reason, self.registry_public()
        for vid, ver in reg["versions"].items():
            ver["enabled"] = vid == version_id
        reg["active_version_id"] = version_id
        reg["epoch"] += 1
        message = (
            f"已启用{version['name']}（完整规则版本 {version['full_version']}）；"
            "此后受理的恢复请求按该版本快照定版。"
        )
        reg["events"].append({"at": now_text(), "type": "enable", "message": message})
        # 启用时若存在尚未返回的重试请求，登记规则冲突。
        for req in self.state.get("pending_requests", []):
            if req.get("status") == "pending":
                req["conflicted"] = True
                self._add_case_conflict(
                    req.get("batch_no"),
                    clause_no=req.get("clause_no"),
                    from_version=req.get("submitted_version"),
                    to_version=version["full_version"],
                    trigger="enable_during_pending_retry",
                    request_id=req.get("request_id"),
                    resolution="启用请求与同条款重试均在途；冲突落账后，重试完成时按启用后的版本快照定版",
                )
        self._audit("enable", message)
        self._persist()
        return True, message, self.registry_public()

    # ----- 批次动作分派（通用动作接口） -----------------------------------

    def dispatch_batch_action(
        self, batch_id: int, action: str, params: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        params = params or {}
        canonical = BATCH_ACTION_ALIASES.get(action)
        if canonical is None:
            return None, f"动作「{action}」不属于批量审核可执行范围"
        with self._lock:
            batch_row = store.find("batch", int(batch_id))
            if batch_row is None:
                return None, f"批量审核 {batch_id} 不存在或已归档"
            case = self._case_for_batch(batch_row, params)

            if canonical in ("repair", "enable_new", "enable_legacy"):
                ok, message, _data = self.registry_action(canonical, params)
                entry = self._sync_batch_row(batch_row, case, message=message)
                return entry, message if ok else message
            if canonical == "state":
                entry = self._sync_batch_row(batch_row, case, message="词表版本快照已读取")
                return entry, "词表版本快照已读取"

            if canonical == "run":
                if not case.get("ran_initial"):
                    receipt = self._run_initial(case, params)
                    message = self._receipt_message(receipt, "批次首次运行完成")
                else:
                    receipt = self._process(
                        case, params, scope="failed", trigger="续跑失败条款", action_label=action
                    )
                    message = self._receipt_message(receipt, "已按原范围续跑失败条款")
            elif canonical == "resume":
                receipt = self._process(
                    case, params, scope="failed", trigger="续跑失败条款", action_label=action
                )
                message = self._receipt_message(receipt, "已仅续跑失败条款")
            elif canonical == "recover":
                receipt = self._process(
                    case,
                    params,
                    scope=str(params.get("scope") or "open"),
                    trigger="恢复办理",
                    action_label=action,
                    credential_required=True,
                )
                if receipt.get("error"):
                    return None, receipt["error"]
                message = self._receipt_message(receipt, "异常批次恢复办理完成")
            elif canonical == "lookup":
                self._persist()
                entry = self._sync_batch_row(batch_row, case, message="评估失败回查完成")
                return entry, self._lookup_message(case)
            elif canonical == "credential":
                cred = self._ensure_credential(case, reason="领取异常批次办理凭据")
                self._add_event(case, "credential", f"办理凭据 {cred['credential_id']} 已领取/核对")
                self._persist()
                entry = self._sync_batch_row(batch_row, case, message="异常批次办理凭据已就绪")
                return entry, f"异常批次办理凭据：{cred['credential_id']}（{cred['token']}），绑定批次 {case['batch_no']} 原业务范围"
            elif canonical == "mark_exception":
                case["phase"] = "异常待恢复"
                cred = self._ensure_credential(case, reason="人工登记异常批次")
                self._persist()
                entry = self._sync_batch_row(batch_row, case, message="批次已登记为异常")
                return entry, f"批次已登记异常，办理凭据 {cred['credential_id']} 已签发"

            self._persist()
            entry = self._sync_batch_row(batch_row, case, message=message)
            return entry, message

    def dispatch_model_action(
        self, model_id: int, action: str, params: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """风险模型模块上的词表治理动作：治理全局版本，并把快照挂到模型记录。"""
        params = params or {}
        canonical = MODEL_ACTION_ALIASES.get(action)
        if canonical is None:
            return None, f"动作「{action}」不属于风险模型可执行范围"
        with self._lock:
            model_row = store.find("risk_model", int(model_id))
            if model_row is None:
                return None, f"风险模型 {model_id} 不存在或已归档"
            ok, message, data = self.registry_action(canonical, params)
            with store.edit("risk_model") as _:
                row = store.find("risk_model", int(model_id))
                row["recovery_registry"] = data
                row["last_recovery_action"] = action
                row["last_recovery_message"] = message
                entry = dict(row)
            return entry, message

    # ----- 案例登记 -------------------------------------------------------

    def _case_for_batch(
        self, batch_row: dict[str, Any], params: dict[str, Any]
    ) -> dict[str, Any]:
        batch_id = int(batch_row["id"])
        batch_no = str(batch_row.get("批次编号") or f"BATCH-{batch_id:04d}")
        existing_no = self.state["batch_index"].get(str(batch_id))
        if existing_no and existing_no in self.state["cases"]:
            return self.state["cases"][existing_no]
        if batch_no in self.state["cases"]:
            self.state["batch_index"][str(batch_id)] = batch_no
            return self.state["cases"][batch_no]
        clauses = params.get("clauses") or batch_row.get("clauses")
        if not clauses:
            clauses = _scenario_clauses()
        case = self._build_case(batch_row, clauses, requested=NEW_VERSION_ID)
        self.state["cases"][batch_no] = case
        self.state["batch_index"][str(batch_id)] = batch_no
        self._audit("register", f"批次 {batch_no}（id={batch_id}）纳入异常恢复链路")
        self._persist()
        return case

    def _build_case(
        self,
        batch_row: dict[str, Any],
        raw_clauses: list[dict[str, Any]],
        requested: str,
    ) -> dict[str, Any]:
        batch_id = int(batch_row["id"])
        batch_no = str(batch_row.get("批次编号") or f"BATCH-{batch_id:04d}")
        clauses: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_clauses, start=1):
            text = str(raw.get("text") or raw.get("条款内容") or raw.get("原文") or "")
            clause_no = str(
                raw.get("clause_no")
                or raw.get("条款编号")
                or f"CLAUSE-{batch_id:04d}-{idx:02d}"
            )
            category = str(raw.get("category") or raw.get("条款分类") or "未分类")
            result_no = str(raw.get("result_no") or f"RISK-{batch_id:04d}-{idx:02d}")
            review_no = str(raw.get("review_no") or f"REVI-{batch_id:04d}-{idx:02d}")
            clauses.append(
                {
                    "clause_no": clause_no,
                    "category": category,
                    "text": text,
                    "text_hash": text_hash(text),
                    "result_no": result_no,
                    "review_no": review_no,
                    "state": "待评估",
                    "last_outcome": None,
                    "inference_completed": False,
                    "fault_kind": None,
                    "fault_code": None,
                    "fail_reason": None,
                    "attempt_count": 0,
                    "attempts": [],
                    "risk_level": None,
                    "confidence": None,
                    "evidence": None,
                    "adopted_version_id": None,
                    "adopted_complete_version": None,
                    "risk_result_id": None,
                    "review_id": None,
                    "review_no_link": None,
                    "review_status": None,
                    "dedup_key": f"{batch_no}:{text_hash(text)}",
                    "human_confirmed": False,
                    "signature": None,
                    "recovery_state": "pending",
                    "ever_failed": False,
                }
            )
        return {
            "batch_no": batch_no,
            "batch_id": batch_id,
            "batch_title": str(batch_row.get("合同名称") or batch_row.get("批次编号") or batch_no),
            "created_at": now_text(),
            "ran_initial": False,
            "phase": "已登记",
            "requested_version_id": requested,
            "clauses": clauses,
            "credential": None,
            "conflicts": [],
            "events": [],
            "last_receipt": None,
            "last_message": "",
        }

    # ----- 凭据 ----------------------------------------------------------

    def _ensure_credential(self, case: dict[str, Any], reason: str) -> dict[str, Any]:
        if case.get("credential"):
            return case["credential"]
        batch_no = case["batch_no"]
        digest = hashlib.sha256(f"{batch_no}:S11-CRED".encode("utf-8")).hexdigest()[:12].upper()
        credential = {
            "credential_id": f"CRED-{batch_no}",
            "token": f"EXC-{digest}",
            "kind": "异常批次办理凭据",
            "batch_no": batch_no,
            "batch_id": case["batch_id"],
            "status": "有效",
            "issued_at": now_text(),
            "issued_reason": reason,
            "scope": {
                "batch_no": batch_no,
                "clause_nos": [c["clause_no"] for c in case["clauses"]],
                "text_hashes": [c["text_hash"] for c in case["clauses"]],
            },
            "uses": [],
        }
        case["credential"] = credential
        self._add_event(case, "credential", f"签发异常批次办理凭据 {credential['credential_id']}")
        return credential

    def _resolve_credential(
        self, case: dict[str, Any], params: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        token = (
            params.get("credential")
            or params.get("credential_id")
            or params.get("token")
            or params.get("凭据")
            or params.get("办理凭据")
        )
        cred = case.get("credential")
        if not token:
            # 已签发的异常批次凭据随案例自动带入，便于工作台一键恢复。
            return (cred, None) if cred else (None, "该异常批次尚未签发办理凭据，请先运行批次或登记异常")
        if cred and (token == cred["token"] or token == cred["credential_id"]):
            if cred.get("status") != "有效":
                return None, f"办理凭据 {cred['credential_id']} 已失效"
            return cred, None
        return None, f"办理凭据「{token}」无效或不属于异常批次 {case['batch_no']}，不能按该凭据恢复"

    # ----- 版本选择 -------------------------------------------------------

    def _version_by_ref(self, ref: str) -> dict[str, Any] | None:
        for ver in self.state["registry"]["versions"].values():
            if ref in (ver["version_id"], ver["full_version"], ver["name"],
                       ver["vocab_version"], ver["rule_version_id"]):
                return ver
        return None

    def _active_valid_version(self) -> dict[str, Any] | None:
        reg = self.state["registry"]
        active = reg["versions"].get(reg["active_version_id"])
        if active and active.get("enabled") and active.get("valid"):
            return active
        for ver in reg["versions"].values():
            if ver.get("enabled") and ver.get("valid"):
                return ver
        return None

    def _resolve_recovery_version(
        self, params: dict[str, Any], case: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, str]:
        """返回 (版本, 策略码, 说明)。恢复以请求受理时刻的启用状态为准。"""
        ref = params.get("version") or params.get("version_id") or params.get("词表版本")
        if ref:
            ver = self._version_by_ref(str(ref))
            if ver is None:
                return None, "unknown_version", f"指定的词表版本不存在：{ref}"
            return ver, "explicit", f"按请求指定版本 {ver['full_version']} 办理"
        new_ver = self.state["registry"]["versions"][NEW_VERSION_ID]
        active = self._active_valid_version()
        if active is not None and active["version_id"] == NEW_VERSION_ID:
            return active, "new_active", f"新版规则已启用且校验通过，采用完整新版规则版本 {active['full_version']}"
        # 本批最初按新版候选词表办理；新版尚未启用（或仍不可用）时，恢复使用
        # 可运行的旧版词表，这正是「故障恢复使用旧版、新版稍后重新启用」的时序。
        if (
            case is not None
            and case.get("requested_version_id") == NEW_VERSION_ID
            and not (new_ver.get("enabled") and new_ver.get("valid"))
        ):
            legacy = self.state["registry"]["versions"][LEGACY_VERSION_ID]
            if legacy.get("valid"):
                return legacy, "legacy_fallback", (
                    "新版规则尚未启用（或类别定义仍缺失），故障恢复按原业务范围"
                    f"回退到可运行的旧版词表 {legacy['full_version']}"
                )
        if active is not None:
            return active, "active_enabled", f"采用当前启用版本 {active['full_version']}"
        legacy = self.state["registry"]["versions"][LEGACY_VERSION_ID]
        if legacy.get("valid"):
            return legacy, "legacy_fallback", (
                "当前没有启用且可用的版本，回退到可运行的旧版词表 "
                f"{legacy['full_version']}"
            )
        return None, "no_runnable_version", "新旧词表版本均不可用，无法继续办理"

    # ----- 运行 / 恢复主流程 ---------------------------------------------

    def _run_initial(self, case: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        case["ran_initial"] = True
        case["phase"] = "首批运行"
        target = self.state["registry"]["versions"][case["requested_version_id"]]
        receipt = self._evaluate_targets(
            case,
            targets=list(case["clauses"]),
            version=target,
            policy="batch_target",
            policy_reason=f"批次按验收配置目标版本 {target['full_version']} 运行",
            trigger="首批运行",
            request_id=params.get("request_id"),
            credential=None,
        )
        # 出现运行故障即签发异常批次凭据（每批次仅一枚）。
        if receipt["runtime_fault"] > 0:
            cred = self._ensure_credential(
                case, reason="新版候选词表类别定义缺失，批次部分条款版本不可用"
            )
            case["phase"] = "异常待恢复"
            receipt["credential"] = self._credential_brief(cred)
            self._add_event(
                case, "exception",
                f"首批运行 {receipt['runtime_fault']} 条条款版本不可用，"
                f"已签发凭据 {cred['credential_id']}；模型未知 {receipt['model_unknown']} 条",
            )
        else:
            case["phase"] = "运行完成"
        case["last_receipt"] = receipt
        case["last_message"] = receipt["message"]
        self._recompute_summary(case)
        return receipt

    def _process(
        self,
        case: dict[str, Any],
        params: dict[str, Any],
        *,
        scope: str,
        trigger: str,
        action_label: str,
        credential_required: bool = False,
    ) -> dict[str, Any]:
        cred, cred_error = self._resolve_credential(case, params)
        if credential_required and cred is None:
            return {"error": cred_error or "办理凭据无效"}

        # 请求幂等：同一 request_id 的恢复请求不重复办理，直接回原回执。
        request_id = params.get("request_id")
        if request_id and cred is not None:
            for use in cred["uses"]:
                if use.get("request_id") == request_id:
                    cached = use.get("receipt") or {}
                    cached["idempotent_replay"] = True
                    cached["message"] = (
                        f"恢复请求 {request_id} 已受理（凭据 {cred['credential_id']} 第 {use['use_seq']} 次使用），"
                        "按原办理回执返回，未重复评估、未重复提交复核。"
                    )
                    case["last_receipt"] = cached
                    case["last_message"] = cached["message"]
                    self._recompute_summary(case)
                    return cached

        version, policy, policy_reason = self._resolve_recovery_version(params, case)
        if version is None:
            return {"error": policy_reason}

        targets, protected = self._select_targets(case, scope, params)
        clause_filter = params.get("clause_nos") or params.get("clause_no")
        if clause_filter:
            wanted = {clause_filter} if isinstance(clause_filter, str) else set(clause_filter)
            targets = [c for c in targets if c["clause_no"] in wanted]

        receipt = self._evaluate_targets(
            case,
            targets=targets,
            version=version,
            policy=policy,
            policy_reason=policy_reason,
            trigger=trigger,
            request_id=request_id,
            credential=cred,
        )
        receipt["protected_skipped"] = [
            {
                "clause_no": c["clause_no"],
                "reason": "该条款的人工复核结论已确认并留存原签字，恢复不得领取或回退",
                "review_no": c.get("review_no_link"),
                "signature_id": (c.get("signature") or {}).get("签字编号"),
            }
            for c in protected
        ]
        for item in receipt["protected_skipped"]:
            self._add_event(
                case, "protected_skip",
                f"条款 {item['clause_no']} 已人工确认（{item['signature_id']}），恢复跳过、不重复提交复核",
            )

        if cred is not None:
            use_seq = len(cred["uses"]) + 1
            use = {
                "use_seq": use_seq,
                "request_id": request_id,
                "action": action_label,
                "at": now_text(),
                "scope": scope,
                "policy": policy,
                "policy_reason": policy_reason,
                "version_id": version["version_id"],
                "complete_version": version["full_version"],
                "processed": [c["clause_no"] for c in targets],
                "protected": [c["clause_no"] for c in protected],
                "receipt": copy.deepcopy(receipt),
            }
            cred["uses"].append(use)
            receipt["credential"] = self._credential_brief(cred)
            receipt["credential_use_seq"] = use_seq
            self._add_event(
                case, "recovery_use",
                f"凭据 {cred['credential_id']} 第 {use_seq} 次办理：策略={policy}，"
                f"版本={version['full_version']}，处理 {len(targets)} 条，保护 {len(protected)} 条",
            )

        case["phase"] = "恢复办理完成" if targets or protected else case["phase"]
        case["last_receipt"] = receipt
        case["last_message"] = receipt["message"]
        self._recompute_summary(case)
        return receipt

    def _select_targets(
        self, case: dict[str, Any], scope: str, params: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # 人工已确认条款属于受保护结论：任何范围都不进入领取集合，只在回执中列示。
        protected = [c for c in case["clauses"] if c.get("human_confirmed")]
        protected_nos = {c["clause_no"] for c in protected}
        candidates = [c for c in case["clauses"] if c["clause_no"] not in protected_nos]

        if scope == "all":
            chosen = list(candidates)
        elif scope == "failed":
            # 仅当前仍处于运行故障的条款。
            chosen = [c for c in candidates if c["last_outcome"] == "failed"]
        elif scope == "exception":
            # 原异常范围：历史上发生过版本故障的全部条款。
            chosen = [c for c in candidates if c.get("ever_failed")]
        else:  # open（恢复默认）：当前失败项 + 曾失败且采用版本相对当前启用版本陈旧的项
            current = self._active_valid_version()
            current_full = current["full_version"] if current else None
            explicit = params.get("version")
            chosen = []
            for c in candidates:
                if c["last_outcome"] == "failed":
                    chosen.append(c)
                elif (
                    c.get("ever_failed")
                    and c["last_outcome"] in ("success", "unknown")
                    and explicit is None
                    and current_full
                    and c.get("adopted_complete_version") != current_full
                ):
                    chosen.append(c)

        # 保持原业务范围（批次条款顺序），去重。
        chosen_nos = {c["clause_no"] for c in chosen}
        ordered = [c for c in case["clauses"] if c["clause_no"] in chosen_nos]
        return ordered, protected

    def _evaluate_targets(
        self,
        case: dict[str, Any],
        *,
        targets: list[dict[str, Any]],
        version: dict[str, Any],
        policy: str,
        policy_reason: str,
        trigger: str,
        request_id: str | None,
        credential: dict[str, Any] | None,
    ) -> dict[str, Any]:
        receipt = {
            "at": now_text(),
            "trigger": trigger,
            "policy": policy,
            "policy_reason": policy_reason,
            "rule_version": version["full_version"],
            "request_id": request_id,
            "results": [],
            "runtime_fault": 0,
            "model_unknown": 0,
            "recovered": 0,
            "review_new": 0,
            "review_deduped": 0,
            "unchanged_scope": [
                c["clause_no"]
                for c in case["clauses"]
                if c["clause_no"] not in {t["clause_no"] for t in targets}
            ],
        }
        for clause in targets:
            item = self._evaluate_one(
                case, clause, version=version, policy=policy,
                trigger=trigger, request_id=request_id,
                credential=credential,
            )
            receipt["results"].append(item)
            if item["outcome"] == "failed":
                receipt["runtime_fault"] += 1
            elif item["outcome"] == "unknown":
                receipt["model_unknown"] += 1
            elif trigger != "首批运行":
                receipt["recovered"] += 1
            receipt["review_new"] += int(item.get("review_created", False))
            receipt["review_deduped"] += int(item.get("review_deduped", False))

        total = len(targets)
        if trigger == "首批运行":
            message = (
                f"批次运行完成：共 {len(case['clauses'])} 条；"
                f"版本不可用运行故障 {receipt['runtime_fault']} 条（已记录明确原因），"
                f"模型跑完判未知 {receipt['model_unknown']} 条。"
            )
        else:
            message = (
                f"{trigger}完成：按原业务范围办理 {total} 条，"
                f"成功恢复 {receipt['recovered']} 条，仍失败 {receipt['runtime_fault']} 条，"
                f"模型未知 {receipt['model_unknown']} 条；"
                f"新增复核 {receipt['review_new']} 条，原文去重未重复提交 {receipt['review_deduped']} 条。"
            )
        receipt["message"] = message
        return receipt

    def _evaluate_one(
        self,
        case: dict[str, Any],
        clause: dict[str, Any],
        *,
        version: dict[str, Any],
        policy: str,
        trigger: str,
        request_id: str | None,
        credential: dict[str, Any] | None,
    ) -> dict[str, Any]:
        clause["attempt_count"] += 1
        seq = clause["attempt_count"]
        attempt_id = f"ATT-{case['batch_no']}-{clause['clause_no']}-{seq:02d}"
        base_attempt = {
            "attempt_id": attempt_id,
            "seq": seq,
            "at": now_text(),
            "trigger": trigger,
            "policy": policy,
            "policy_reason": "",
            "request_id": request_id,
            "credential_id": credential["credential_id"] if credential else None,
            "version_id": version["version_id"],
            "vocab_version": version["vocab_version"],
            "rule_version_id": version["rule_version_id"],
            "rule_version": version["rule_version"],
            "complete_version": version["full_version"],
        }

        category_def = version.get("categories", {}).get(clause["category"])
        # 版本级 valid 表示整版类别是否齐全（用于启用门禁）；逐条办理时按条款所属
        # 类别解析定义——缺哪个类别，只有该类别条款在版本解析阶段失败，
        # 其余类别条款的推理照常完成（模型判未知只可能来自已跑完的推理）。
        if category_def is None:
            missing = clause["category"]
            reason = (
                f"版本不可用：{version['name']}（完整规则版本 {version['full_version']}）"
                f"缺少类别定义「{missing}」，条款 {clause['clause_no']}（分类：{clause['category']}）"
                f"在词表/规则解析阶段失败，评估推理未执行。"
            )
            attempt = {
                **base_attempt,
                "outcome": "failed",
                "inference_completed": False,
                "fault_kind": FAULT_RUNTIME,
                "fault_code": FAULT_VERSION_UNAVAILABLE,
                "reason": reason,
                "risk_level": None,
                "confidence": None,
                "evidence": None,
            }
            clause["attempts"].append(attempt)
            clause["state"] = "失败"
            clause["last_outcome"] = "failed"
            clause["inference_completed"] = False
            clause["fault_kind"] = FAULT_RUNTIME
            clause["fault_code"] = FAULT_VERSION_UNAVAILABLE
            clause["fail_reason"] = reason
            clause["recovery_state"] = "open_failed"
            clause["ever_failed"] = True
            self._add_event(case, "eval_failed", reason)
            if trigger != "首批运行":
                self._add_conflict_if_version_switch(case, clause, version)
            return {
                "clause_no": clause["clause_no"],
                "outcome": "failed",
                "fault_kind": FAULT_RUNTIME,
                "fault_code": FAULT_VERSION_UNAVAILABLE,
                "reason": reason,
                "complete_version": version["full_version"],
                "attempt_id": attempt_id,
                "review_created": False,
                "review_deduped": False,
            }

        # 版本可用：进入本地推理。
        result = classify_clause(clause["text"], category_def)
        attempt = {
            **base_attempt,
            "outcome": result["outcome"],
            "inference_completed": True,
            "fault_kind": None,
            "fault_code": None,
            "reason": None,
            "risk_level": result["risk_level"],
            "confidence": result["confidence"],
            "evidence": result["evidence"],
            "matched": result["matched"],
            "needs_review": result["needs_review"],
        }
        clause["attempts"].append(attempt)
        clause["state"] = "未知" if result["outcome"] == "unknown" else "已完成"
        clause["last_outcome"] = result["outcome"]
        clause["inference_completed"] = True
        clause["fault_kind"] = None
        clause["fault_code"] = None
        clause["fail_reason"] = None
        clause["risk_level"] = result["risk_level"]
        clause["confidence"] = result["confidence"]
        clause["evidence"] = result["evidence"]
        clause["adopted_version_id"] = version["version_id"]
        clause["adopted_complete_version"] = version["full_version"]
        clause["recovery_state"] = "recovered" if trigger != "首批运行" else clause["recovery_state"]

        # 投影风险评估结果（同一结果编号原地更新，编号与既有状态不回退）。
        risk_row = self._upsert_risk_result(case, clause, attempt)
        clause["risk_result_id"] = risk_row["id"]

        review_created = review_deduped = False
        if result["needs_review"]:
            review_row, created = self._upsert_review(case, clause, attempt)
            review_created = created
            review_deduped = not created
            clause["review_id"] = review_row["id"]
            clause["review_no_link"] = review_row.get("复核编号")
            clause["review_status"] = review_row.get("status")
        else:
            # 结论明确的条款若此前已有复核（例如旧版模糊、新版明确），保留原复核不动。
            link = self.state["review_index"].get(clause["dedup_key"])
            if link:
                clause["review_id"] = link["review_id"]
                clause["review_no_link"] = link["review_no"]
                existing = store.find("review", link["review_id"])
                if existing:
                    clause["review_status"] = existing.get("status")
                    if existing.get("signature"):
                        clause["human_confirmed"] = True
                        clause["signature"] = existing["signature"]
                        clause["recovery_state"] = "protected"

        if trigger != "首批运行":
            self._add_conflict_if_version_switch(case, clause, version)
        self._add_event(
            case,
            "eval_done",
            f"条款 {clause['clause_no']} 推理完成：{result['risk_level']} "
            f"conf={result['confidence']} @ {version['full_version']}",
        )
        return {
            "clause_no": clause["clause_no"],
            "outcome": result["outcome"],
            "risk_level": result["risk_level"],
            "confidence": result["confidence"],
            "evidence": result["evidence"],
            "complete_version": version["full_version"],
            "attempt_id": attempt_id,
            "result_no": clause["result_no"],
            "risk_result_id": clause["risk_result_id"],
            "review_no": clause["review_no_link"],
            "review_status": clause["review_status"],
            "review_created": review_created,
            "review_deduped": review_deduped,
            "human_confirmed": clause["human_confirmed"],
        }

    def _add_conflict_if_version_switch(
        self, case: dict[str, Any], clause: dict[str, Any], version: dict[str, Any]
    ) -> None:
        """同一失败条款在不同恢复轮次采用的完整规则版本发生切换时，记一条冲突账。"""
        prior = [
            a for a in clause["attempts"][:-1]
            if a.get("outcome") in ("success", "unknown")
        ]
        if not prior:
            return
        previous = prior[-1]
        if previous.get("complete_version") == version["full_version"]:
            return
        self._add_case_conflict(
            case["batch_no"],
            clause_no=clause["clause_no"],
            from_version=previous.get("complete_version"),
            to_version=version["full_version"],
            trigger="recovery_version_switch",
            request_id=None,
            resolution="以本次恢复请求受理时刻的启用版本快照为准定版；人工已确认结论不受影响",
        )

    def _add_case_conflict(
        self,
        batch_no: str | None,
        *,
        clause_no: str | None,
        from_version: str | None,
        to_version: str | None,
        trigger: str,
        request_id: str | None,
        resolution: str,
    ) -> None:
        if not batch_no or batch_no not in self.state["cases"]:
            return
        case = self.state["cases"][batch_no]
        conflict = {
            "conflict_id": f"CONF-{len(case['conflicts']) + 1:03d}",
            "at": now_text(),
            "type": "rule_version_conflict",
            "trigger": trigger,
            "clause_no": clause_no,
            "from_complete_version": from_version,
            "to_complete_version": to_version,
            "request_id": request_id,
            "resolution": resolution,
        }
        case["conflicts"].append(conflict)
        self._add_event(case, "conflict", f"规则冲突已记录：{clause_no} {from_version} → {to_version}")

    # ----- 标准模块投影 ---------------------------------------------------

    def _upsert_risk_result(
        self, case: dict[str, Any], clause: dict[str, Any], attempt: dict[str, Any]
    ) -> dict[str, Any]:
        result_no = clause["result_no"]
        with store.edit("risk_result") as _:
            rows = store.rows("risk_result")
            row = next(
                (r for r in rows if r.get("评估编号") == result_no
                 or r.get("id") == clause.get("risk_result_id")),
                None,
            )
            if row is None:
                next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
                row = {
                    "id": next_id,
                    "status": "待确认",
                    "pending": True,
                    "abnormal": False,
                    "评估编号": result_no,
                    "条款编号": clause["clause_no"],
                    "风险等级": attempt["risk_level"],
                    "置信度值": f'{attempt["confidence"]:.2f}',
                    "负责人": "风险模型",
                    "附注": f'{attempt["complete_version"]}｜{attempt["evidence"][:60]}',
                }
                rows.append(row)
            # 编号与既有状态保留；只刷新当前结论与版本追溯字段。
            row["评估编号"] = result_no
            row["条款编号"] = clause["clause_no"]
            row["风险等级"] = attempt["risk_level"]
            row["置信度值"] = f'{attempt["confidence"]:.2f}'
            row["附注"] = f'{attempt["complete_version"]}｜{attempt["evidence"][:60]}'
            row["原文"] = clause["text"]
            row["原文哈希"] = clause["text_hash"]
            row["关联批次"] = case["batch_no"]
            row["词表版本"] = attempt["vocab_version"]
            row["规则版本"] = attempt["rule_version"]
            row["完整规则版本"] = attempt["complete_version"]
            row["判断依据"] = attempt["evidence"]
            row["最近尝试编号"] = attempt["attempt_id"]
            row["评估轮次"] = clause["attempt_count"]
            row["模型结局"] = attempt["outcome"]
            # 已人工评估确认的结果不被恢复改状态。
            if row.get("status") not in ("已确认", "已撤回"):
                row["pending"] = True
        return row

    def _upsert_review(
        self, case: dict[str, Any], clause: dict[str, Any], attempt: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        dedup_key = clause["dedup_key"]
        existing_id = self.state["review_index"].get(dedup_key, {}).get("review_id")
        with store.edit("review") as _:
            rows = store.rows("review")
            row = None
            if existing_id is not None:
                row = next((r for r in rows if r.get("id") == existing_id), None)
            if row is None:
                row = next((r for r in rows if r.get("dedup_key") == dedup_key), None)
            created = row is None
            if created:
                next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
                row = {
                    "id": next_id,
                    "status": REVIEW_PENDING,
                    "pending": True,
                    "abnormal": False,
                    "复核编号": clause["review_no"],
                    "原评估结果": clause["result_no"],
                    "复核意见": "模型结论模糊或判为未知，需人工复核（异常批次恢复自动登记）",
                    "最终结论": "",
                    "负责人": "人工复核员",
                    "附注": f'原文哈希 {clause["text_hash"]}；{attempt["complete_version"]}',
                    "dedup_key": dedup_key,
                    "原文": clause["text"],
                    "原文哈希": clause["text_hash"],
                    "关联批次": case["batch_no"],
                    "关联条款": clause["clause_no"],
                    "来源评估编号": clause["result_no"],
                    "完整规则版本": attempt["complete_version"],
                    "模型风险等级": attempt["risk_level"],
                    "复核轮次": 1,
                    "signature": None,
                }
                rows.append(row)
            else:
                # 同一原文的恢复：只更新关联的最新结果指针与版本，绝不新建复核单。
                row["来源评估编号"] = clause["result_no"]
                row["原评估结果"] = clause["result_no"]
                row["完整规则版本"] = attempt["complete_version"]
                row["模型风险等级"] = attempt["risk_level"]
                row["复核轮次"] = int(row.get("复核轮次", 1)) + 1
                row["关联条款"] = clause["clause_no"]
                row["关联批次"] = case["batch_no"]
                row["原文"] = clause["text"]
                row["原文哈希"] = clause["text_hash"]
        self.state["review_index"][dedup_key] = {
            "review_id": row["id"],
            "review_no": row["复核编号"],
            "batch_no": case["batch_no"],
            "clause_no": clause["clause_no"],
        }
        self.state["review_by_id"][str(row["id"])] = {
            "review_id": row["id"],
            "review_no": row["复核编号"],
            "batch_no": case["batch_no"],
            "clause_no": clause["clause_no"],
            "dedup_key": dedup_key,
        }
        return row, created

    # ----- 人工确认回调（由 ReviewService 在事务提交后调用） -----------------

    def on_review_confirmed(self, review_id: int, signature: dict[str, Any]) -> None:
        with self._lock:
            link = self.state["review_by_id"].get(str(review_id))
            if link is None:
                # 兼容直接在通用复核列表上确认的种子/外部复核：按行内字段反查。
                row = store.find("review", int(review_id))
                if row and row.get("dedup_key"):
                    for case in self.state["cases"].values():
                        for clause in case["clauses"]:
                            if clause["dedup_key"] == row["dedup_key"]:
                                link = {
                                    "batch_no": case["batch_no"],
                                    "clause_no": clause["clause_no"],
                                    "dedup_key": row["dedup_key"],
                                    "review_no": row.get("复核编号"),
                                }
                                break
            if link is None:
                self._audit(
                    "review_confirm",
                    f"复核 {review_id} 已确认并留存签字 {signature.get('签字编号')}（非恢复链路复核）",
                )
                self._persist()
                return
            case = self.state["cases"][link["batch_no"]]
            clause = next(
                (c for c in case["clauses"] if c["clause_no"] == link["clause_no"]), None
            )
            if clause is not None:
                clause["human_confirmed"] = True
                clause["signature"] = signature
                clause["review_status"] = REVIEW_CONFIRMED
                clause["review_id"] = review_id
                clause["review_no_link"] = link.get("review_no")
                clause["recovery_state"] = "protected"
                case.setdefault("confirmed_conclusions", []).append(
                    {
                        "clause_no": clause["clause_no"],
                        "review_id": review_id,
                        "review_no": link.get("review_no"),
                        "signature": signature,
                        "confirmed_at": now_text(),
                    }
                )
                self._add_event(
                    case,
                    "human_confirmed",
                    f"条款 {clause['clause_no']} 的人工复核 {link.get('review_no')} "
                    f"已确认，原签字 {signature['签字编号']} 留存；后续恢复不得领取该条",
                )
            self._audit(
                "review_confirm",
                f"复核 {link.get('review_no')}（条款 {link['clause_no']}）确认，"
                f"原签字 {signature['签字编号']}",
            )
            self._recompute_summary(case)
            self._persist()

    def signature_trace(self, signature_id: str) -> dict[str, Any] | None:
        """按签字编号回查原签字及其复核/条款上下文。"""
        with self._lock:
            for case in self.state["cases"].values():
                for clause in case["clauses"]:
                    sig = clause.get("signature")
                    if sig and sig.get("签字编号") == signature_id:
                        return {
                            "found": True,
                            "signature": sig,
                            "batch_no": case["batch_no"],
                            "clause_no": clause["clause_no"],
                            "original_text": clause["text"],
                            "text_hash": clause["text_hash"],
                            "review_no": clause.get("review_no_link"),
                            "review_status": clause.get("review_status"),
                            "adopted_complete_version": clause.get("adopted_complete_version"),
                        }
            # 兜底：直接扫 review 模块行。
            for row in store.rows("review"):
                sig = row.get("signature")
                if sig and sig.get("签字编号") == signature_id:
                    return {
                        "found": True,
                        "signature": sig,
                        "review_id": row.get("id"),
                        "review_no": row.get("复核编号"),
                        "review_row": row,
                    }
            return None

    # ----- 回查 / 查询 ----------------------------------------------------

    def lookup_failures(self, batch_no: str) -> dict[str, Any] | None:
        with self._lock:
            case = self.state["cases"].get(batch_no)
            if case is None:
                return None
            failures = []
            for clause in case["clauses"]:
                failed_attempts = [
                    a for a in clause["attempts"] if a.get("outcome") == "failed"
                ]
                if clause["last_outcome"] == "failed" or failed_attempts:
                    failures.append(
                        {
                            "clause_no": clause["clause_no"],
                            "category": clause["category"],
                            "original_text": clause["text"],
                            "text_hash": clause["text_hash"],
                            "current_state": clause["state"],
                            "last_outcome": clause["last_outcome"],
                            "fault_kind": clause["fault_kind"],
                            "fault_code": clause["fault_code"],
                            "fail_reason": clause["fail_reason"],
                            "attempt_count": clause["attempt_count"],
                            "failed_attempts": [
                                {
                                    "attempt_id": a["attempt_id"],
                                    "at": a["at"],
                                    "complete_version": a["complete_version"],
                                    "policy": a["policy"],
                                    "reason": a["reason"],
                                }
                                for a in failed_attempts
                            ],
                            "result_no": clause["result_no"],
                            "review_no": clause.get("review_no_link"),
                            "human_confirmed": clause["human_confirmed"],
                            "signature_id": (clause.get("signature") or {}).get("签字编号"),
                        }
                    )
            return {
                "batch_no": batch_no,
                "credential": self._credential_brief(case["credential"]) if case.get("credential") else None,
                "failure_count": len(failures),
                "failures": failures,
                "conflicts": case["conflicts"],
                "events": case["events"][-50:],
            }

    def pending_reviews(self, batch_no: str | None = None) -> list[dict[str, Any]]:
        """待复核清单：只返回 review 模块中状态为待确认的恢复链路复核。"""
        result = []
        for row in store.rows("review"):
            if row.get("status") != REVIEW_PENDING:
                continue
            if batch_no and row.get("关联批次") != batch_no:
                continue
            if row.get("dedup_key") or str(row.get("复核编号", "")).startswith("REVI-S11-"):
                result.append(
                    {
                        "review_id": row["id"],
                        "review_no": row.get("复核编号"),
                        "batch_no": row.get("关联批次"),
                        "clause_no": row.get("关联条款"),
                        "original_text": row.get("原文"),
                        "text_hash": row.get("原文哈希"),
                        "source_result_no": row.get("来源评估编号") or row.get("原评估结果"),
                        "complete_version": row.get("完整规则版本"),
                        "status": row.get("status"),
                    }
                )
        return result

    # ----- 在途重试请求（重试与启用并发冲突的可回查账本） -------------------

    def _find_case(
        self, batch_id: int | None, batch_no: str | None
    ) -> dict[str, Any] | None:
        if batch_no and batch_no in self.state["cases"]:
            return self.state["cases"][batch_no]
        if batch_id is not None:
            no = self.state["batch_index"].get(str(batch_id))
            if no and no in self.state["cases"]:
                return self.state["cases"][no]
        return None

    def submit_retry_request(
        self,
        *,
        batch_id: int | None = None,
        batch_no: str | None = None,
        clause_no: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """登记一条「已提交尚未返回」的单条款重试请求。"""
        params = params or {}
        with self._lock:
            case = self._find_case(batch_id, batch_no)
            if case is None:
                return None, "异常批次案例不存在，请先运行批次"
            clause = next(
                (c for c in case["clauses"] if c["clause_no"] == clause_no), None
            )
            if clause is None:
                return None, f"条款 {clause_no} 不在批次 {case['batch_no']} 的原业务范围内"
            request_id = str(
                params.get("request_id")
                or f"REQ-{case['batch_no']}-{clause_no}-{len(self.state['pending_requests']) + 1:03d}"
            )
            existing = next(
                (r for r in self.state["pending_requests"] if r["request_id"] == request_id),
                None,
            )
            if existing is not None:
                return existing, None
            last_attempt = clause["attempts"][-1] if clause["attempts"] else {}
            cred = case.get("credential")
            req = {
                "request_id": request_id,
                "kind": "clause_retry",
                "status": "pending",
                "conflicted": False,
                "at": now_text(),
                "batch_no": case["batch_no"],
                "batch_id": case["batch_id"],
                "clause_no": clause_no,
                "credential_id": cred["credential_id"] if cred else params.get("credential"),
                "submitted_version": clause.get("adopted_complete_version")
                or last_attempt.get("complete_version"),
                "result": None,
            }
            self.state["pending_requests"].append(req)
            self._add_event(
                case, "retry_submitted",
                f"条款 {clause_no} 的重试请求 {request_id} 已提交，尚未返回（"
                f"提交时版本 {req['submitted_version'] or '未取得结果'}）",
            )
            self._audit("retry_submit", f"在途重试 {request_id} → {clause_no}")
            self._persist()
            return req, None

    def complete_retry_request(
        self, request_id: str, params: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str | None]:
        """让在途重试返回：按当前启用版本完成该条款的恢复办理。"""
        params = params or {}
        with self._lock:
            req = next(
                (r for r in self.state["pending_requests"] if r["request_id"] == request_id),
                None,
            )
            if req is None:
                return None, f"重试请求 {request_id} 不存在"
            if req["status"] == "completed":
                return req, None
            case = self.state["cases"][req["batch_no"]]
            proc_params = {
                **params,
                "clause_nos": [req["clause_no"]],
                "scope": "exception",
                "request_id": f"{request_id}-RETURN",
            }
            if req.get("credential_id"):
                proc_params.setdefault("credential", req["credential_id"])
            receipt = self._process(
                case,
                proc_params,
                scope="exception",
                trigger="在途重试返回",
                action_label="重试失败条款",
            )
            if receipt.get("error"):
                req["status"] = "failed"
                req["error"] = receipt["error"]
                self._persist()
                return req, receipt["error"]
            clause = next(
                c for c in case["clauses"] if c["clause_no"] == req["clause_no"]
            )
            req["status"] = "completed"
            req["completed_at"] = now_text()
            req["result"] = {
                "outcome": clause["last_outcome"],
                "risk_level": clause.get("risk_level"),
                "complete_version": clause.get("adopted_complete_version"),
                "attempt_id": clause["attempts"][-1]["attempt_id"] if clause["attempts"] else None,
                "review_no": clause.get("review_no_link"),
                "review_status": clause.get("review_status"),
            }
            self._add_event(
                case,
                "retry_completed",
                f"重试请求 {request_id} 已返回：条款 {req['clause_no']} 最终采用 "
                f"{clause.get('adopted_complete_version')}"
                + ("；与启用请求的冲突已按启用后版本快照定版" if req.get("conflicted") else ""),
            )
            self._audit(
                "retry_complete",
                f"在途重试 {request_id} 完成，版本 {clause.get('adopted_complete_version')}",
            )
            self._persist()
            return req, None

    # ----- 快照同步到 batch 模块行 ---------------------------------------

    def _credential_brief(self, cred: dict[str, Any] | None) -> dict[str, Any] | None:
        if not cred:
            return None
        return {
            "credential_id": cred["credential_id"],
            "token": cred["token"],
            "kind": cred["kind"],
            "status": cred["status"],
            "issued_at": cred["issued_at"],
            "scope": cred["scope"],
            "use_count": len(cred.get("uses", [])),
        }

    def _recompute_summary(self, case: dict[str, Any]) -> None:
        clauses = case["clauses"]
        attempts = [a for c in clauses for a in c["attempts"]]
        runtime_fault_total = sum(1 for a in attempts if a.get("fault_kind") == FAULT_RUNTIME)
        case["summary"] = {
            "scope_total": len(clauses),
            "processed_total": sum(1 for c in clauses if c["attempt_count"] > 0),
            "success": sum(1 for c in clauses if c["last_outcome"] == "success"),
            "model_unknown": sum(1 for c in clauses if c["last_outcome"] == "unknown"),
            "failed": sum(1 for c in clauses if c["last_outcome"] == "failed"),
            "runtime_fault_total": runtime_fault_total,
            "review_pending": sum(
                1 for c in clauses if c.get("review_status") == REVIEW_PENDING
            ),
            "review_confirmed": sum(
                1 for c in clauses if c.get("review_status") == REVIEW_CONFIRMED
            ),
            "human_confirmed_protected": sum(1 for c in clauses if c.get("human_confirmed")),
            "credential_count": 1 if case.get("credential") else 0,
            "credential_use_count": len(case["credential"]["uses"]) if case.get("credential") else 0,
            "conflict_count": len(case["conflicts"]),
        }

    def _add_event(self, case: dict[str, Any], kind: str, message: str) -> None:
        case["events"].append({"at": now_text(), "kind": kind, "message": message})
        if len(case["events"]) > 200:
            case["events"] = case["events"][-200:]

    def _audit(self, kind: str, message: str) -> None:
        self.state["audit"].append({"at": now_text(), "kind": kind, "message": message})
        if len(self.state["audit"]) > 300:
            self.state["audit"] = self.state["audit"][-300:]

    def _receipt_message(self, receipt: dict[str, Any], prefix: str) -> str:
        if receipt.get("error"):
            return receipt["error"]
        return str(receipt.get("message") or prefix)

    def _lookup_message(self, case: dict[str, Any]) -> str:
        self._recompute_summary(case)
        s = case["summary"]
        return (
            f"失败回查：当前仍失败 {s['failed']} 条，累计运行故障记录 {s['runtime_fault_total']} 条；"
            f"模型未知 {s['model_unknown']} 条（已跑完推理）；冲突 {s['conflict_count']} 条；"
            f"凭据 {case['credential']['credential_id'] if case.get('credential') else '未签发'}，"
            f"已使用 {s['credential_use_count']} 次。"
        )

    def _sync_batch_row(
        self, batch_row: dict[str, Any], case: dict[str, Any], *, message: str
    ) -> dict[str, Any]:
        self._recompute_summary(case)
        with store.edit("batch") as _:
            row = store.find("batch", int(case["batch_id"]))
            if row is None:
                row = batch_row
            s = case["summary"]
            if row.get("status") not in ("已确认", "已撤回"):
                row["status"] = REVIEW_PENDING if (s["failed"] or s["review_pending"]) else "草稿"
                row["pending"] = bool(s["failed"] or s["review_pending"])
            row["abnormal"] = s["runtime_fault_total"] > 0
            row["审核进度"] = (
                f"已办理 {s['processed_total']}/{s['scope_total']}｜"
                f"明确结论 {s['success']}｜模型未知 {s['model_unknown']}｜"
                f"运行故障 {s['failed']}｜待复核 {s['review_pending']}｜"
                f"人工已确认 {s['review_confirmed']}"
            )
            row["完成状态"] = case["phase"]
            row["负责人"] = row.get("负责人") or "批量审核台"
            cred_id = case["credential"]["credential_id"] if case.get("credential") else ""
            row["附注"] = f"异常批次办理凭据 {cred_id or '未签发'}；{message}"[:500]
            row["办理凭据"] = cred_id
            row["recovery"] = self.public_case(case)
            return dict(row)


# 单例：路由与各领域服务共享同一条恢复链路。
recovery_engine = RecoveryEngine()
