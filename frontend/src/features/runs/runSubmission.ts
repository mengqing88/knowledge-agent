import {ApiError, type api as client} from '../../api/client.ts'
import type {Snapshot} from '../../types/index.ts'

interface RunDraft {
  ownerId: string
  corpusId: string
  question: string
  mode: string
  source: {versionIds: string[]} | {parentId: string; snapshot: Snapshot}
}

interface PendingSubmission {
  key: string
  snapshotId?: string
}

export function createRunSubmitter(
  api: Pick<typeof client, 'snapshot' | 'readSnapshot' | 'createRun'>,
  storage: () => Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>,
) {
  const pending = new Map<string, PendingSubmission>()

  function read(key: string) {
    const cached = pending.get(key)
    if (cached) return cached
    try {
      const value = storage().getItem(key)
      if (!value) return
      const saved = JSON.parse(value) as PendingSubmission
      if (typeof saved?.key === 'string' &&
          (saved.snapshotId === undefined || typeof saved.snapshotId === 'string')) return saved
    } catch {
      return
    }
  }

  function write(key: string, submission: PendingSubmission) {
    pending.set(key, submission)
    try {
      storage().setItem(key, JSON.stringify(submission))
    } catch {
      // In-memory recovery still protects retries until the page is closed.
    }
  }

  function clear(key: string) {
    pending.delete(key)
    try {
      storage().removeItem(key)
    } catch {
      // The successful run is also visible in the user's run history.
    }
  }

  async function submit(draft: RunDraft, isCurrent: () => boolean) {
    const {corpusId, question, mode, source} = draft
    const followup = 'parentId' in source
    const scope = followup
      ? {parentId: source.parentId, snapshotId: source.snapshot.id}
      : {versionIds: [...source.versionIds].sort()}
    const value = JSON.stringify([draft.ownerId, corpusId, question, mode, scope])
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value))
    const signature = Array.from(new Uint8Array(digest),
      byte => byte.toString(16).padStart(2, '0')).join('')
    if (!isCurrent()) return
    const storageKey = `knowledge-agent:pending-run:${signature}`
    const previous = read(storageKey)
    let submission = previous ?? {key: crypto.randomUUID()}
    write(storageKey, submission)
    try {
      let snapshot: Snapshot
      if (followup) snapshot = source.snapshot
      else if (submission.snapshotId) snapshot = await api.readSnapshot(submission.snapshotId)
      else snapshot = await api.snapshot(corpusId, source.versionIds, mode, submission.key)
      if (typeof snapshot?.id !== 'string' || !snapshot.id) throw new Error('问答响应缺少快照编号')
      if (!isCurrent()) return

      submission = {...submission, snapshotId: snapshot.id}
      write(storageKey, submission)
      const run = await api.createRun(snapshot.id, question, submission.key, followup ? source.parentId : undefined, mode)
      if (typeof run?.id !== 'string' || !run.id) throw new Error('问答响应缺少任务编号')
      if (!isCurrent()) return
      clear(storageKey)
      return {run, snapshot}
    } catch (error) {
      if (!isCurrent()) return
      if (error instanceof ApiError && error.status >= 400 && error.status < 500 &&
          error.status !== 408 && error.status !== 499) {
        // A rejection of a retry does not resolve an earlier unknown result.
        if (!previous && !submission.snapshotId) clear(storageKey)
        throw error
      }
      const detail = error instanceof Error ? ` ${error.message}` : ''
      throw new Error(`问答提交结果未确认，请保持问题、材料和模式，再次发送。${detail}`, {cause: error})
    }
  }

  return {submit}
}
