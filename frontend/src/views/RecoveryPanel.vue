<template>
  <section class="recovery-panel" data-testid="recovery-panel">
    <header class="rp-head">
      <div>
        <h3>异常批次恢复 · 候选词表不可用继续办理</h3>
        <p class="rp-desc">
          新版候选词表缺类别定义时，批次不中断：运行故障与模型判未知分别记账；
          失败条款凭「异常批次办理凭据」按原业务范围回查、续跑与恢复；
          人工已确认结论（含原签字）原地保留，不被恢复领取。
        </p>
      </div>
      <div class="rp-head-actions">
        <button class="btn primary" data-testid="rp-setup-run" type="button" :disabled="busy" @click="setupAndRun">
          ① 初始化验收场景并运行一批
        </button>
        <button class="btn" data-testid="rp-refresh" type="button" @click="refresh">刷新快照</button>
      </div>
    </header>

    <p v-if="message" class="rp-message" :class="{ 'rp-message-bad': !ok }" data-testid="rp-message">
      {{ message }}
    </p>

    <div class="rp-version-grid">
      <article
        v-for="v in versions"
        :key="v.version_id"
        class="rp-version-card"
        :data-testid="`rp-version-${v.version_id}`"
      >
        <div class="rp-version-name">
          {{ v.name }}
          <code>{{ v['完整规则版本'] }}</code>
        </div>
        <div class="rp-tags">
          <span class="rp-tag" :class="v.valid ? 'rp-tag-ok' : 'rp-tag-bad'">
            {{ v.valid ? '版本校验可用' : '版本不可用' }}
          </span>
          <span class="rp-tag" :class="v.enabled ? 'rp-tag-on' : 'rp-tag-off'">
            {{ v.enabled ? '已启用' : '未启用' }}
          </span>
          <span class="rp-tag">类别 {{ v.category_count }}/{{ v.required_categories.length }}</span>
        </div>
        <div v-if="v.missing_categories && v.missing_categories.length" class="rp-missing">
          缺少类别定义：{{ v.missing_categories.join('、') }}
        </div>
      </article>
    </div>

    <div v-if="caseData" class="rp-credential" data-testid="rp-credential">
      <span>办理凭据：<b data-testid="rp-credential-id">{{ caseData.credential?.credential_id || '未签发' }}</b></span>
      <span>令牌：<code>{{ caseData.credential?.token || '—' }}</code></span>
      <span>凭据使用：{{ caseData.credential?.use_count ?? caseData.credential?.uses?.length ?? 0 }} 次</span>
      <span>批次阶段：{{ caseData.phase }}</span>
      <span>冲突账：{{ (caseData.conflicts || []).length }} 条</span>
    </div>

    <div class="rp-flow">
      <button class="btn" data-testid="rp-repair" type="button" :disabled="busy || !batchId" @click="doRepair">
        ② 修复规则（补全缺失类别）
      </button>
      <button class="btn" data-testid="rp-recover-before" type="button" :disabled="busy || !batchId" @click="doRecover('BEFORE-ENABLE')">
        ③ 启用前恢复（旧版词表）
      </button>
      <button class="btn primary" data-testid="rp-enable-new" type="button" :disabled="busy || !batchId" @click="doEnable">
        ④ 启用新版规则
      </button>
      <button class="btn primary" data-testid="rp-recover-after" type="button" :disabled="busy || !batchId" @click="doRecover('AFTER-ENABLE')">
        ⑤ 启用后恢复（新版完整版本）
      </button>
      <label class="rp-signer">
        签字人
        <input v-model="signer" data-testid="rp-signer" />
      </label>
      <button class="btn" data-testid="rp-confirm-c2" type="button" :disabled="busy || !c2ReviewId" @click="doConfirmC2">
        ⑥ 人工确认 REVI-S11-02（留存原签字）
      </button>
      <button class="btn" data-testid="rp-reprocess" type="button" :disabled="busy || !batchId" @click="doReprocess">
        ⑦ 再次处理失败批次（验证保护）
      </button>
    </div>

    <div class="table-scroll rp-table-wrap">
      <table class="data-table rp-table">
        <thead>
          <tr>
            <th>条款编号</th>
            <th>分类</th>
            <th>条款原文</th>
            <th>办理结局 / 版本不可用原因</th>
            <th>风险等级</th>
            <th>最终采用完整规则版本</th>
            <th>复核状态与原签字</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="c in clauses"
            :key="c.clause_no"
            :data-testid="`rp-clause-${c.clause_no}`"
            :data-outcome="c.last_outcome || ''"
          >
            <td>{{ c.clause_no }}</td>
            <td>{{ c.category }}</td>
            <td class="rp-text">{{ c.text }}</td>
            <td>
              <span class="rp-tag" :class="outcomeClass(c)">{{ outcomeText(c) }}</span>
              <div v-if="c.fail_reason" class="rp-reason" data-testid="rp-fail-reason">
                {{ c.fail_reason }}
              </div>
            </td>
            <td>
              {{ c.risk_level || '—' }}
              <span v-if="c.confidence !== null && c.confidence !== undefined">
                （置信度 {{ Number(c.confidence).toFixed(2) }}）
              </span>
            </td>
            <td><code class="rp-version-code">{{ c.adopted_complete_version || '—' }}</code></td>
            <td>
              <div>{{ c.review_no_link || '—' }}<span v-if="c.review_status"> / {{ c.review_status }}</span></div>
              <div v-if="c.signature" class="rp-sig" data-testid="rp-signature">
                原签字 {{ c.signature['签字编号'] }}（{{ c.signature['签字人'] }}，{{ c.signature['签字时间'] }}）
              </div>
              <div v-else-if="c.human_confirmed" class="rp-sig">人工已确认</div>
            </td>
          </tr>
          <tr v-if="!clauses.length">
            <td colspan="7" class="empty-state">尚未初始化验收批次，点击「① 初始化验收场景并运行一批」。</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="conflicts.length" class="rp-conflicts" data-testid="rp-conflicts">
      <h4>规则冲突回查账</h4>
      <ul>
        <li v-for="x in conflicts" :key="x.conflict_id" :data-testid="`rp-conflict-${x.conflict_id}`">
          <span class="rp-conflict-at">{{ x.at }}</span>
          {{ x.clause_no }}：{{ x.from_complete_version || '—' }} → {{ x.to_complete_version || '—' }}
          （{{ x.trigger }}）；处置：{{ x.resolution }}
        </li>
      </ul>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  batchAction,
  confirmReview,
  enableVersion,
  fetchRecoveryState,
  recoverBatch,
  repairRules,
  setupAcceptance,
  type ActionEnvelope,
  type RecoveryState,
} from '@/api/recovery'

const BATCH_NO = 'BATCH-S11-REC-01'
const C2_NO = 'CLAUSE-S11-02'

const state = ref<RecoveryState | null>(null)
const batchId = ref<number | null>(null)
const busy = ref(false)
const message = ref('')
const ok = ref(true)
const signer = ref('法务-林砚')
const opinion = ref('违约金条款风险属实，按高风险口径确认。')

const caseData = computed<Record<string, any> | null>(() => {
  const cases = (state.value?.cases ?? {}) as Record<string, Record<string, any>>
  return cases[BATCH_NO] ?? Object.values(cases)[0] ?? null
})
const versions = computed<Record<string, any>[]>(() =>
  Object.values((state.value?.versions ?? {}) as Record<string, Record<string, any>>),
)
const clauses = computed<Record<string, any>[]>(() => caseData.value?.clauses ?? [])
const conflicts = computed<Record<string, any>[]>(() => caseData.value?.conflicts ?? [])
const c2ReviewId = computed<number | null>(
  () => clauses.value.find((c) => c.clause_no === C2_NO)?.review_id ?? null,
)

async function refresh() {
  state.value = await fetchRecoveryState()
  if (batchId.value === null && caseData.value) {
    batchId.value = Number(caseData.value.batch_id)
  }
}

function showEnvelope(envelope: ActionEnvelope, fallback: string) {
  ok.value = envelope.ok
  message.value = envelope.message || fallback
  if (envelope.entry?.recovery?.batch_id) {
    batchId.value = Number(envelope.entry.recovery.batch_id)
  }
}

async function setupAndRun() {
  busy.value = true
  message.value = ''
  try {
    const setup = await setupAcceptance()
    batchId.value = setup.batch_id
    const run = await batchAction(setup.batch_id, '运行批次', {})
    showEnvelope(run, '批次已运行')
    await refresh()
  } catch (error) {
    ok.value = false
    message.value = error instanceof Error ? error.message : '初始化失败'
  } finally {
    busy.value = false
  }
}

async function doRepair() {
  busy.value = true
  try {
    const result = await repairRules()
    ok.value = result.ok
    message.value = result.message
    await refresh()
  } catch (error) {
    ok.value = false
    message.value = error instanceof Error ? error.message : '修复失败'
  } finally {
    busy.value = false
  }
}

async function doEnable() {
  if (batchId.value === null) return
  busy.value = true
  try {
    const result = await enableVersion('VOCAB-NEW-2.0')
    ok.value = result.ok
    message.value = result.message
    await refresh()
  } catch (error) {
    ok.value = false
    message.value = error instanceof Error ? error.message : '启用失败'
  } finally {
    busy.value = false
  }
}

function credentialParams(phase: string, extra: Record<string, unknown> = {}) {
  const token = caseData.value?.credential?.token
  return {
    request_id: `UI-${phase}-${Date.now()}`,
    ...(token ? { credential: token } : {}),
    ...extra,
  }
}

async function doRecover(phase: string) {
  if (batchId.value === null) return
  busy.value = true
  try {
    const result = await recoverBatch(batchId.value, credentialParams(phase, { scope: 'open' }))
    showEnvelope(result, '恢复办理完成')
    await refresh()
  } catch (error) {
    ok.value = false
    message.value = error instanceof Error ? error.message : '恢复失败'
  } finally {
    busy.value = false
  }
}

async function doConfirmC2() {
  if (c2ReviewId.value === null) return
  busy.value = true
  try {
    const result = await confirmReview(c2ReviewId.value, signer.value || '人工复核员', opinion.value)
    showEnvelope(result, '人工确认完成')
    await refresh()
  } catch (error) {
    ok.value = false
    message.value = error instanceof Error ? error.message : '确认失败'
  } finally {
    busy.value = false
  }
}

async function doReprocess() {
  if (batchId.value === null) return
  busy.value = true
  try {
    const result = await recoverBatch(
      batchId.value,
      credentialParams('FINAL', { scope: 'all', clause_nos: [C2_NO] }),
    )
    showEnvelope(result, '再次处理完成')
    await refresh()
  } catch (error) {
    ok.value = false
    message.value = error instanceof Error ? error.message : '再次处理失败'
  } finally {
    busy.value = false
  }
}

function outcomeText(c: Record<string, any>): string {
  if (c.last_outcome === 'failed') return '运行故障·版本不可用'
  if (c.last_outcome === 'unknown') return '推理完成·模型未知'
  if (c.last_outcome === 'success') return c.review_status ? '已评估·待复核' : '已评估·结论明确'
  return c.state || '待评估'
}

function outcomeClass(c: Record<string, any>): string {
  if (c.last_outcome === 'failed') return 'rp-tag-bad'
  if (c.last_outcome === 'unknown') return 'rp-tag-warn'
  if (c.human_confirmed) return 'rp-tag-ok'
  return 'rp-tag-on'
}

onMounted(refresh)
</script>

<style scoped>
.recovery-panel {
  background: #fff;
  border: 1px solid var(--border, #cfdbd5);
  border-radius: 12px;
  padding: 16px;
  margin: 16px 0;
}
.rp-head {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: flex-start;
  flex-wrap: wrap;
}
.rp-head h3 {
  margin: 0 0 6px;
  font-size: 17px;
}
.rp-desc {
  margin: 0;
  color: var(--muted, #50665e);
  font-size: 13px;
  line-height: 1.7;
  max-width: 860px;
}
.rp-head-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.rp-message {
  margin: 12px 0 0;
  padding: 8px 12px;
  border-radius: 8px;
  background: #eef6ee;
  border: 1px solid #bcd9c2;
  color: #1d5c34;
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
}
.rp-message-bad {
  background: #fdecec;
  border-color: #f3b4b4;
  color: #b42318;
}
.rp-version-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 10px;
  margin: 14px 0;
}
.rp-version-card {
  border: 1px solid var(--border, #cfdbd5);
  border-radius: 10px;
  padding: 10px 12px;
  background: #fafcf9;
}
.rp-version-name {
  font-size: 14px;
  font-weight: 700;
  margin-bottom: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.rp-version-name code,
.rp-version-code {
  font-size: 11px;
  font-weight: 400;
  color: #344e40;
  word-break: break-all;
}
.rp-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.rp-tag {
  display: inline-block;
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #eef1ee;
  color: #44554c;
  border: 1px solid transparent;
  white-space: nowrap;
}
.rp-tag-ok { background: #e6f4ea; color: #1d5c34; border-color: #bfe3c9; }
.rp-tag-bad { background: #fdecec; color: #b42318; border-color: #f3c2c2; }
.rp-tag-warn { background: #fff4e0; color: #9a5b00; border-color: #f2d9a8; }
.rp-tag-on { background: #e8f0fe; color: #174ea6; border-color: #c2d6f7; }
.rp-tag-off { background: #f1f3f5; color: #667085; }
.rp-missing {
  margin-top: 8px;
  font-size: 12px;
  color: #b42318;
}
.rp-credential {
  display: flex;
  gap: 18px;
  flex-wrap: wrap;
  align-items: center;
  font-size: 13px;
  padding: 10px 12px;
  border: 1px dashed #9eafa4;
  border-radius: 10px;
  background: #f7faf6;
  margin-bottom: 12px;
}
.rp-credential code {
  font-size: 12px;
}
.rp-flow {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  align-items: center;
  margin-bottom: 14px;
}
.rp-signer {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--muted, #50665e);
}
.rp-signer input {
  width: 110px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 7px 8px;
  font: inherit;
}
.rp-table-wrap {
  max-height: 520px;
}
.rp-table td {
  vertical-align: top;
}
.rp-text {
  min-width: 260px;
  max-width: 380px;
  line-height: 1.6;
  color: #334155;
}
.rp-reason {
  margin-top: 6px;
  font-size: 12px;
  color: #b42318;
  line-height: 1.6;
  max-width: 320px;
}
.rp-sig {
  margin-top: 4px;
  font-size: 12px;
  color: #1d5c34;
  line-height: 1.6;
}
.rp-conflicts {
  margin-top: 14px;
  border-top: 1px solid var(--border, #cfdbd5);
  padding-top: 10px;
}
.rp-conflicts h4 {
  margin: 0 0 8px;
  font-size: 14px;
}
.rp-conflicts ul {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.8;
  color: #44554c;
}
.rp-conflict-at {
  color: var(--muted, #50665e);
  margin-right: 6px;
}
</style>
