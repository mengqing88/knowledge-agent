import type { PaperVersion } from '../../types/index'

export type SelectionScope =
  | {kind: 'folder'; value: string}
  | {kind: 'tag'; value: string}
  | {kind: 'visible'; ids: string[]}

function selectable(paper: PaperVersion) {
  return paper.status === 'ready' && paper.is_active
}

/** A batch only ever touches ready, active versions; unavailable ones are not silently added. */
export function scopeMatches(paper: PaperVersion, scope: SelectionScope) {
  if (!selectable(paper)) return false
  if (scope.kind === 'folder') return paper.folder === scope.value
  if (scope.kind === 'tag') return (paper.tags || []).includes(scope.value)
  return scope.ids.includes(paper.id)
}

/**
 * Add or remove every selectable version in a scope, keeping the existing
 * selection order and never exceeding the snapshot document cap.
 */
export function batchSelect(
  items: PaperVersion[],
  scope: SelectionScope,
  selectedIds: string[],
  limit: number,
  mode: 'add' | 'remove' = 'add',
) {
  const matched = items.filter(paper => scopeMatches(paper, scope)).map(paper => paper.id)
  if (mode === 'remove') {
    const drop = new Set(matched)
    const ids = selectedIds.filter(id => !drop.has(id))
    return {ids, matched: matched.length, changed: selectedIds.length - ids.length, omitted: 0}
  }
  const selected = new Set(selectedIds)
  const candidates = matched.filter(id => !selected.has(id))
  const free = Math.max(0, limit - selectedIds.length)
  const added = candidates.slice(0, free)
  return {
    ids: [...selectedIds, ...added],
    matched: matched.length,
    changed: added.length,
    omitted: candidates.length - added.length,
  }
}
