import {ApiError} from '../../api/client.ts'
import type {Corpus} from '../../types/index.ts'

export async function recoverCorpusRename(
  reload: () => Promise<Corpus[]>,
  isCurrent: () => boolean,
  corpusId: string,
  expectedName: string,
  apply: (items: Corpus[]) => void,
): Promise<'recovered' | 'unconfirmed' | 'stale'> {
  let items: Corpus[]
  try {
    items = await reload()
  } catch (error) {
    if (error instanceof ApiError) throw error
    return 'unconfirmed'
  }
  if (!isCurrent()) return 'stale'
  if (!items.some(item => item.id === corpusId && item.name === expectedName)) return 'unconfirmed'
  apply(items)
  return 'recovered'
}
