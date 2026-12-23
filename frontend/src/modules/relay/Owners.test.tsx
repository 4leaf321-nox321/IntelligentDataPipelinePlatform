/**
 * 담당자 — 누가 알림을 받는지 그대로 말하고, 시스템 관리자만 바꾼다. 받는 사람의 규칙은 서버의 것이다
 * (`tests/api/test_relay_owners.py`).
 */

import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { Owner } from '@/modules/relay/api'
import { ApiError } from '@/shared/api/client'

const relayApi = vi.hoisted(() => ({ putOwners: vi.fn(), ownerCandidates: vi.fn() }))
vi.mock('@/modules/relay/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/modules/relay/api')>()),
  relayApi,
}))

import { alsoTold, OwnersLine } from '@/modules/relay/Owners'

const person = (id: string, over: Partial<Owner> = {}): Owner => ({
  id,
  name: `사람 ${id}`,
  department: '시험팀',
  active: true,
  admin: false,
  ...over,
})

const PEOPLE = {
  total: 45,
  people: [
    { id: 'a', name: '사람 a', login: 'a@example.local', active: true },
    { id: 'c', name: '사람 c', login: 'c@example.local', active: true },
    { id: 'd', name: '사람 d', login: 'd@example.local', active: false },
  ],
}

function show(owners: Owner[], admin = true) {
  const onChanged = vi.fn()
  const { container } = render(<OwnersLine slug="plm-tasks" owners={owners} admin={admin} onChanged={onChanged} />)
  return { onChanged, container }
}

describe('담당자', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    relayApi.ownerCandidates.mockResolvedValue(PEOPLE)
    relayApi.putOwners.mockResolvedValue([])
  })

  it('담당자 말고 누가 더 알림을 받는지 말한다', () => {
    expect(alsoTold([])).toBe('시스템 관리자 전원에게 알림')
    expect(alsoTold([person('a', { active: false, admin: true })])).toBe('시스템 관리자 전원에게 알림')
    expect(alsoTold([person('a')])).toBe('시스템 관리자에게도 함께 알림')
    expect(alsoTold([person('a'), person('b', { admin: true })])).toBe('')
  })

  it('미지정이면 그렇게, 정지된 계정이면 그 사람 곁에 — 바꾸기는 관리자만', () => {
    const { container } = show([], false)
    expect(container).toHaveTextContent('미지정(시스템 관리자 전원에게 알림)')
    expect(screen.queryByRole('button', { name: '담당자 변경' })).not.toBeInTheDocument()
    const line = show([person('a'), person('b', { active: false })]).container
    expect(line).toHaveTextContent('사람 a시험팀사람 b시험팀정지된 계정(시스템 관리자에게도 함께 알림)')
  })

  it('한 사람을 빼고 다른 사람을 찾아 더해 통째로 저장한다', async () => {
    const { onChanged } = show([person('a'), person('b')])
    await userEvent.click(screen.getByRole('button', { name: '담당자 변경' }))
    const dialog = await screen.findByRole('dialog', { name: '담당자 변경' })
    await userEvent.click(within(dialog).getByRole('button', { name: '사람 b 제외' }))
    await userEvent.click(within(dialog).getByRole('combobox', { name: '담당자 추가' }))
    await userEvent.type(await screen.findByPlaceholderText('이름 또는 로그인 아이디로 검색'), '사람')
    await waitFor(() => expect(relayApi.ownerCandidates).toHaveBeenLastCalledWith('사람'))
    // 이미 고른 사람 · 정지된 계정은 까닭과 함께 막힌다.
    expect(screen.getByRole('button', { name: /사람 a.*추가됨/ })).toBeDisabled()
    expect(screen.getByRole('button', { name: /사람 d.*사용할 수 없는 계정/ })).toBeDisabled()
    await userEvent.click(screen.getByRole('button', { name: /사람 c/ }))
    const listed = within(within(dialog).getByRole('list', { name: '담당자' })).getAllByRole('listitem')
    expect(listed.map((one) => one.textContent)).toEqual(['사람 a시험팀', '사람 cc@example.local'])
    await userEvent.click(within(dialog).getByRole('button', { name: '저장' }))
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(relayApi.putOwners).toHaveBeenCalledWith('plm-tasks', ['a', 'c'])
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('모두 빼면 전원에게 간다고 말하고, 저장이 안 되면 창에 남아 까닭을 보인다', async () => {
    relayApi.putOwners.mockRejectedValue(
      new ApiError(422, { error: { code: 'DR-RELAY-0056', message: '사용할 수 없는 계정입니다: 사람 a.' } }),
    )
    const { onChanged } = show([person('a')])
    await userEvent.click(screen.getByRole('button', { name: '담당자 변경' }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.click(within(dialog).getByRole('button', { name: '사람 a 제외' }))
    expect(within(dialog).getByText('담당자가 없습니다. 시스템 관리자 전원에게 알립니다.')).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: '저장' }))
    expect(await within(dialog).findByText(/사용할 수 없는 계정입니다/)).toBeInTheDocument()
    expect(relayApi.putOwners).toHaveBeenCalledWith('plm-tasks', [])
    expect(onChanged).not.toHaveBeenCalled()
  })
})
