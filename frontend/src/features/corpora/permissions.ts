import type { Corpus } from '../../types/index'

/**
 * Who may do what inside a knowledge base. The server enforces the same rules
 * through require_role; keeping the frontend copy here means one file answers
 * "what does this role allow" for both the menu and the panels.
 */
export function canEdit(corpus?: Corpus | null): boolean {
  return ['admin', 'editor'].includes(corpus?.role || '')
}

export function isAdmin(corpus?: Corpus | null): boolean {
  return corpus?.role === 'admin'
}

export function canReviewAnswers(corpus?: Corpus | null): boolean {
  return ['admin', 'editor'].includes(corpus?.role || '')
}
