import {ApiError} from '../../api/client.ts'

export interface DocumentEdit {
  paper_id: string
  title: string
  folder: string
  tags: string[]
}

export async function recoverDocumentEdit<T extends DocumentEdit>(
  reload: () => Promise<T[]>,
  isCurrent: () => boolean,
  expected: DocumentEdit,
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

  const versions = items.filter(item => item.paper_id === expected.paper_id)
  const recovered = versions.length > 0 && versions.every(item =>
    item.title === expected.title && item.folder === expected.folder &&
    item.tags.length === expected.tags.length && item.tags.every((tag, index) => tag === expected.tags[index]))
  if (!recovered) return 'unconfirmed'

  apply(items)
  return 'recovered'
}
