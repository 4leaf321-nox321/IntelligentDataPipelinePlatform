/**
 * 정의 편집 — 출발 판을 불러 칸을 고치고, 바뀐 칸을 보인 뒤 초안으로 저장한다(사용하지 않는다). 「본문(JSON)」
 * 은 읽히지 않으면 칸으로 돌아가지 않고 까닭을 말한다. 비밀을 적으면 저장하지 않는다.
 */

import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { AdapterKinds, DefinitionVersion } from '@/modules/relay/api'

const relayApi = vi.hoisted(() => ({
  adapterKinds: vi.fn(),
  definition: vi.fn(),
  definitionFile: vi.fn(),
  saveDefinition: vi.fn(),
}))
vi.mock('@/modules/relay/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/modules/relay/api')>()),
  relayApi,
}))

const f = (name: string, type = 'str', required = false, fallback: unknown = null) => ({
  name,
  type,
  required,
  default: fallback,
  doc: '',
})
const KINDS: AdapterKinds = {
  kinds: [
    {
      kind: 'rest',
      doc: '',
      required: ['base_url', 'path', 'key', 'columns'],
      fields: [
        f('base_url', 'str', true),
        f('path', 'str', true),
        f('page_size', 'int', false, 100),
        f('params', 'Mapping[str, str]'),
        f('key', 'str | Sequence[str]', true),
        f('columns', 'Mapping[str, str]', true),
        f('auth', 'Auth'),
      ],
    },
  ],
  auth: [],
  secret_fields: ['dsn', 'password', 'secret', 'token'],
}

const BODY = {
  format: 'relay-pipeline/1',
  slug: 'plm-tasks',
  source: 'plm',
  adapter: {
    kind: 'rest',
    base_url: 'http://plm.local',
    path: '/tasks',
    key: 'code',
    columns: { CODE: 'code', DUE: 'due' },
    auth: { kind: 'bearer', token_env: 'PLM_TOKEN' },
  },
  target: { name: '자주검증 Datahub', server: 'http://hub', token_env: 'HUB_TOKEN' },
  schedule: { daily_at: '01:00' },
}

const VERSIONS: DefinitionVersion[] = [
  {
    version: 3,
    status: 'active',
    note: '처음 판',
    client: '화면',
    created_at: '2026-11-02T10:00:00Z',
    activated_at: '2026-11-02T11:00:00Z',
    summary: '',
  },
]

async function mount(onSaved = vi.fn()) {
  const { DefinitionEditor } = await import('@/modules/relay/DefinitionEditor')
  render(<DefinitionEditor slug="plm-tasks" versions={VERSIONS} onSaved={onSaved} onClose={vi.fn()} />)
  return onSaved
}

describe('정의 편집', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    relayApi.adapterKinds.mockResolvedValue(KINDS)
    relayApi.definition.mockResolvedValue({ ...VERSIONS[0], body: BODY })
    relayApi.definitionFile.mockResolvedValue({ path: '/defs/plm-tasks.json', body: null, problems: [] })
    relayApi.saveDefinition.mockResolvedValue({ version: 5, problems: [] })
  })

  it('사용 중인 판을 불러 칸을 고치고, 바뀐 칸을 보인 뒤 초안으로 저장한다', async () => {
    const onSaved = await mount()
    await waitFor(() => expect(relayApi.definition).toHaveBeenCalledWith('plm-tasks', 3))
    const path = await screen.findByLabelText('path')
    expect(path).toHaveValue('/tasks')
    expect(screen.getByTestId('definition-changes')).toHaveTextContent('원본 대비 변경 사항 없음')
    expect(screen.getByRole('button', { name: '초안 저장' })).toBeDisabled()

    await userEvent.clear(path)
    await userEvent.type(path, '/v2/tasks')
    await userEvent.type(screen.getByLabelText('page_size'), '200')
    await userEvent.selectOptions(screen.getByLabelText('인증 방식'), 'ntlm')
    await userEvent.type(screen.getByLabelText('계정(CORP\\svc_relay)'), 'CORP\\svc')
    await userEvent.type(screen.getByLabelText('열 2 원천 위치'), '.at')
    await userEvent.selectOptions(screen.getByRole('combobox', { name: '실행 주기' }), 'every')
    await userEvent.click(screen.getByLabelText('수신 검증 사용'))
    expect(screen.getByTestId('definition-changes')).toHaveTextContent(
      '원본 대비 변경 사항: adapter.path · adapter.columns.DUE · adapter.auth.kind · adapter.auth.user(추가) · adapter.page_size(추가) · schedule.daily_at(삭제) · schedule.every_minutes(추가) · intake(추가)',
    )
    await userEvent.type(screen.getByLabelText('정의 메모'), '경로 v2')
    await userEvent.click(screen.getByRole('button', { name: '초안 저장' }))
    await waitFor(() => expect(relayApi.saveDefinition).toHaveBeenCalled())
    const [slug, body, note] = relayApi.saveDefinition.mock.calls[0]
    expect([slug, note]).toEqual(['plm-tasks', '경로 v2'])
    expect(body).toEqual({
      ...BODY,
      adapter: {
        ...BODY.adapter,
        path: '/v2/tasks',
        page_size: 200,
        columns: { CODE: 'code', DUE: 'due.at' },
        auth: { kind: 'ntlm', token_env: 'PLM_TOKEN', user: 'CORP\\svc' },
      },
      schedule: { every_minutes: 60 },
      intake: false,
    })
    expect(onSaved).toHaveBeenCalledWith({ version: 5, problems: [] })
  })

  it('실행 주기 — 시각을 여럿, 요일을 골라 정의의 schedule 로 저장한다', async () => {
    await mount()
    await screen.findByLabelText('path')
    expect(screen.getByRole('combobox', { name: '실행 주기' })).toHaveValue('daily')
    expect(screen.getByLabelText('실행 시각 1')).toHaveValue('01:00')
    // 시각이 하나면 지울 수 없다 — 돌지 않게 하려면 「수동」 이다.
    expect(screen.queryByRole('button', { name: '실행 시각 1 삭제' })).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: '시각 추가' }))
    await userEvent.type(screen.getByLabelText('실행 시각 2'), '13:30')
    await userEvent.click(screen.getByLabelText('실행 요일 금'))
    await userEvent.click(screen.getByLabelText('실행 요일 월'))
    await userEvent.type(screen.getByLabelText('정의 메모'), '평일 두 번')
    await userEvent.click(screen.getByRole('button', { name: '초안 저장' }))
    await waitFor(() => expect(relayApi.saveDefinition).toHaveBeenCalledTimes(1))
    expect(relayApi.saveDefinition.mock.calls[0][1].schedule).toEqual({
      daily_at: ['01:00', '13:30'],
      weekdays: ['mon', 'fri'],
    })

    await userEvent.click(screen.getByRole('button', { name: '실행 시각 1 삭제' }))
    await userEvent.click(screen.getByLabelText('실행 요일 금'))
    await userEvent.click(screen.getByLabelText('실행 요일 월'))
    await userEvent.click(screen.getByRole('button', { name: '초안 저장' }))
    await waitFor(() => expect(relayApi.saveDefinition).toHaveBeenCalledTimes(2))
    expect(relayApi.saveDefinition.mock.calls[1][1].schedule).toEqual({ daily_at: '13:30' })

    await userEvent.selectOptions(screen.getByRole('combobox', { name: '실행 주기' }), 'manual')
    expect(screen.queryByLabelText('실행 요일 월')).not.toBeInTheDocument()
  })

  it('대조 주기 — 매주 고른 요일 · 시각을 정의의 reconcile 로 저장하고, 사용 안 함은 false', async () => {
    await mount()
    await screen.findByLabelText('path')
    const kind = screen.getByRole('combobox', { name: '대조 주기' })
    expect(kind).toHaveValue('server')
    await userEvent.selectOptions(kind, 'weekly')
    expect(screen.getByLabelText('대조 요일 일')).toBeChecked()
    await userEvent.click(screen.getByLabelText('대조 요일 수'))
    await userEvent.type(screen.getByLabelText('대조 시각'), '02:30')
    expect(screen.getByTestId('definition-changes')).toHaveTextContent('reconcile(추가)')
    await userEvent.type(screen.getByLabelText('정의 메모'), '대조 요일')
    await userEvent.click(screen.getByRole('button', { name: '초안 저장' }))
    await waitFor(() => expect(relayApi.saveDefinition).toHaveBeenCalled())
    expect(relayApi.saveDefinition.mock.calls[0][1].reconcile).toEqual({ weekdays: ['wed', 'sun'], at: '02:30' })

    await userEvent.selectOptions(kind, 'off')
    expect(screen.queryByLabelText('대조 시각')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: '초안 저장' }))
    await waitFor(() => expect(relayApi.saveDefinition).toHaveBeenCalledTimes(2))
    expect(relayApi.saveDefinition.mock.calls[1][1].reconcile).toBe(false)
  })

  it('본문(JSON) — 읽히지 않으면 까닭을 말하고, 비밀을 적으면 저장하지 않는다', async () => {
    await mount()
    await screen.findByLabelText('path')
    await userEvent.click(screen.getByRole('button', { name: 'JSON 편집' }))
    const text = screen.getByLabelText('정의 원문')
    await userEvent.clear(text)
    await userEvent.type(text, '{{not json')
    await userEvent.click(screen.getByRole('button', { name: '항목 편집' }))
    expect(screen.getByText(/원문의 JSON 형식이 올바르지 않습니다/)).toBeInTheDocument()
    expect(screen.getByLabelText('정의 원문')).toBeInTheDocument() // 칸으로 돌아가지 않았다

    const leaked = { ...BODY, adapter: { ...BODY.adapter, auth: { kind: 'bearer', token: 's3cret' } } }
    await userEvent.clear(text)
    await userEvent.click(text)
    await userEvent.paste(JSON.stringify(leaked))
    await userEvent.click(screen.getByRole('button', { name: '항목 편집' }))
    expect(await screen.findByText(/adapter.auth.token: 인증 정보의 값은 정의에 입력할 수 없습니다/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '초안 저장' })).toBeDisabled()
    expect(relayApi.saveDefinition).not.toHaveBeenCalled()
  })

  it('정의 파일이 없으면 그렇다고 말한다', async () => {
    const { DefinitionEditor } = await import('@/modules/relay/DefinitionEditor')
    render(<DefinitionEditor slug="plm-tasks" versions={[]} onSaved={vi.fn()} onClose={vi.fn()} />)
    expect(await screen.findByText(/같은 slug의 정의 파일이 없습니다/)).toBeInTheDocument()
  })
})
