import type { PaperVersion } from '../../types/index'

export function createPaperListLoader(
  fetchPapers: (corpusId: string, includeHistory: boolean, signal: AbortSignal) => Promise<PaperVersion[]>,
  timeoutMs = 15_000,
) {
  let active: AbortController | undefined
  function cancel() {
    const controller = active
    active = undefined
    controller?.abort()
  }
  return {
    cancel,
    isPending: () => active !== undefined,
    async load(corpusId: string, includeHistory: boolean, isCurrent: () => boolean,
      apply: (items: PaperVersion[]) => void) {
      cancel()
      const controller = new AbortController()
      const {signal} = controller
      active = controller
      const timer = setTimeout(() => controller.abort(new Error('加载文档列表超时，请重试。')), timeoutMs)
      try {
        const items = await fetchPapers(corpusId, includeHistory, signal)
        signal.throwIfAborted()
        if (active === controller && isCurrent()) apply(items)
      } catch (error) {
        if (active === controller && isCurrent()) throw signal.aborted ? signal.reason : error
      } finally {
        clearTimeout(timer)
        if (active === controller) active = undefined
      }
    },
  }
}
