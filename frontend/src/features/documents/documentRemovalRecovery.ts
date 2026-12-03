import {ApiError} from '../../api/client.ts'

export async function recoverDocumentRemoval<T extends {paper_id: string}>(
  reload: () => Promise<T[]>,
  isCurrent: () => boolean,
  paperId: string,
  apply: (items: T[]) => void,
): Promise<'removed' | 'unconfirmed' | 'stale'> {
  let items: T[]
  try {
    items = await reload()
  } catch (error) {
    if (error instanceof ApiError) throw error
    return 'unconfirmed'
  }
  if (!isCurrent()) return 'stale'
  if (items.some(item => item.paper_id === paperId)) return 'unconfirmed'
  apply(items)
  return 'removed'
}
