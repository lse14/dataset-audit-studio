type TimerId = ReturnType<typeof window.setTimeout>

type TaskRefreshPolicyOptions = {
  clearTimeout: (timer: TimerId) => void
  scheduleRefresh: () => void
  scheduleTimeout: (callback: () => void, delay: number) => TimerId
}

const fallbackDelayMs = 5000
const batchRefreshDelayMs = 2500

export function createTaskRefreshPolicy({
  clearTimeout,
  scheduleRefresh,
  scheduleTimeout,
}: TaskRefreshPolicyOptions) {
  let fallbackTimer: TimerId | null = null
  let batchTimer: TimerId | null = null
  let streamOpen = false
  let disposed = false

  const clearBatch = () => {
    if (batchTimer === null) return
    clearTimeout(batchTimer)
    batchTimer = null
  }

  const clearFallback = () => {
    if (fallbackTimer === null) return
    clearTimeout(fallbackTimer)
    fallbackTimer = null
  }

  const scheduleFallback = () => {
    if (streamOpen || fallbackTimer !== null) return
    fallbackTimer = scheduleTimeout(() => {
      fallbackTimer = null
      if (streamOpen) return
      scheduleRefresh()
      scheduleFallback()
    }, fallbackDelayMs)
  }

  return {
    dispose() {
      disposed = true
      streamOpen = true
      clearBatch()
      clearFallback()
    },
    onEvent(event: Event) {
      if (disposed) return
      if (event.type !== 'batch_committed') {
        // Gate, control and completion events must bypass the batch throttle.
        clearBatch()
        scheduleRefresh()
        return
      }
      // Refreshing a full workspace can scan millions of evidence rows.
      // Do not restart this timer for each batch or a busy task may starve it.
      if (batchTimer !== null) return
      batchTimer = scheduleTimeout(() => {
        batchTimer = null
        scheduleRefresh()
      }, batchRefreshDelayMs)
    },
    onError() {
      streamOpen = false
      scheduleFallback()
    },
    onOpen() {
      streamOpen = true
      clearFallback()
    },
    start() {
      scheduleFallback()
    },
  }
}
