/**
 * Which part of the workbench is on screen, and how the URL keeps track of it.
 *
 * The three areas the plan asks for - document library, question detail and
 * the review queue - are separate views. The view lives in the query string
 * so that a reload keeps the same place, the browser back button works, and a
 * reader who follows a review link is sent somewhere they may look at instead
 * of an empty page.
 */
export type WorkbenchView = 'library' | 'question' | 'review'

export const WORKBENCH_VIEWS: WorkbenchView[] = ['library', 'question', 'review']
export const VIEW_LABELS: Record<WorkbenchView, string> = {
  library: '资料', question: '问答', review: '审核',
}

export function isWorkbenchView(value: unknown): value is WorkbenchView {
  return typeof value === 'string' && (WORKBENCH_VIEWS as string[]).includes(value)
}

export function parseView(search: string): WorkbenchView {
  const value = new URLSearchParams(search).get('view')
  return isWorkbenchView(value) ? value : 'library'
}

export function viewQuery(view: WorkbenchView): string {
  return `?view=${view}`
}

/** The review queue is only meaningful for members who may approve answers. */
export function resolveView(requested: WorkbenchView, canReview: boolean): WorkbenchView {
  return requested === 'review' && !canReview ? 'library' : requested
}

/**
 * Thin adapter over the history API. `go` records a new entry, `replace`
 * rewrites the current one, and `sync` re-reads the URL after a back or
 * forward navigation.
 */
export function createViewRouter(onChange: (view: WorkbenchView) => void,
                                location: {pathname: string; search: string},
                                history: {pushState: (state: unknown, title: string, url: string) => void
                                          replaceState: (state: unknown, title: string, url: string) => void
                                          back: () => void}) {
  function go(view: WorkbenchView, replace = false) {
    const url = `${location.pathname}${viewQuery(view)}`
    if (replace) history.replaceState({view}, '', url)
    else history.pushState({view}, '', url)
    onChange(view)
  }
  function sync() {onChange(parseView(location.search))}
  return {go, sync}
}
