export async function refreshAfterUpload<T>(
  item: T,
  isCurrent: () => boolean,
  apply: (item: T) => void,
  refresh: () => Promise<unknown>,
  onRefreshError: (error: unknown) => void,
): Promise<'refreshed' | 'retrying' | 'stale'> {
  if (!isCurrent()) return 'stale'
  apply(item)
  try {
    await refresh()
  } catch (error) {
    if (!isCurrent()) return 'stale'
    onRefreshError(error)
    return 'retrying'
  }
  return isCurrent() ? 'refreshed' : 'stale'
}
