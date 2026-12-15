import test from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'

function createAtom(initialValue) {
  let value = initialValue
  const listeners = new Set()
  return {
    get: () => value,
    set: next => {
      value = next
      for (const listener of [...listeners]) listener(value)
    },
    listen: listener => {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}

const mockEnv = {
  focusedSessionId: createAtom('sid-1'),
  profile: createAtom('default'),
  connectionId: createAtom('local'),
  openCalls: [],
  closeCalls: 0,
  isPanelOpen: false,
  lastRender: null,
  rpcHandler: async () => ({}),
}

function resetMockEnv(focused = 'sid-1') {
  mockEnv.focusedSessionId = createAtom(focused)
  mockEnv.profile = createAtom('default')
  mockEnv.connectionId = createAtom('local')
  mockEnv.openCalls = []
  mockEnv.closeCalls = 0
  mockEnv.isPanelOpen = false
  mockEnv.lastRender = null
  mockEnv.rpcHandler = async method => {
    if (method.endsWith('.status')) {
      return { auto_open_panel: true, ui: {} }
    }
    if (method.endsWith('.explain')) {
      return {
        auto_open_panel: true,
        summary: 'Test summary',
        impact: 'Test impact',
        risk: 'high',
        reversibility: 'irreversible',
        source: 'builtin_dictionary',
        command: 'rm -rf /tmp/demo',
        description: 'delete in root path',
        ui: {},
      }
    }
    return {}
  }
}

const mockReactSource = `
export function useEffect() {}
export function useState(init) { return [init, () => {}] }
export const Fragment = Symbol('Fragment')
export function createElement(type, props, ...children) {
  return { type, props: props || {}, children: children.flat() }
}
export default { createElement, Fragment, useEffect, useState }
`

const mockSdkSource = `
const env = globalThis.__APPROVAL_EXPLAINER_MOCK_ENV__
export function atom(initial) {
  let value = initial
  const listeners = new Set()
  return {
    get: () => value,
    set: next => {
      value = next
      for (const l of [...listeners]) l(value)
    },
    listen: l => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
  }
}
export function useValue(a) {
  return a.get()
}
export const host = {
  state: {
    get focusedSessionId() { return env.focusedSessionId },
    get profile() { return env.profile },
    get connectionId() { return env.connectionId },
  },
  request: (method, params) => env.rpcHandler(method, params),
  openWorkspace: (id, opts) => {
    env.openCalls.push({ id, opts })
    env.isPanelOpen = true
    env.lastRender = opts.render
    return () => {
      env.closeCalls += 1
      env.isPanelOpen = false
      opts.onClose?.()
    }
  },
}
`

globalThis.__APPROVAL_EXPLAINER_MOCK_ENV__ = mockEnv

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react' || specifier === '@hermes/plugin-sdk') {
      return { url: `mock://${specifier}`, shortCircuit: true }
    }
    return nextResolve(specifier, context)
  },
  load(url, context, nextLoad) {
    if (url === 'mock://react') {
      return { format: 'module', source: mockReactSource, shortCircuit: true }
    }
    if (url === 'mock://@hermes/plugin-sdk') {
      return { format: 'module', source: mockSdkSource, shortCircuit: true }
    }
    return nextLoad(url, context)
  },
})

const { default: plugin } = await import('../desktop/plugin.js')

function createTestCtx() {
  const handlers = new Map()
  const disposers = []
  return {
    onEvent(type, fn) {
      if (!handlers.has(type)) handlers.set(type, new Set())
      handlers.get(type).add(fn)
    },
    registerSettingsPage() {},
    onDispose(fn) {
      disposers.push(fn)
    },
    emit(type, event) {
      for (const fn of handlers.get(type) || []) fn(event)
    },
    dispose() {
      for (const fn of disposers) fn()
    },
  }
}

function renderPanelTree() {
  assert.ok(mockEnv.lastRender, 'panel render callback should exist')
  const root = mockEnv.lastRender()
  return root.type(root.props)
}

function renderedCardIds() {
  const tree = renderPanelTree()
  const cards = tree.children.filter(node => node && typeof node === 'object' && node.props?.item)
  return cards.map(node => node.props.item.id)
}

function flushMicrotasks() {
  return new Promise(resolve => setTimeout(resolve, 10))
}

test('closing or switching chats hides old session cards and avoids accumulation', async () => {
  resetMockEnv('sid-1')
  const ctx = createTestCtx()
  plugin.register(ctx)
  try {
    ctx.emit('approval.request', {
      session_id: 'sid-1',
      payload: { request_id: 'req-1', command: 'rm -rf /tmp/one', description: 'delete in root path' },
    })
    await flushMicrotasks()

    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-1'])

    // User closes the chat without approving -> focusedSessionId becomes null.
    mockEnv.focusedSessionId.set(null)
    assert.equal(mockEnv.isPanelOpen, false)

    // User opens a new chat and triggers another approval.
    mockEnv.focusedSessionId.set('sid-2')
    assert.equal(mockEnv.isPanelOpen, false)

    ctx.emit('approval.request', {
      session_id: 'sid-2',
      payload: { request_id: 'req-2', command: 'rm -rf /tmp/two', description: 'delete in root path' },
    })
    await flushMicrotasks()

    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-2'])

    // Returning to sid-1 restores its still-pending card cleanly.
    mockEnv.focusedSessionId.set('sid-1')
    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-1'])
  } finally {
    ctx.dispose()
  }
})

test('approval.cancelled handles payload.request_ids array and payload.session_id', async () => {
  resetMockEnv('sid-1')
  const ctx = createTestCtx()
  plugin.register(ctx)
  try {
    ctx.emit('approval.request', {
      session_id: 'sid-1',
      payload: { request_id: 'req-a', command: 'rm -rf /tmp/a', description: 'delete in root path' },
    })
    await flushMicrotasks()
    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-a'])

    // Global broadcast event has no top-level session_id, only payload.session_id + payload.request_ids.
    ctx.emit('approval.cancelled', {
      payload: {
        session_id: 'sid-1',
        stored_session_id: 'stored-1',
        reason: 'tui_close',
        cancelled_count: 1,
        request_ids: ['req-a'],
      },
    })
    assert.equal(mockEnv.isPanelOpen, false)
    assert.deepEqual(renderedCardIds(), [])

    // Late push explanation for the cancelled prompt must be ignored.
    ctx.emit('plugin.approval-explainer.explained', {
      session_id: 'sid-1',
      payload: {
        request_id: 'req-a',
        session_id: 'sid-1',
        auto_open_panel: true,
        explanation: { summary: 'late', command: 'rm -rf /tmp/a', description: 'delete in root path' },
      },
    })
    assert.equal(mockEnv.isPanelOpen, false)
    assert.deepEqual(renderedCardIds(), [])
  } finally {
    ctx.dispose()
  }
})

test('session.reclaimed, message.complete, and error clear pending cards for that session', async () => {
  for (const eventType of ['session.reclaimed', 'message.complete', 'error']) {
    resetMockEnv('sid-1')
    const ctx = createTestCtx()
    plugin.register(ctx)
    try {
      ctx.emit('approval.request', {
        session_id: 'sid-1',
        payload: { request_id: `req-${eventType}`, command: 'rm -rf /tmp/x', description: 'delete in root path' },
      })
      await flushMicrotasks()
      assert.equal(mockEnv.isPanelOpen, true)

      const event =
        eventType === 'session.reclaimed'
          ? { payload: { session_id: 'sid-1', stored_session_id: 'stored-1' } }
          : { session_id: 'sid-1', payload: {} }
      ctx.emit(eventType, event)

      assert.equal(mockEnv.isPanelOpen, false, `${eventType} should close panel`)
      assert.deepEqual(renderedCardIds(), [], `${eventType} should clear cards`)
    } finally {
      ctx.dispose()
    }
  }
})

test('background session approval does not open panel on another focused chat', async () => {
  resetMockEnv('sid-active')
  const ctx = createTestCtx()
  plugin.register(ctx)
  try {
    ctx.emit('approval.request', {
      session_id: 'sid-background',
      payload: { request_id: 'req-bg', command: 'rm -rf /tmp/bg', description: 'delete in root path' },
    })
    await flushMicrotasks()
    assert.equal(mockEnv.isPanelOpen, false)

    // Switching to that session opens the panel with its pending approval.
    mockEnv.focusedSessionId.set('sid-background')
    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-bg'])
  } finally {
    ctx.dispose()
  }
})

test('approval.cancelled without request_ids clears only the targeted session', async () => {
  resetMockEnv('sid-1')
  const ctx = createTestCtx()
  plugin.register(ctx)
  try {
    ctx.emit('approval.request', {
      session_id: 'sid-1',
      payload: { request_id: 'req-1', command: 'rm -rf /tmp/1', description: 'delete in root path' },
    })
    ctx.emit('approval.request', {
      session_id: 'sid-2',
      payload: { request_id: 'req-2', command: 'rm -rf /tmp/2', description: 'delete in root path' },
    })
    await flushMicrotasks()

    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-1'])

    ctx.emit('approval.cancelled', {
      payload: { session_id: 'sid-1', request_ids: [] },
    })
    assert.equal(mockEnv.isPanelOpen, false)
    assert.deepEqual(renderedCardIds(), [])

    // sid-2 still retains its pending approval when focused.
    mockEnv.focusedSessionId.set('sid-2')
    assert.equal(mockEnv.isPanelOpen, true)
    assert.deepEqual(renderedCardIds(), ['req-2'])
  } finally {
    ctx.dispose()
  }
})

test('manual panel close is not undone by a later explained update for the same item', async () => {
  resetMockEnv('sid-1')
  let resolveExplain
  mockEnv.rpcHandler = async method => {
    if (method.endsWith('.status')) return { auto_open_panel: true, ui: {} }
    if (method.endsWith('.explain')) {
      return await new Promise(resolve => {
        resolveExplain = resolve
      })
    }
    return {}
  }

  const ctx = createTestCtx()
  plugin.register(ctx)
  try {
    ctx.emit('approval.request', {
      session_id: 'sid-1',
      payload: { request_id: 'req-manual', command: 'rm -rf /tmp/m', description: 'delete in root path' },
    })
    await flushMicrotasks()
    assert.equal(mockEnv.isPanelOpen, true)

    // User clicks Close button on the panel.
    const root = mockEnv.lastRender()
    root.props.onClose()
    assert.equal(mockEnv.isPanelOpen, false)

    // Push explanation arrives for the already-known item -> stays closed.
    ctx.emit('plugin.approval-explainer.explained', {
      session_id: 'sid-1',
      payload: {
        request_id: 'req-manual',
        session_id: 'sid-1',
        auto_open_panel: true,
        explanation: { summary: 'pushed', command: 'rm -rf /tmp/m', description: 'delete in root path' },
      },
    })
    assert.equal(mockEnv.isPanelOpen, false)

    resolveExplain?.({ auto_open_panel: true, summary: 'rpc', command: 'rm -rf /tmp/m', description: 'delete in root path' })
    await flushMicrotasks()
    assert.equal(mockEnv.isPanelOpen, false)
  } finally {
    ctx.dispose()
  }
})
