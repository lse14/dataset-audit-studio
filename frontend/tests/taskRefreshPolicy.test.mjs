import assert from 'node:assert/strict'
import test from 'node:test'

import { createTaskRefreshPolicy } from '../src/taskRefreshPolicy.ts'

function createTimerHarness() {
  let nextId = 1
  const timers = new Map()
  const cleared = []
  return {
    clearTimeout(id) {
      cleared.push(id)
      timers.delete(id)
    },
    cleared,
    scheduleTimeout(callback, delay) {
      const id = nextId++
      timers.set(id, { callback, delay })
      return id
    },
    timers,
  }
}

test('stops fallback refreshes while the task event stream is open', () => {
  const harness = createTimerHarness()
  const policy = createTaskRefreshPolicy({
    clearTimeout: harness.clearTimeout,
    scheduleRefresh: () => {},
    scheduleTimeout: harness.scheduleTimeout,
  })

  policy.start()
  assert.deepEqual([...harness.timers.values()].map((timer) => timer.delay), [5000])

  policy.onOpen()
  assert.equal(harness.timers.size, 0)
  assert.deepEqual(harness.cleared, [1])
})

test('batch events coalesce without postponing the next update or delaying completion', () => {
  const harness = createTimerHarness()
  let refreshes = 0
  const policy = createTaskRefreshPolicy({
    clearTimeout: harness.clearTimeout,
    scheduleRefresh: () => { refreshes += 1 },
    scheduleTimeout: harness.scheduleTimeout,
  })
  policy.onOpen()
  for (let i = 0; i < 100; i += 1) policy.onEvent({ type: 'batch_committed' })
  assert.deepEqual([...harness.timers.keys()], [1])
  const first = harness.timers.get(1)
  assert.equal(first.delay, 2500)
  harness.timers.delete(1)
  first.callback()
  assert.equal(refreshes, 1)
  policy.onEvent({ type: 'batch_committed' })
  policy.onEvent({ type: 'phase_completed' })
  assert.equal(refreshes, 2)
  assert.equal(harness.timers.size, 0)
  policy.onEvent({ type: 'batch_committed' })
  policy.dispose()
  policy.onEvent({ type: 'phase_completed' })
  assert.equal(refreshes, 2)
  assert.equal(harness.timers.size, 0)
})

test('restarts one fallback timer after an event stream error and clears it on dispose', () => {
  const harness = createTimerHarness()
  let refreshes = 0
  const policy = createTaskRefreshPolicy({
    clearTimeout: harness.clearTimeout,
    scheduleRefresh: () => {
      refreshes += 1
    },
    scheduleTimeout: harness.scheduleTimeout,
  })

  policy.start()
  policy.onError()
  assert.equal(harness.timers.size, 1)

  const [[timerId, { callback, delay }]] = harness.timers.entries()
  assert.equal(delay, 5000)
  harness.timers.delete(timerId)
  callback()
  assert.equal(refreshes, 1)
  assert.equal(harness.timers.size, 1)

  policy.dispose()
  assert.equal(harness.timers.size, 0)
})
