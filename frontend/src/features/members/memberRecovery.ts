function httpStatus(error: unknown) {
  if (typeof error !== 'object' || error === null || !('status' in error)) return
  return typeof error.status === 'number' ? error.status : undefined
}

export async function reconcileMemberMutation<T>(
  reload: () => Promise<T[]>,
  isCurrent: () => boolean,
  isApplied: (members: T[]) => boolean,
  apply: (members: T[]) => void,
): Promise<boolean | undefined> {
  let members: T[]
  try {
    members = await reload()
  } catch (error) {
    if (httpStatus(error) !== undefined) throw error
    return false
  }
  if (!isCurrent()) return
  apply(members)
  return isApplied(members)
}

export async function reconcileCorpusAccess<T extends {id: string; role: string}>(
  reload: () => Promise<T[]>,
  isCurrent: () => boolean,
  corpusId: string,
  expectedRole: string | null,
  apply: (corpora: T[]) => void,
): Promise<boolean | undefined> {
  let corpora: T[]
  try {
    corpora = await reload()
  } catch (error) {
    if (httpStatus(error) !== undefined) throw error
    return false
  }
  if (!isCurrent()) return
  const current = corpora.find(corpus => corpus.id === corpusId)
  const isApplied = expectedRole === null
    ? current === undefined
    : current?.role === expectedRole
  apply(corpora)
  return isApplied
}
