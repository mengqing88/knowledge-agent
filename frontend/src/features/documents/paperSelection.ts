import type { PaperVersion } from '../../types/index'

function readyIds(items: PaperVersion[]) {
  return items.filter(paper => paper.status === 'ready' && paper.is_active).map(paper => paper.id)
}

export function initialPaperSelection(items: PaperVersion[], limit: number) {
  const ids = readyIds(items)
  return {ids: ids.slice(0, limit), omitted: Math.max(0, ids.length - limit)}
}

export function updatePaperSelection(
  selectedIds: string[],
  items: PaperVersion[],
  previousReadyIds: Set<string>,
  limit: number,
) {
  const ready = readyIds(items)
  const readySet = new Set(ready)
  const retained = selectedIds.filter(id => readySet.has(id)).slice(0, limit)
  const selected = new Set(retained)
  const available = Math.max(0, limit - retained.length)
  const newlyReady = ready.filter(id => !previousReadyIds.has(id) && !selected.has(id))
  return [...retained, ...newlyReady.slice(0, available)]
}

export function canSelectPaper(paper: PaperVersion, selectedIds: string[], limit: number) {
  if (paper.status !== 'ready' || !paper.is_active) return false
  return selectedIds.includes(paper.id) || selectedIds.length < limit
}
