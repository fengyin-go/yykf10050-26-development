# 合同审查台

本地NLP模型根据合同条款段落判断风险级别与缺失条款，展示判断依据并将模糊条款交给人工复核。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 合同登记 | `contract` | 合同 | 合同编号、合同名称、签约主体 |
| 条款抽取 | `clause` | 条款 | 条款编号、条款内容、条款分类 |
| 风险模型 | `risk_model` | 风险模型 | 模型版本、训练样本、准确率值 |
| 风险评估 | `risk_result` | 风险评估 | 评估编号、条款编号、风险等级 |
| 人工复核 | `review` | 人工复核 | 复核编号、原评估结果、复核意见 |
| 条款模板 | `template` | 条款模板 | 模板名称、条款分类、标准表述 |
| 缺失条款 | `gap` | 缺失条款 | 合同编号、缺失类型、影响程度 |
| 签约主体 | `party` | 签约主体 | 主体名称、信用等级、历史纠纷 |
| 期限管理 | `deadline` | 期限 | 期限编号、起算日期、截止日期 |
| 修订记录 | `amendment` | 修订记录 | 修订编号、修订内容、修订原因 |
| 关键词库 | `keyword` | 关键词 | 关键词、风险权重、匹配模式 |
| 训练样本 | `train_data` | 训练样本 | 样本编号、条款原文、标注结果 |
| 版本比对 | `compare` | 版本比对 | 比对编号、源版本号、目标版本 |
| 法规库 | `statute` | 法规 | 法规编号、法规名称、发布单位 |
| 纠错反馈 | `feedback` | 纠错 | 纠错编号、原预测项、正确结果 |
| 义务矩阵 | `obligation` | 义务矩阵 | 义务编号、责任主体、义务内容 |
| 违约金条款 | `penalty` | 违约金 | 条款编号、触发条件、计算方式 |
| 历史合同 | `history` | 历史合同 | 合同编号、合同摘要、履行状态 |
| 批量审核 | `batch` | 批量审核 | 批次编号、合同数量、审核进度 |
| 审核报告 | `report` | 审核报告 | 报告编号、合同编号、风险汇总 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 异常批次恢复（候选词表不可用场景）

`app/services/recovery.py` 实现了「候选词表/规则版本不可用时，批量审核继续办理、
评估失败可回查、按原业务范围恢复」的完整链路，状态持久化在 sqlite 的
`app_state` KV 表，风险评估与人工复核同时投影到 `risk_result` / `review` 模块行。

验收夹具固定为：新版候选词表 `VOCAB-NEW-2.0`（完整版本
`WL-NEW-2.0.0+R-NEW-2.0.0`）缺少类别定义「违约责任」；旧版
`VOCAB-LEGACY-1.0`（`WL-LEGACY-1.0.0+R-LEGACY-1.0.0`）完整可运行。
固定验收批次 `BATCH-S11-REC-01` 含 4 条原文：2 条命中缺失类别（运行故障
`VERSION_UNAVAILABLE`，原因明确到版本与缺失类别）、1 条结论明确、1 条推理跑完
判「未知」。运行故障与模型判未知分别记账；每批只签发一枚
「异常批次办理凭据」（`CRED-BATCH-S11-REC-01` + 令牌），凭据绑定原批次条款与
原文哈希范围。

主要入口（与通用动作接口共享同一引擎，动作参数放在 `params`，也支持平铺）：

| 入口 | 说明 |
| --- | --- |
| `POST /api/recovery/setup` | 重置为验收环境并登记固定批次（不运行） |
| `POST /api/recovery/state` | 词表版本、凭据、案例条款、冲突与待办快照 |
| `POST /api/batch/{id}/actions` `{action:"运行批次"}` | 首次全量运行；已运行后仅续跑当前失败条款 |
| `POST /api/batch/{id}/actions` `{action:"失败回查"}` | 失败条款、版本不可用原因、历次尝试与冲突账 |
| `POST /api/batch/{id}/actions` `{action:"恢复办理", params:{credential,request_id,scope,clause_nos}}` | 凭凭据按原范围恢复；`request_id` 幂等 |
| `POST /api/recovery/repair-rules` | 补全新版缺失类别定义（可用但不自动启用） |
| `POST /api/recovery/enable-version` | 启用新版（修复后才可启用）；启用前后的恢复分别快照旧/新完整版本 |
| `POST /api/recovery/cases/{batch_no}/failures` | 评估失败回查 |
| `GET /api/recovery/pending-reviews` | 待复核/待重新判断项（按原文去重） |
| `POST /api/recovery/reviews/{id}/confirm` | 人工确认并留存原签字；已确认条款恢复时保护跳过 |
| `GET /api/recovery/reviews/{id}/signature` | 原签字回查（签字编号/人/时间/摘要/原文） |
| `POST /api/recovery/requests`、`POST /api/recovery/requests/{id}/complete` | 在途重试与启用冲突的可回查账本 |

批量审核工作台（前端 `/batch`）内置「异常批次恢复」面板，按 ①→⑦ 顺序演示
整条验收链路。自动化验收：

```bash
cd backend
.venv/bin/python -m pytest tests/test_recovery_acceptance.py -v   # 10 个领域用例
# 起服务后跑 HTTP 端到端脚本（28 项检查）：
.venv/bin/uvicorn app.main:app --port 8000 &
python3 scripts/acceptance_http.py http://127.0.0.1:8000
```

关键不变量：恢复只处理原批次内的失败/待重判条款；同一原文哈希的恢复不重复
提交复核；结果编号与既有复核状态原地保留、不回退；人工已确认项目（含原签字）
不能被恢复领取，再次处理后仍可按签字编号回查且不再出现在待复核列表。
