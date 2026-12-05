/** 异常批次恢复链路的专用接口封装（与通用动作接口共享同一后端引擎）。 */
import { request } from './client'

export type RecoveryState = Record<string, any>
export type ActionEnvelope = { ok: boolean; message: string; entry?: Record<string, any> | null }

async function postJson<T>(path: string, body: Record<string, unknown> = {}): Promise<T> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  return (await response.json()) as T
}

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error(`接口返回 ${response.status}`)
  return (await response.json()) as T
}

export function fetchRecoveryState(): Promise<RecoveryState> {
  return getJson<RecoveryState>('/api/recovery/state')
}

export function setupAcceptance(): Promise<{ ok: boolean; batch_id: number; batch_no: string; message: string }> {
  return postJson('/api/recovery/setup')
}

export function resetScenario(): Promise<RecoveryState> {
  return postJson('/api/recovery/reset')
}

export function repairRules(): Promise<{ ok: boolean; message: string }> {
  return postJson('/api/recovery/repair-rules')
}

export function enableVersion(version = 'VOCAB-NEW-2.0'): Promise<{ ok: boolean; message: string }> {
  return postJson('/api/recovery/enable-version', { version })
}

export function batchAction(
  batchId: number,
  action: string,
  params: Record<string, unknown> = {},
): Promise<ActionEnvelope> {
  return postJson<ActionEnvelope>(`/api/recovery/batches/${batchId}/actions`, { action, params })
}

export function recoverBatch(
  batchId: number,
  params: Record<string, unknown>,
): Promise<ActionEnvelope> {
  return postJson<ActionEnvelope>(`/api/recovery/batches/${batchId}/recover`, { params })
}

export function confirmReview(
  reviewId: number,
  signer: string,
  opinion: string,
): Promise<ActionEnvelope> {
  return postJson<ActionEnvelope>(`/api/recovery/reviews/${reviewId}/confirm`, {
    signer,
    opinion,
  })
}

export function fetchPendingReviews(batchNo?: string): Promise<{
  ok: boolean
  total: number
  items: Record<string, any>[]
}> {
  const query = batchNo ? `?batch_no=${encodeURIComponent(batchNo)}` : ''
  return getJson(`/api/recovery/pending-reviews${query}`)
}
