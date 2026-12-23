/**
 * 연결 지도 — 서버가 준 마디를 그리고, 살펴볼 것을 먼저 말하고, 거르기는 그 길만 남긴다.
 *
 * 흐름도(React Flow)를 흉내 내지 않고 그대로 띄운다 — 마디에 크기를 주므로 재기 전에도 그려진다.
 */

import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { sampleMap, withDraft, withEnded, withManyTypes } from '@/modules/relay/fixtures'

const relayApi = vi.hoisted(() => ({ map: vi.fn(), putConsumerName: vi.fn() }))
vi.mock('@/modules/relay/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/modules/relay/api')>()),
  relayApi,
}))
const auth = vi.hoisted(() => ({ admin: false }))
vi.mock('@/shared/auth/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u1', is_system_admin: auth.admin, memberships: [] } }),
}))

async function mount(entry = '/relay/map') {
  const { default: RelayMapPage } = await import('@/modules/relay/RelayMapPage')
  render(
    <MemoryRouter initialEntries={[entry]}>
      <RelayMapPage />
    </MemoryRouter>,
  )
}

describe('연결 지도', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = false
  })

  it('원천부터 그 너머까지 마디를 그리고, 살펴볼 것을 먼저 말한다', async () => {
    relayApi.map.mockResolvedValue(sampleMap())
    await mount()

    expect(await screen.findByText('plm-tasks')).toBeInTheDocument()
    // 거르기의 고를 것에도 같은 이름이 있다 — 그림 안에서 찾는다.
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    for (const label of ['PLM', 'MES', 'GET /tasks · plm.local', '자주검증 Datahub', 'plm_model', '리포트 아카이브']) {
      expect(flow.getAllByText(label).length).toBeGreaterThan(0)
    }
    // 열 제목이 그림 안에 선다.
    expect(flow.getByText('대상 SP')).toBeInTheDocument()
    expect(flow.getByText('후속 수신처')).toBeInTheDocument()
    // 상태는 배지로 — 닿지 않는 대상 · 실패한 파이프라인.
    expect(flow.getByText('연결 불가')).toBeInTheDocument()
    expect(flow.getByText('실패')).toBeInTheDocument()
    expect(screen.getByText('제조 데이터허브(http://mfg)에 연결할 수 없습니다.')).toBeInTheDocument()

    // 파이프라인은 상세로, 적용 대기는 대상 SP 의 계획으로(새 탭).
    expect(screen.getByText('plm-models').closest('a')).toHaveAttribute('href', '/relay/pipelines/plm-models')
    const plan = screen.getByText('계획 확인').closest('a')
    expect(plan).toHaveAttribute('href', 'http://hub/jobs?job=j-1')
    expect(plan).toHaveAttribute('target', '_blank')
    expect(screen.getAllByText('계획 확인')).toHaveLength(1)
  })

  it('초안 마디는 점선 테두리에 회색 배지 — 범례도 그렇게 말한다', async () => {
    relayApi.map.mockResolvedValue(withDraft(sampleMap()))
    await mount()
    await screen.findByText('plm-parts')
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    const card = flow.getByText('plm-parts').closest('[data-testid="relay-node-pipeline"]')!
    expect(card).toHaveClass('border-dashed')
    expect(within(card as HTMLElement).getByText('초안(미사용)')).toHaveClass('bg-muted')
    // 정상 마디는 점선이 아니다.
    const ok = flow.getByText('plm-tasks').closest('[data-testid="relay-node-pipeline"]')!
    expect(ok).not.toHaveClass('border-dashed')
    expect(screen.getByText('초안(미사용, 정의 버전을 사용하기 전에는 실행되지 않음)')).toBeInTheDocument()
  })

  it('사용을 종료한 파이프라인은 숨기고 몇 개인지 말한다 — 누르면 그것만 점선으로', async () => {
    relayApi.map.mockResolvedValue(withEnded(sampleMap()))
    await mount()
    await screen.findByText('plm-tasks')
    const flow = () => within(document.querySelector<HTMLElement>('.react-flow')!)
    expect(flow().queryByText('plm-tasks-old')).not.toBeInTheDocument()
    expect(screen.getByText(/파이프라인 3 ·|파이프라인 3$/)).toBeInTheDocument()
    expect(screen.getByText(/상태 필터에서 '사용 종료'를 선택할 때만 표시/)).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: '사용 종료 1개 숨김' }))
    const card = (await flow().findByText('plm-tasks-old')).closest('[data-testid="relay-node-pipeline"]')!
    expect(card).toHaveClass('border-dashed')
    expect(flow().queryByText('plm-tasks')).not.toBeInTheDocument()
    expect(screen.getByLabelText('상태')).toHaveValue('ended')
    expect(screen.queryByRole('button', { name: /숨김/ })).not.toBeInTheDocument()
  })

  it('모두 사용을 종료했으면 빈 그림 대신 그렇다고 말한다', async () => {
    const map = sampleMap()
    relayApi.map.mockResolvedValue({
      ...map,
      nodes: map.nodes.map((one) =>
        one.kind === 'pipeline' ? { ...one, status: 'ended', status_label: '사용 종료' } : one,
      ),
    })
    await mount()
    expect(await screen.findByText('사용 중인 파이프라인 없음')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '사용 종료 3개 숨김' })).toBeInTheDocument()
  })

  it('마지막 대조에서 어긋난 파이프라인은 「어긋남 N건」 — 대조 시각은 풍선 도움말에, 범례도 말한다', async () => {
    relayApi.map.mockResolvedValue(sampleMap())
    await mount()
    await screen.findByText('plm-tasks')
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    const card = flow.getByText('plm-tasks').closest<HTMLElement>('[data-testid="relay-node-pipeline"]')!
    const drift = within(card).getByTestId('relay-drift')
    expect(drift).toHaveTextContent('불일치3건')
    expect(within(drift).getByText('불일치')).toHaveClass('bg-amber-500/10')
    expect(card.getAttribute('title')).toMatch(/마지막 대조 .+ · 대상 불일치 3건/)
    // 테두리는 실행의 상태 그대로 — 대조는 흐름을 멈추지 않는다.
    expect(card).toHaveClass('border-emerald-500/50')
    // 어긋남이 0 이거나 대조한 적이 없으면 아무것도 안 단다.
    expect(flow.getAllByTestId('relay-drift')).toHaveLength(1)
    const models = flow.getByText('plm-models').closest<HTMLElement>('[data-testid="relay-node-pipeline"]')!
    expect(models.getAttribute('title')).not.toMatch(/대조/)
    expect(screen.getByText(/N건 = 마지막 대조에서 대상 SP와 기준 출력이 다른 객체 · 관계 수/)).toBeInTheDocument()
  })

  it('전송 보류는 마지막 적용 이후 늘었을 때만 지도에 — 어긋남이 있으면 그것이 자리를 쓴다', async () => {
    const map = sampleMap()
    for (const node of map.nodes) {
      if (node.label === 'plm-tasks') node.detail = { ...node.detail, withheld: 9, withheld_new: 9 }
      if (node.label === 'plm-models') node.detail = { ...node.detail, withheld: 40, withheld_new: 37 }
      if (node.label === 'mes-lots') node.detail = { ...node.detail, withheld: 5, withheld_new: 0 }
    }
    relayApi.map.mockResolvedValue(map)
    await mount()
    await screen.findByText('plm-tasks')
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    const card = (name: string) =>
      flow.getByText(name).closest<HTMLElement>('[data-testid="relay-node-pipeline"]')!
    expect(flow.getAllByTestId('relay-withheld')).toHaveLength(1)
    expect(within(card('plm-models')).getByTestId('relay-withheld')).toHaveTextContent('전송 보류40건')
    // 자리를 못 받은 것도 풍선 도움말은 말한다.
    expect(within(card('plm-tasks')).getByTestId('relay-drift')).toBeInTheDocument()
    expect(card('plm-tasks').getAttribute('title')).toContain('전송 보류 9건(마지막 적용 이후 9건 증가)')
    expect(card('mes-lots').getAttribute('title')).toContain('전송 보류 5건')
  })

  it('원천으로 거르면 다른 원천의 길이 사라진다', async () => {
    relayApi.map.mockResolvedValue(sampleMap())
    await mount()
    await screen.findByText('plm-tasks')

    await userEvent.selectOptions(screen.getByLabelText('원천 시스템'), 'system:mes')
    await waitFor(() => expect(screen.queryByText('plm-tasks')).not.toBeInTheDocument())
    expect(screen.getByText('mes-lots')).toBeInTheDocument()
    expect(screen.queryByText('리포트 아카이브')).not.toBeInTheDocument()
    expect(screen.getByText(/파이프라인 1 \/ 3/)).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: '필터 해제' }))
    expect(await screen.findByText('plm-tasks')).toBeInTheDocument()
  })

  it('타입이 많은 대상은 「타입 N개」 하나로 서고, 누르면 그 대상의 타입만 표시하고 다시 숨긴다', async () => {
    relayApi.map.mockResolvedValue(withManyTypes(sampleMap(), 5))
    await mount()
    await screen.findByText('plm-tasks')
    const flow = () => within(document.querySelector<HTMLElement>('.react-flow')!)
    expect(flow().getByText('타입 8개')).toBeInTheDocument()
    expect(flow().queryByText('plm_task')).not.toBeInTheDocument()
    // 타입이 적은 대상은 그대로, 건수는 타입 곁에.
    expect(flow().getByText('lot')).toBeInTheDocument()
    expect(screen.getByText(/타입이 5개를 넘는 대상은 '타입 N개' 하나로 표시/)).toBeInTheDocument()

    // 흐름도 안은 click 만 보낸다 — mousedown 은 끌기(d3-zoom)가 받아 시험 환경에서 창을 찾다 깨진다.
    fireEvent.click(flow().getByText('타입 8개'))
    expect(await flow().findByText('plm_task')).toBeInTheDocument()
    expect(flow().getByText('plm_extra_5')).toBeInTheDocument()
    expect(flow().getByText('타입 숨김')).toBeInTheDocument()
    expect(flow().getAllByTestId('relay-node-type')).toHaveLength(9)

    fireEvent.click(flow().getByText('타입 숨김'))
    await waitFor(() => expect(flow().queryByText('plm_task')).not.toBeInTheDocument())
    expect(flow().getByText('타입 표시')).toBeInTheDocument()
  })

  it('타입으로 거르면 그 타입을 보내는 파이프라인만 남는다', async () => {
    relayApi.map.mockResolvedValue(withManyTypes(sampleMap(), 5))
    await mount()
    await screen.findByText('plm-tasks')
    await userEvent.selectOptions(screen.getByLabelText('타입'), 'plm_task')
    await waitFor(() => expect(screen.queryByText('plm-models')).not.toBeInTheDocument())
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    expect(flow.getByText('plm-tasks')).toBeInTheDocument()
    // 남은 타입이 하나라 접지 않는다.
    expect(flow.getByText('plm_task')).toBeInTheDocument()
    expect(flow.queryByText(/^타입 \d+개$/)).not.toBeInTheDocument()
    expect(screen.getByText(/파이프라인 1 \/ 3/)).toBeInTheDocument()
  })

  it('요약 보기는 원천 시스템 · 대상의 짝마다 파이프라인을 모으고, 그룹은 그 경로의 전체 보기로 간다', async () => {
    relayApi.map.mockResolvedValue(sampleMap())
    await mount('/relay/map?view=summary')
    await screen.findByText('파이프라인 2개')
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    // PLM → 자주검증 Datahub 에 둘, MES → 제조 데이터허브 에 하나. API · 타입 열은 그리지 않는다.
    expect(flow.getByText('파이프라인 2개').closest('a')).toHaveAttribute(
      'href',
      '/relay/map?view=full&system=system%3Aplm&target=target%3Ahub',
    )
    expect(flow.getByText('파이프라인 1개')).toBeInTheDocument()
    expect(flow.getAllByText('확인 필요 2건').length).toBe(1)
    expect(flow.queryByText('plm_model')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '요약' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('확인 필요만 — 정상인 파이프라인의 경로는 숨긴다', async () => {
    const map = sampleMap()
    // plm-tasks 를 대조까지 정상으로 — 그러면 확인 필요는 적용 대기 · 실패 둘이다.
    const tasks = map.nodes.find((one) => one.id === 'pipeline:plm-tasks')!
    tasks.detail = { ...tasks.detail, drift: 0 }
    relayApi.map.mockResolvedValue(map)
    await mount('/relay/map?status=attention')
    expect(await screen.findByText('plm-models')).toBeInTheDocument()
    expect(screen.getByText('mes-lots')).toBeInTheDocument()
    expect(screen.queryByText('plm-tasks')).not.toBeInTheDocument()
    expect(screen.getByLabelText('상태')).toHaveValue('attention')
  })

  it('[대상 다시 조회]는 대상 상태를 저장값 대신 지금 조회한다', async () => {
    relayApi.map.mockResolvedValue(sampleMap())
    await mount()
    await screen.findByText('plm-tasks')
    expect(relayApi.map).toHaveBeenLastCalledWith(false)
    await userEvent.click(screen.getByRole('button', { name: /대상 다시 조회/ }))
    await waitFor(() => expect(relayApi.map).toHaveBeenLastCalledWith(true))
    await userEvent.click(screen.getByRole('button', { name: /새로 고침/ }))
    await waitFor(() => expect(relayApi.map).toHaveBeenCalledTimes(3))
    expect(relayApi.map).toHaveBeenLastCalledWith(false)
  })

  it('시스템 관리자는 후속 수신처를 클릭해 표시 이름을 변경한다 — 대상 SP의 토큰 이름은 그대로', async () => {
    auth.admin = true
    relayApi.map.mockResolvedValue(sampleMap())
    relayApi.putConsumerName.mockResolvedValue({})
    await mount()
    await screen.findByText('plm-tasks')
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    const card = flow.getByText('리포트 아카이브').closest<HTMLElement>('[data-testid="relay-node-downstream"]')!
    expect(card).toHaveClass('cursor-pointer')
    expect(within(card).getByText("토큰 'report-sync' · 마지막 수신 2026-11-04T08:00")).toBeInTheDocument()
    expect(screen.getByText(/후속 수신처를 클릭하면 표시 이름 변경/)).toBeInTheDocument()

    fireEvent.click(flow.getByText('리포트 아카이브'))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('후속 수신처 표시 이름 변경')).toBeInTheDocument()
    expect(within(dialog).getByText('report-sync')).toBeInTheDocument()
    expect(within(dialog).getByText('http://hub')).toBeInTheDocument()
    const input = within(dialog).getByLabelText('표시 이름')
    expect(input).toHaveValue('리포트 아카이브')
    await userEvent.clear(input)
    await userEvent.type(input, '  품질 리포트 ')
    await userEvent.click(within(dialog).getByRole('button', { name: '저장' }))
    await waitFor(() =>
      expect(relayApi.putConsumerName).toHaveBeenCalledWith('http://hub', 'tok-report', '품질 리포트'),
    )
    // 저장하면 창을 닫고 지도를 다시 읽는다.
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(relayApi.map).toHaveBeenCalledTimes(2)
  })

  it('표시 이름을 비우고 저장하면 토큰 이름으로 돌아간다', async () => {
    auth.admin = true
    relayApi.map.mockResolvedValue(sampleMap())
    relayApi.putConsumerName.mockResolvedValue({})
    await mount()
    await screen.findByText('plm-tasks')
    fireEvent.click(within(document.querySelector<HTMLElement>('.react-flow')!).getByText('리포트 아카이브'))
    const dialog = await screen.findByRole('dialog')
    await userEvent.clear(within(dialog).getByLabelText('표시 이름'))
    expect(within(dialog).getByLabelText('표시 이름')).toHaveAttribute('placeholder', 'report-sync')
    await userEvent.click(within(dialog).getByRole('button', { name: '저장' }))
    await waitFor(() => expect(relayApi.putConsumerName).toHaveBeenCalledWith('http://hub', 'tok-report', ''))
  })

  it('시스템 관리자가 아니면 후속 수신처는 눌리지 않는다', async () => {
    relayApi.map.mockResolvedValue(sampleMap())
    await mount()
    await screen.findByText('plm-tasks')
    const flow = within(document.querySelector<HTMLElement>('.react-flow')!)
    const card = flow.getByText('리포트 아카이브').closest<HTMLElement>('[data-testid="relay-node-downstream"]')!
    expect(card).not.toHaveClass('cursor-pointer')
    expect(screen.queryByText(/후속 수신처를 클릭하면 표시 이름 변경/)).not.toBeInTheDocument()
    fireEvent.click(flow.getByText('리포트 아카이브'))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('파이프라인이 없으면 정의를 어디 두는지 말한다', async () => {
    relayApi.map.mockResolvedValue({ generated_at: '', nodes: [], edges: [], problems: [] })
    await mount()
    expect(await screen.findByText('파이프라인 없음')).toBeInTheDocument()
    expect(screen.getByText('RELAY_PIPELINES_DIR')).toBeInTheDocument()
  })
})
