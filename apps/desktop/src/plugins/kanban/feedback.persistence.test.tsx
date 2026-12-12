import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// eslint-disable-next-line no-restricted-imports
import { registerPluginLocales } from '@/i18n/plugin-i18n'

import { $boardSlug, bindApi, persistComment, persistManagedFeedback } from './api'
import { CommentComposer, RunInputReferences, TaskDrawer } from './drawer'
import { KANBAN_LOCALES } from './i18n'
import type { KanbanTaskDetail } from './types'

let disposeLocales: () => void
let disposeApi: () => void
let client: QueryClient
let detail: KanbanTaskDetail
let readback = true
let failure = false
let managerStatus = 'manager_notified'
const writes = vi.fn()

beforeEach(() => {
  disposeLocales = registerPluginLocales('kanban', KANBAN_LOCALES)
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  detail = {
    task: { id: 't_feedback', title: 'Feedback test', status: 'running' },
    comments: [],
    events: [],
    runs: [],
    links: { parents: [], children: [] }
  }
  readback = true
  failure = false
  managerStatus = 'manager_notified'
  writes.mockReset()
  disposeApi = bindApi(
    async (path, options) => {
      const endpoint = path.split('?')[0]

      if (options?.method === 'POST') {
        if (endpoint === '/dispatch') {
          return { ok: true } as never
        }

        writes(endpoint, options.body)

        if (failure) {
          throw new Error('save failed')
        }

        if (endpoint.endsWith('/comments') || endpoint.endsWith('/feedback')) {
          const body = (options.body as { body: string }).body
          const comment = { id: 42, body, author: 'desktop', created_at: 1 }

          if (readback) {
            detail = { ...detail, comments: [...detail.comments, comment] }
          }

          return { comment, manager_feedback: { status: managerStatus } } as never
        }

        return { ok: true } as never
      }

      if (endpoint === '/tasks/t_feedback') {
        return structuredClone(detail) as never
      }

      if (endpoint.endsWith('/log')) {
        return { exists: false, content: '' } as never
      }

      if (endpoint === '/profiles') {
        return { profiles: [] } as never
      }

      if (endpoint === '/orchestration') {
        return { default_assignee: '', resolved_default_assignee: '' } as never
      }

      return {} as never
    },
    { get: <T,>(_key: string, fallback: T) => fallback, set: vi.fn(), remove: vi.fn() },
    () => () => undefined
  )
  $boardSlug.set('default')
})

afterEach(() => {
  cleanup()
  disposeApi()
  disposeLocales()
  client.clear()
})

function drawer(managed = false) {
  if (managed) {
    detail.task = { ...detail.task, tenant: 'madhatter-daily-desk', created_by: 'madhatter-daily-desk', status: 'done' }
  }

  render(
    <QueryClientProvider client={client}>
      <TaskDrawer columns={['ready', 'running', 'done']} id="t_feedback" onClose={vi.fn()} onOpen={vi.fn()} />
    </QueryClientProvider>
  )
}

function typeNote(text = 'Revise the evidence') {
  const input = screen.getByRole('textbox')
  fireEvent.change(input, { target: { value: text } })

  return input as HTMLTextAreaElement
}

describe('durable feedback', () => {
  it('renders only supplied run input references and does not invent history', () => {
    const view = render(<RunInputReferences metadata={null} />)
    expect(view.container.textContent).toBe('')
    view.rerender(<RunInputReferences metadata="not json" />)
    expect(view.container.textContent).toBe('')
    view.rerender(
      <RunInputReferences
        metadata={{ packet_ref: { revision: 3 }, feedback_comment_ids: [42], unrelated: 'private' }}
      />
    )
    expect(view.container.textContent).toContain('"revision":3')
    expect(view.container.textContent).toContain('"feedback_comment_ids":[42]')
    expect(view.container.textContent).not.toContain('private')
  })

  it('keeps plain comments on managed cards as comments rather than revision requests', async () => {
    drawer(true)
    await screen.findByText('Feedback test')
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Comment' }))
    await waitFor(() => expect(input.value).toBe(''))
    expect(writes.mock.calls.map(call => call[0])).toEqual(['/tasks/t_feedback/comments'])
    expect(screen.getByRole('status').textContent).toBe('Comment saved')
  })

  it('retains the draft until the asynchronous durable operation finishes, and prevents duplicate sends', async () => {
    let resolve!: () => void

    const onSubmit = vi.fn(
      () =>
        new Promise<void>(done => {
          resolve = done
        })
    )

    render(<CommentComposer onSubmit={onSubmit} pending={false} />)
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Comment' }))
    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    expect(input.value).toBe('Revise the evidence')
    expect(onSubmit).toHaveBeenCalledTimes(1)
    await act(async () => resolve())
    expect(input.value).toBe('')
  })

  it('does not erase newer text typed during a save', async () => {
    let resolve!: () => void
    render(
      <CommentComposer
        onSubmit={() =>
          new Promise<void>(done => {
            resolve = done
          })
        }
        pending={false}
      />
    )
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Comment' }))
    typeNote('Next note')
    await act(async () => resolve())
    expect(input.value).toBe('Next note')
  })

  it('keeps draft and inline error when save fails', async () => {
    render(
      <CommentComposer
        onSubmit={async () => {
          throw new Error('save failed')
        }}
        pending={false}
      />
    )
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Comment' }))
    expect((await screen.findByRole('alert')).textContent).toContain('save failed')
    expect(input.value).toBe('Revise the evidence')
  })

  it('rejects an acknowledgement without an actual new comment row', async () => {
    readback = false
    await expect(persistComment('t_feedback', 'note')).rejects.toThrow('comment_readback_failed')
    expect(writes).toHaveBeenCalledWith('/tasks/t_feedback/comments', { author: 'desktop', body: 'note' })
  })

  it('rejects a managed response without its exact persisted row', async () => {
    readback = false
    await expect(
      persistManagedFeedback('t_feedback', { body: 'note', expected_revision: 3, idempotency_key: 'retry-1' })
    ).rejects.toThrow('comment_readback_failed')
    expect(writes).toHaveBeenCalledWith('/tasks/t_feedback/feedback', {
      body: 'note',
      expected_revision: 3,
      idempotency_key: 'retry-1'
    })
  })

  it('preserves ordinary note and requeue ordering', async () => {
    drawer()
    await screen.findByText('Feedback test')
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Requeue with note' }))
    await waitFor(() => expect(input.value).toBe(''))
    expect(writes.mock.calls.map(call => call[0])).toEqual(['/tasks/t_feedback/comments', '/tasks/t_feedback/reclaim'])
    expect(screen.getByRole('status').textContent).toContain('worker requeued')
  })

  it('does not reclaim or clear if ordinary comment readback fails', async () => {
    readback = false
    drawer()
    await screen.findByText('Feedback test')
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Requeue with note' }))
    await screen.findByRole('alert')
    expect(input.value).toBe('Revise the evidence')
    expect(writes.mock.calls.map(call => call[0])).toEqual(['/tasks/t_feedback/comments'])
  })

  it.each(['manager_notified', 'revision_queued', 'running', 'refused'])(
    'shows only the managed backend status %s without reclaim',
    async status => {
      managerStatus = status
      drawer(true)
      await screen.findByText('Feedback test')
      const input = typeNote()
      fireEvent.click(screen.getByRole('button', { name: 'Send feedback to manager' }))
      await waitFor(() => expect(input.value).toBe(''))

      const labels: Record<string, string> = {
        manager_notified: 'Manager notified',
        revision_queued: 'Revision queued',
        running: 'Revision running',
        refused: 'refused'
      }

      expect(screen.getByRole('status').textContent).toContain(`Comment saved · ${labels[status]}`)
      expect(writes.mock.calls.map(call => call[0])).toEqual(['/tasks/t_feedback/feedback'])
      expect(writes.mock.calls[0][1]).toMatchObject({
        body: 'Revise the evidence',
        idempotency_key: expect.any(String)
      })
      expect(screen.queryByText('Delivered to the running worker within a few seconds.')).toBeNull()
    }
  )

  it('retries managed feedback with the same idempotency key and no raw reclaim fallback', async () => {
    failure = true
    drawer(true)
    await screen.findByText('Feedback test')
    const input = typeNote()
    fireEvent.click(screen.getByRole('button', { name: 'Send feedback to manager' }))
    await screen.findByRole('alert')
    expect(input.value).toBe('Revise the evidence')
    const first = writes.mock.calls[0][1]
    failure = false
    fireEvent.click(screen.getByRole('button', { name: 'Send feedback to manager' }))
    await waitFor(() => expect(input.value).toBe(''))
    expect(writes.mock.calls[1][1]).toEqual(first)
    expect(writes.mock.calls.map(call => call[0])).toEqual(['/tasks/t_feedback/feedback', '/tasks/t_feedback/feedback'])
  })
})
