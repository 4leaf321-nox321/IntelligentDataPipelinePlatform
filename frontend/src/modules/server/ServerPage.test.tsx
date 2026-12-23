/**
 * [서버] 화면 — 열리고, 서버가 준 것을 그대로 보인다. 이 화면에는 시험이 없어서, 서버에서 뺀 칸을 읽다 멈추는
 * 채로 첫 판부터 나갔다(2026-12-23). 응답의 모양은 명세에서 만든 타입이 지킨다(`ServerStatus`).
 */

import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { ServerStatus } from '@/shared/api/types'

const client = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('@/shared/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/shared/api/client')>()),
  api: client,
}))
vi.mock('@/shared/auth/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u1', is_system_admin: false, memberships: [] } }),
}))

import ServerPage from '@/modules/server/ServerPage'

function status(over: Partial<ServerStatus> = {}): ServerStatus {
  return {
    app_name: '데이터 중계',
    app_slug: 'relay',
    extensions: [],
    extensions_unknown: [],
    version: 'v1.2.3',
    app_env: 'production',
    database_url_safe: 'postgresql+psycopg://relay:***@localhost/relay',
    schema_head: '0004',
    schema_current: '0004',
    schema_behind: false,
    disk: { path: '/', total_bytes: 100 * 1024 ** 3, free_bytes: 60 * 1024 ** 3, used_percent: 40 },
    backup: {
      configured: true,
      path: '/backup',
      last_at: '2026-12-23T00:00:00Z',
      age_hours: 3,
      stale: false,
      problem: null,
    },
    counts: [
      { label: '작업 워커(동작 중)', count: 1 },
      { label: '실행 주기 타이머(동작 중)', count: 0 },
    ],
    started_at: '2026-12-23T00:00:00Z',
    ...over,
  }
}

const mount = () =>
  render(
    <MemoryRouter>
      <ServerPage />
    </MemoryRouter>,
  )

describe('서버 화면', () => {
  beforeEach(() => {
    client.get.mockReset()
    client.get.mockResolvedValue(status())
  })

  it('버전 · 스키마 · 백업과, 워커 · 타이머가 도는지 보인다', async () => {
    mount()
    expect(await screen.findByText('v1.2.3')).toBeInTheDocument()
    expect(screen.getByText('0004')).toBeInTheDocument()
    expect(screen.getByText('(3시간 전)')).toBeInTheDocument()
    const timer = screen.getByText('실행 주기 타이머(동작 중)').closest('li')!
    expect(within(timer).getByText('0')).toBeInTheDocument()
  })

  it('스키마가 뒤처졌거나 백업이 오래됐으면 말한다', async () => {
    const old = { ...status().backup, stale: true, problem: '마지막 백업이 3일 전입니다.' }
    client.get.mockResolvedValue(status({ schema_behind: true, schema_current: '0003', backup: old }))
    mount()
    expect(await screen.findByText(/스키마가 코드보다 이전 버전입니다\(0003 → 0004\)/)).toBeInTheDocument()
    expect(screen.getByText(/마지막 백업이 3일 전입니다/)).toBeInTheDocument()
  })
})
