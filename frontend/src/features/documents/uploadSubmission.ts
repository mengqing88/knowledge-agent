import {ApiError, type api as client} from '../../api/client.ts'
import type {PaperVersion} from '../../types/index.ts'

interface UploadDraft {
  ownerId: string
  corpusId: string
  file: File
  fields: {title: string; folder: string; tags: string; paper_id?: string}
}

interface PendingUpload {
  key: string
}

type Storage = Pick<globalThis.Storage, 'getItem' | 'setItem' | 'removeItem'>

export function createUploadSubmitter(
  api: Pick<typeof client, 'upload'>,
  storage: () => Storage,
) {
  const pending = new Map<string, PendingUpload>()

  function read(key: string) {
    const cached = pending.get(key)
    if (cached) return cached
    try {
      const value = storage().getItem(key)
      if (!value) return
      const saved = JSON.parse(value) as PendingUpload
      if (typeof saved?.key === 'string') return saved
    } catch {
      return
    }
  }

  function write(key: string, upload: PendingUpload) {
    pending.set(key, upload)
    try {
      storage().setItem(key, JSON.stringify(upload))
    } catch {
      // In-memory recovery still protects retries until the page is closed.
    }
  }

  function clear(key: string) {
    pending.delete(key)
    try {
      storage().removeItem(key)
    } catch {
      // The uploaded version remains visible in the document list.
    }
  }

  async function submit(draft: UploadDraft, isCurrent: () => boolean): Promise<PaperVersion | undefined> {
    const {file, fields, corpusId, ownerId} = draft
    const value = JSON.stringify([
      ownerId, corpusId, fields.paper_id || null, file.name, file.size, file.lastModified,
      fields.title, fields.folder, fields.tags,
    ])
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value))
    const signature = Array.from(new Uint8Array(digest),
      byte => byte.toString(16).padStart(2, '0')).join('')
    if (!isCurrent()) return

    const storageKey = `knowledge-agent:pending-upload:${signature}`
    const previous = read(storageKey)
    const upload = previous ?? {key: crypto.randomUUID()}
    write(storageKey, upload)
    try {
      const version = await api.upload(corpusId, file, fields, upload.key)
      if (!isCurrent()) return
      clear(storageKey)
      return version
    } catch (error) {
      if (!isCurrent()) return
      if (error instanceof ApiError && error.status >= 400 && error.status < 500 &&
          error.status !== 408 && error.status !== 499) {
        if (!previous || error.status === 409) clear(storageKey)
        throw error
      }
      const detail = error instanceof Error ? ` ${error.message}` : ''
      throw new Error(`上传结果未确认，请重新选择相同文件并保持表单内容后重试。${detail}`, {cause: error})
    }
  }

  return {submit}
}
