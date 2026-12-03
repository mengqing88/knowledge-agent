import {ApiError} from '../../api/client.ts'

export async function recoverDocumentRetry<T extends {id: string; status: string}>(
  reload: () => Promise<T[]>,
  isCurrent: () => boolean,
  versionId: string,
  apply: (items: T[]) => void,
): Promise<'recovered' | 'unconfirmed' | 'stale'> {
  let items: T[]
  try {
    items = await reload()
  } catch (error) {
    if (error instanceof ApiError) throw error
    return 'unconfirmed'
  }
  if (!isCurrent()) return 'stale'
  const version = items.find(item => item.id === versionId)
  if (!version || version.status === 'failed') return 'unconfirmed'
  apply(items)
  return 'recovered'
}
