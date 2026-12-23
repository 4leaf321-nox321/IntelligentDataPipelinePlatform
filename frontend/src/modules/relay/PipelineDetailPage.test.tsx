/**
 * 파이프라인 상세 — 칸 대응 표가 대상에 없는 칸을 빨갛게 말하고, 실행 · 적용 · 정의 판 · 레시피 판은
 * 시스템 관리자에게만 선다. 넣은 작업은 작업 화면으로 가는 링크를 남긴다. 초안은 돌지 않는다고 말하고
 * 실행 단추를 세우지 않는다. 초안 판은 버릴 수 있고, 새 파이프라인의 마지막 초안을 버리면 목록으로
 * 돌아간다. 자동 적용은 사실 목록 · 이력 · 켜기 확인 창이 말한다. 대조는 타입마다 건수와 본보기를
 * 보이고, 본보기가 잘렸으면 전체 보고서를 권한다. 보정 계획은 적용을 기다리는 계획이 있으면 막힌다.
 * 값의 출처는 대조 본보기의 식별자를 클릭해도, 직접 입력해도 조회하고, 못 찾으면 서버의 까닭을 보인다.
 * 받기 점검이 멈추면 까닭과 「확인 후 진행」(확인 창의 숫자), 늦으면 맨 위에 까닭, 실행 추이는 그림과
 * 실패 · 멈춤의 줄을 보인다. 보낸 것 걷어내기는 고른 식별자로 작업을 넣고, 걷어내고 멈추면 「지금
 * 실행」 대신 「다시 켜기」 가 선다.
 */

import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type {
  DefinitionTrial,
  DefinitionVersion,
  InboxOut,
  PipelineDetail,
  RecipeTrial,
  RecipeVersion,
  TrendOut,
  ValueTrace,
  Withheld,
} from '@/modules/relay/api'
import { fullReconcile, sampleReconcile, sampleRelations } from '@/modules/relay/fixtures'
import { ApiError } from '@/shared/api/client'
import { statusLabel } from '@/shared/components/StatusBadge'
import { shownDateTime } from '@/shared/lib/datetime'

const relayApi = vi.hoisted(() => ({
  pipeline: vi.fn(),
  // 실행 추이 — 따로 정하지 않은 시험에서는 기록이 없다.
  trend: vi.fn((): Promise<TrendOut> => Promise.resolve({ rows: [], total: 0 })),
  // 미해결 작업함 — 따로 정하지 않은 시험에서는 멈춘 실행이 없다.
  unresolved: vi.fn(
    (): Promise<InboxOut> =>
      Promise.resolve({
        run: '',
        at: '',
        note: '미해결로 멈춘 실행이 없습니다.',
        recipe_label: '',
        llm: false,
        references: [],
        splits: [],
        split_fields: [],
        problems: [],
      }),
  ),
  suggest: vi.fn(),
  draftAliases: vi.fn(),
  aliasCsv: vi.fn(),
  run: vi.fn(),
  apply: vi.fn(),
  retract: vi.fn(),
  resume: vi.fn(),
  reconcile: vi.fn(),
  reconcileReport: vi.fn(),
  trace: vi.fn(),
  recipes: vi.fn(),
  recipe: vi.fn(),
  testRecipe: vi.fn(),
  activateRecipe: vi.fn(),
  discardRecipe: vi.fn(),
  definitions: vi.fn(),
  definition: vi.fn(),
  definitionFile: vi.fn(),
  testDefinition: vi.fn(),
  activateDefinition: vi.fn(),
  endDefinition: vi.fn(),
  discardDefinition: vi.fn(),
}))
const auth = vi.hoisted(() => ({ admin: true }))
vi.mock('@/shared/auth/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u1', is_system_admin: auth.admin, memberships: [] } }),
}))
vi.mock('@/modules/relay/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/modules/relay/api')>()),
  relayApi,
}))

function detail(over: Partial<PipelineDetail> = {}): PipelineDetail {
  return {
    slug: 'plm-tasks',
    system: 'PLM',
    source: 'plm',
    adapter_kind: 'rest',
    endpoint: 'http://plm.local/tasks',
    endpoint_label: 'GET /tasks · plm.local',
    target_name: '자주검증 Datahub',
    target_server: 'http://hub',
    target_token_env: 'HUB_TOKEN',
    definition_path: '/etc/datarelay/pipelines/plm-tasks.json',
    recipe_path: '/etc/datarelay/pipelines/plm-tasks.recipe.json',
    recipe_label: '파일',
    schedule_label: '수동',
    auto_apply_label: '미사용',
    intake_label: '삭제 10건 · 미러의 5% 초과 · 빈 칸 3건 이상이면 멈춤',
    late: '',
    definition_label: '파일',
    draft: false,
    ended: false,
    overlaps: [],
    types: ['plm_task'],
    relations: ['belongs_to'],
    status: 'pending',
    status_label: '적용 대기',
    problems: [],
    lineage: [
      {
        target_type: 'plm_task',
        target_field: 'key',
        target_label: '',
        target_data_type: '',
        target_missing: false,
        columns: ['code'],
        source_paths: ['task.code'],
        transform: '대문자',
      },
      {
        target_type: 'plm_task',
        target_field: 'due',
        target_label: '마감일',
        target_data_type: 'date',
        target_missing: false,
        columns: ['due'],
        source_paths: ['task.dueDate'],
        transform: '날짜',
      },
      {
        target_type: 'plm_task',
        target_field: 'owner_dept',
        target_label: '',
        target_data_type: '',
        target_missing: true,
        columns: ['dept'],
        source_paths: ['task.owner.dept'],
        transform: '값 대응 3개',
      },
    ],
    state: {
      watermark: '2026-11-04T09:00:00Z',
      applied_at: '2026-11-03T09:00:00Z',
      pending: { job_id: 'plan-1', ok: true, summary: '새 3 · 고침 1', at: '2026-11-04T09:01:00Z' },
    },
    history: [
      {
        at: '2026-11-04T09:01:00Z',
        event: 'planned',
        job_id: 'plan-1',
        ok: true,
        counts: { objects: { plm_task: { created: 3, changed: 1, unchanged: 5, gone: 2 } } },
      },
    ],
    jobs: [
      {
        id: 'job-1',
        kind: 'relay_run',
        status: 'done',
        created_at: '2026-11-04T09:00:00Z',
        finished_at: '2026-11-04T09:01:00Z',
        summary: '계획을 올렸습니다',
        error: null,
        retry: 0,
        follow: 0,
      },
    ],
    target_schema_note: '',
    reconcile: null,
    reconcile_label: '수동',
    target_version: 'v0.4.100',
    target_deletes: false,
    retracted: 0,
    ...over,
  }
}

const VERSIONS: RecipeVersion[] = [
  { version: 2, status: 'draft', note: '마감일 칸 추가', client: 'mcp', created_at: '2026-11-04T10:00:00Z', activated_at: null },
  { version: 1, status: 'active', note: '처음', client: '화면', created_at: '2026-11-01T10:00:00Z', activated_at: '2026-11-01T11:00:00Z' },
]

const TRIAL: RecipeTrial = {
  version: 2,
  clean: true,
  problems: [],
  rows: { plm_task: 9 },
  unresolved_count: 0,
  unresolved: [],
  would_send: {
    objects: {
      plm_task: { created: 3, changed: 1, unchanged: 5, gone: 0 },
      plm_project: { created: 0, changed: 0, unchanged: 4, gone: 0 },
    },
    relations: {},
  },
  against: '지난번 적용된 출력',
  report: '타입 plm_task: 9행',
}

async function mount(entry = '/relay/pipelines/plm-tasks') {
  const { default: PipelineDetailPage } = await import('@/modules/relay/PipelineDetailPage')
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/relay/pipelines" element={<p>파이프라인 목록</p>} />
        <Route path="/relay/pipelines/:slug" element={<PipelineDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
  await screen.findByText('속성 매핑표')
}

describe('파이프라인 상세', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail())
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
  })

  it('칸 대응 표 — 대상 SP 정의에 없는 칸은 빨갛게, 식별자 줄은 따로 보인다', async () => {
    auth.admin = false
    await mount()

    expect(screen.getByText('task.dueDate')).toBeInTheDocument()
    expect(screen.getByText('마감일 · date')).toBeInTheDocument()
    expect(screen.getByText('식별자')).toBeInTheDocument()
    const missing = screen.getByText('owner_dept').closest('tr')!
    expect(missing).toHaveAttribute('data-missing', 'true')
    expect(within(missing).getByText('대상 SP 정의에 없는 속성')).toBeInTheDocument()
    expect(screen.getByText('대상 SP 정의에 없는 속성 1개')).toBeInTheDocument()

    // 비밀은 안 나온다 — 환경 변수 이름만.
    expect(screen.getByText('HUB_TOKEN')).toBeInTheDocument()
    // 이력의 건수 한 줄 · 작업 화면 링크 · 대상 SP 의 계획 링크.
    expect(screen.getByText('생성 3 · 변경 1 · 삭제 2')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '작업 화면' })).toHaveAttribute('href', '/jobs?job=job-1')
    expect(screen.getByRole('link', { name: /대상 SP에서 계획 확인/ })).toHaveAttribute(
      'href',
      'http://hub/jobs?job=plan-1',
    )
  })

  it('시스템 관리자가 아니면 실행 · 적용 · 레시피 판이 안 선다', async () => {
    auth.admin = false
    await mount()
    expect(screen.queryByRole('button', { name: /즉시 실행/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /적용/ })).not.toBeInTheDocument()
    expect(screen.queryByText('레시피 버전')).not.toBeInTheDocument()
    expect(relayApi.recipes).not.toHaveBeenCalled()
    expect(screen.queryByText('정의 버전')).not.toBeInTheDocument()
    expect(relayApi.definitions).not.toHaveBeenCalled()
  })

  it('지금 실행 — 덮기를 고르면 overwrite 로 넣고, 작업 화면 링크를 남기고, 다시 읽는다', async () => {
    relayApi.run.mockResolvedValue({ job_id: 'job-9', kind: 'relay_run' })
    await mount()

    await userEvent.click(screen.getByLabelText(/사람이 수정한 속성도 PLM 값으로 덮어쓰기\(overwrite\)/))
    await userEvent.click(screen.getByRole('button', { name: /즉시 실행/ }))

    await waitFor(() => expect(relayApi.run).toHaveBeenCalledWith('plm-tasks', 'overwrite'))
    expect(await screen.findByText('실행 작업을 등록했습니다')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '작업 화면에서 진행 상황 확인' })).toHaveAttribute(
      'href',
      '/jobs?job=job-9',
    )
    await waitFor(() => expect(relayApi.pipeline).toHaveBeenCalledTimes(2))
  })

  it('적용은 오류 없는 계획이 기다릴 때만 선다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({ state: { pending: { job_id: 'p', ok: false, summary: '오류 2', at: '' } } }),
    )
    await mount()
    expect(screen.getByRole('button', { name: /적용/ })).toBeDisabled()
    expect(screen.getByText(/현재 계획에 오류가 있어 적용할 수 없습니다/)).toBeInTheDocument()
  })

  it('나눠 보내는 계획 — 조각을 보이고, 뒤 조각에서 멈췄으면 적용이 그 조각부터 잇는다', async () => {
    const parts = ['sends/x/parts/001', 'sends/x/parts/002', 'sends/x/parts/003']
    relayApi.pipeline.mockResolvedValue(
      detail({
        state: { pending: { job_id: 'p2', ok: false, summary: '조각 2/3: 오류 1', at: '', parts, part: 1 } },
      }),
    )
    relayApi.apply.mockResolvedValue({ job_id: 'job-7', kind: 'relay_apply' })
    await mount()

    expect(screen.getByText('분할 번들 2/3')).toBeInTheDocument()
    expect(screen.getByText(/앞의 분할 번들 1개는 적용되었습니다/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /적용/ }))
    await waitFor(() => expect(relayApi.apply).toHaveBeenCalledWith('plm-tasks', 'p2'))
  })

  it('자동 적용 — 미사용이면 「미사용」 을 흐리게, 사용하면 기준을 적는다', async () => {
    auth.admin = false
    await mount()
    const off = screen.getByText('미사용')
    expect(off).toHaveClass('text-muted-foreground')
    expect(off.closest('div')).toHaveTextContent('자동 적용')
  })

  it('자동 적용 — 사용 중인 기준은 흐리지 않는다', async () => {
    auth.admin = false
    const label = '타이머 실행 · 사람 적용 3번 뒤 · 변경 500건 이하 · 삭제 없을 때만'
    relayApi.pipeline.mockResolvedValue(detail({ auto_apply_label: label }))
    await mount()
    const on = screen.getByText(label)
    expect(on).not.toHaveClass('text-muted-foreground')
    expect(on.closest('div')).toHaveTextContent('자동 적용')
  })

  it('이력 — 자동 적용은 사람의 적용과 갈리고, 안 한 까닭을 늘어놓는다', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(
      detail({
        history: [
          { at: '2026-11-05T09:00:00Z', event: 'applied', job_id: 'auto-1', by: 'auto' },
          {
            at: '2026-11-04T09:00:00Z',
            event: 'auto_skipped',
            job_id: 'plan-2',
            reasons: ['사람이 적용한 것이 1번 — 3번 뒤부터 자동입니다', '삭제 2건이 있습니다'],
          },
          { at: '2026-11-03T09:00:00Z', event: 'applied', job_id: 'hand-1' },
        ],
      }),
    )
    await mount()
    // 이력의 줄 — 까닭 목록(안쪽 ul)의 항목은 빼고 바깥 줄만.
    const list = screen.getByRole('heading', { name: '실행 이력' }).closest('section')!.querySelector('ul')!
    const items = Array.from(list.children) as HTMLElement[]
    expect(items).toHaveLength(3)
    expect(within(items[0]).getByText('자동 적용')).toBeInTheDocument()
    expect(within(items[1]).getByText('자동 적용 보류')).toBeInTheDocument()
    expect(within(items[1]).getByText('사람이 적용한 것이 1번 — 3번 뒤부터 자동입니다')).toBeInTheDocument()
    expect(within(items[1]).getByText('삭제 2건이 있습니다')).toBeInTheDocument()
    // 사람의 적용에는 `by` 가 없다 — 그냥 「적용」.
    expect(within(items[2]).getByText('적용')).toBeInTheDocument()
    expect(within(items[2]).queryByText('자동 적용')).not.toBeInTheDocument()
  })

  it('적용을 누르면 적용 작업을 넣는다', async () => {
    relayApi.apply.mockResolvedValue({ job_id: 'job-10', kind: 'relay_apply' })
    await mount()
    await userEvent.click(screen.getByRole('button', { name: /적용/ }))
    await waitFor(() => expect(relayApi.apply).toHaveBeenCalledWith('plm-tasks', 'plan-1'))
    expect(await screen.findByText('적용 작업을 등록했습니다')).toBeInTheDocument()
  })
})

describe('파이프라인 상세 · 레시피 판', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail())
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
  })

  it('판을 새것부터 늘어놓고, 지금 도는 것을 말한다', async () => {
    await mount()
    expect(await screen.findByText('버전 2')).toBeInTheDocument()
    expect(screen.getByText('버전 1')).toBeInTheDocument()
    expect(screen.getByText('마감일 칸 추가')).toBeInTheDocument()
    expect(screen.getByText('정의 파일의 레시피(사용 중인 버전 없음)')).toBeInTheDocument()
    // 켜진 판에는 「켜기」 가 없다.
    expect(screen.getByRole('button', { name: '버전 2 사용' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '버전 1 사용' })).not.toBeInTheDocument()
  })

  it('시험 — 사용하면 보낼 것은 움직이는 타입만 싣는다', async () => {
    relayApi.testRecipe.mockResolvedValue(TRIAL)
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '버전 2 테스트' }))

    await waitFor(() => expect(relayApi.testRecipe).toHaveBeenCalledWith('plm-tasks', 2))
    expect(await screen.findByText('레시피 버전 2 테스트')).toBeInTheDocument()
    expect(screen.getAllByText('통과').length).toBeGreaterThan(0)
    // 대조 칸도 같은 말(지난번 적용된 출력)을 쓴다 — 견준 것 한 줄에서 찾는다.
    expect(screen.getByText(/비교 기준: 지난번 적용된 출력/)).toBeInTheDocument()
    const sendTable = screen.getByText('사용 시 전송 예정').parentElement!
    expect(within(sendTable).getByText('plm_task')).toBeInTheDocument()
    expect(within(sendTable).queryByText('plm_project')).not.toBeInTheDocument()
    expect(screen.getByText('변환 보고서')).toBeInTheDocument()
  })

  it('사용 — 확인 창을 거쳐 켜고, 판 목록과 상세를 다시 읽는다', async () => {
    relayApi.testRecipe.mockResolvedValue(TRIAL)
    relayApi.activateRecipe.mockResolvedValue({ ...VERSIONS[0], status: 'active' })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '버전 2 사용' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('레시피 버전 2 사용')).toBeInTheDocument()
    // 이 화면에서 시험하지 않았으면 그렇다고 먼저 말한다.
    expect(within(dialog).getByText(/아직 이 화면에서 테스트하지 않았습니다/)).toBeInTheDocument()
    expect(relayApi.activateRecipe).not.toHaveBeenCalled()

    await userEvent.click(within(dialog).getByRole('button', { name: '사용' }))
    await waitFor(() => expect(relayApi.activateRecipe).toHaveBeenCalledWith('plm-tasks', 2))
    await waitFor(() => expect(relayApi.recipes).toHaveBeenCalledTimes(2))
    expect(relayApi.pipeline).toHaveBeenCalledTimes(2)
  })

  it('시험 — 바꾸지 못한 값은 막지 않고 「전송 보류 있음」, 사용 확인 창도 그렇게 말한다', async () => {
    relayApi.testRecipe.mockResolvedValue({ ...TRIAL, withheld: HELD_TRIAL })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '버전 2 테스트' }))
    expect((await screen.findAllByText('전송 보류 있음'))[0]).toHaveClass('bg-amber-500/10')
    const box = within(screen.getByTestId('trial-withheld'))
    expect(box.getByText(/사용 시 전송 보류 예정 7건/)).toBeInTheDocument()
    expect(box.getByText(/대상의 기존 값 5건은 유지합니다/)).toBeInTheDocument()
    expect(box.getByTestId('withheld-place')).toHaveTextContent('plm_task · due날짜로 변환할 수 없는 값75미정 (7건)')

    await userEvent.click(screen.getByRole('button', { name: '버전 2 사용' }))
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText(/전송 보류 7건이 발견되었습니다/)).toBeInTheDocument()
    expect(dialog.queryByText(/실행이 중단됩니다/)).not.toBeInTheDocument()
  })

  it('시험 — 변환이 멈추면 막힘이고, 사용하면 실행이 중단된다고 말한다', async () => {
    relayApi.testRecipe.mockResolvedValue({ version: 2, clean: false, problems: [], error: '열이 없습니다: DUE' })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '버전 2 테스트' }))
    expect(await screen.findByText('열이 없습니다: DUE')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: '버전 2 사용' }))
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText(/사용하면 다음 실행이 중단됩니다/)).toBeInTheDocument()
  })

  it('폐기 — 초안에만 서고, 확인 창을 거쳐 버리고 판 목록을 다시 읽는다', async () => {
    relayApi.discardRecipe.mockResolvedValue({ ...VERSIONS[0], status: 'discarded' })
    await mount()
    expect(await screen.findByRole('button', { name: '버전 2 폐기' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '버전 1 폐기' })).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: '버전 2 폐기' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('레시피 버전 2 폐기')).toBeInTheDocument()
    expect(
      within(dialog).getByText(/초안\(버전 2\)을 폐기합니다\. 복원할 수 없습니다\. 버전 번호는 다시 사용하지 않습니다\./),
    ).toBeInTheDocument()
    expect(relayApi.discardRecipe).not.toHaveBeenCalled()

    // 다시 읽으면 버린 판은 「버림」 으로 흐리게 남고, 시험 · 켜기 · 버리기가 없다.
    relayApi.recipes.mockResolvedValue([{ ...VERSIONS[0], status: 'discarded' }, VERSIONS[1]])
    await userEvent.click(within(dialog).getByRole('button', { name: '폐기' }))
    await waitFor(() => expect(relayApi.discardRecipe).toHaveBeenCalledWith('plm-tasks', 2))
    await waitFor(() => expect(relayApi.recipes).toHaveBeenCalledTimes(2))
    const row = (await screen.findByText('폐기')).closest('tr')!
    expect(row).toHaveClass('text-muted-foreground')
    expect(screen.queryByRole('button', { name: '버전 2 테스트' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '버전 2 사용' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '버전 2 폐기' })).not.toBeInTheDocument()
    expect(within(row).getByRole('button', { name: '버전 2 원문 조회' })).toBeInTheDocument()
    // 켜진 판이 그대로 돌므로 상세는 다시 읽지 않는다.
    expect(relayApi.pipeline).toHaveBeenCalledTimes(1)
  })

  it('폐기 — 서버가 거절하면 창을 닫지 않고 오류 코드를 보인다', async () => {
    relayApi.discardRecipe.mockRejectedValue(
      new ApiError(409, {
        error: { code: 'DRL-RELAY-0017', message: '초안만 폐기할 수 있습니다 — 레시피 판 2 은 active 입니다.' },
      }),
    )
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '버전 2 폐기' }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.click(within(dialog).getByRole('button', { name: '폐기' }))

    expect(await within(dialog).findByText(/초안만 폐기할 수 있습니다/)).toBeInTheDocument()
    expect(within(dialog).getByText('DRL-RELAY-0017')).toBeInTheDocument()
    expect(relayApi.recipes).toHaveBeenCalledTimes(1)
  })
})

/** 시험이 말하는 전송 보류 — 읽지 못한 날짜 일곱(대상에 값이 있던 것 다섯). */
const HELD_TRIAL: NonNullable<RecipeTrial['withheld']> = {
  count: 7,
  unread: 7,
  conflicts: 0,
  kept: 5,
  places: [
    {
      owner: 'plm_task',
      name: 'due',
      why: '날짜로 변환할 수 없는 값',
      rows: 7,
      kinds: 1,
      more: false,
      kept: 5,
      examples: [{ text: '미정', rows: 7 }],
    },
  ],
}

// 정의 판 번호는 레시피 판(2 · 1)과 겹치지 않게 — 「판 2」 가 두 표에 서면 어느 것인지 못 가린다.
const DEFINITIONS: DefinitionVersion[] = [
  {
    version: 4,
    status: 'draft',
    note: '쪽 넘기기 고침',
    client: 'mcp',
    created_at: '2026-11-04T12:00:00Z',
    activated_at: null,
    summary: 'rest GET /tasks → 자주검증 Datahub · source plm',
  },
  {
    version: 3,
    status: 'active',
    note: '처음 판',
    client: '화면',
    created_at: '2026-11-02T10:00:00Z',
    activated_at: '2026-11-02T11:00:00Z',
    summary: 'rest GET /tasks → 자주검증 Datahub · source plm',
  },
]

const DEFINITION_TRIAL: DefinitionTrial = {
  version: 4,
  problems: [],
  target: {
    server: 'http://hub',
    reachable: true,
    slug: 'datahub',
    version: '1.2',
    token: '정상',
    types_present: ['plm_task'],
    types_missing: ['plm_part'],
    managed_by: { plm_task: 'plm' },
    relations_present: [],
    relations_missing: ['plm_task_part'],
  },
  source: {
    ok: true,
    probe: 'GET http://plm.local/tasks → 200',
    rows: 9,
    deleted: 1,
    complete: true,
    watermark: '2026-11-04T09:00:00Z',
    columns: ['code', 'due', 'dept'],
    always_empty: ['dept'],
    sample: [
      { key: 'T-1', code: 't-1', due: '2026-11-10', dept: '' },
      { key: 'T-2', code: 't-2', due: '2026-11-11', dept: '' },
    ],
  },
  recipe: { ...TRIAL, used: '사용 중인 레시피 판 1' },
}

/** 깨끗한 시험 — 대상에 타입이 다 있다. */
const CLEAN_TRIAL: DefinitionTrial = {
  ...DEFINITION_TRIAL,
  target: {
    ...DEFINITION_TRIAL.target!,
    types_present: ['plm_task', 'plm_part'],
    types_missing: [],
    relations_missing: [],
  },
}

/** 원천이 커서 앞 50줄만 받은 시험 — 레시피 쪽에 「사용하면 보낼 것」 이 없다. */
const CAPPED_TRIAL: DefinitionTrial = {
  ...CLEAN_TRIAL,
  source: {
    ok: true,
    probe: 'GET http://plm.local/tasks → 200',
    rows: 50,
    deleted: 0,
    complete: false,
    capped: 50,
    watermark: null,
    columns: ['code', 'due'],
    always_empty: [],
    sample: [{ key: 'T-1', code: 't-1', due: '2026-11-10' }],
  },
  recipe: {
    clean: true,
    problems: [],
    rows: { plm_task: 50 },
    unresolved_count: 0,
    unresolved: [],
    against: '앞부분만 받아 「사용하면 보낼 것」 은 세지 않았습니다',
    report: '',
    used: '사용 중인 레시피 판 1',
  },
}

/** 판의 본문 — 켜기 확인 창이 자동 적용을 보려고 읽는다. 내용은 지어낸 것. */
const bodyOf = (extra: Record<string, unknown> = {}) => ({
  ...DEFINITIONS[0],
  body: { format: 'relay-pipeline/1', source: 'plm', ...extra },
})

/** 켜진 판이 없는 새 파이프라인 — 정의 판 초안만 있다. */
const DRAFT_DETAIL: Partial<PipelineDetail> = {
  status: 'draft',
  status_label: '초안(미사용)',
  draft: true,
  definition_label: '초안 4',
  definition_path: '<정의 판:plm-tasks>',
  state: {},
  history: [],
  jobs: [],
}

const panel = () => screen.getByRole('heading', { name: '정의 버전' }).closest('section')!

describe('파이프라인 상세 · 정의 판', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail())
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue(DEFINITIONS)
    relayApi.definition.mockResolvedValue(bodyOf())
  })

  it('판을 새것부터 늘어놓고, 지금 도는 것 · 요약을 말한다', async () => {
    await mount()
    expect(await screen.findByText('버전 4')).toBeInTheDocument()
    const section = within(panel())
    expect(section.getByText('버전 3')).toBeInTheDocument()
    expect(section.getByText('쪽 넘기기 고침')).toBeInTheDocument()
    expect(section.getAllByText('rest GET /tasks → 자주검증 Datahub · source plm')).toHaveLength(2)
    expect(section.getByText('정의 파일(사용 중인 버전 없음)')).toBeInTheDocument()
    // 켜진 판에는 「켜기」 가 없다.
    expect(section.getByRole('button', { name: '정의 버전 4 사용' })).toBeInTheDocument()
    expect(section.queryByRole('button', { name: '정의 버전 3 사용' })).not.toBeInTheDocument()
    // 시험에 쓸 레시피는 레시피 판 목록에서 고른다.
    const picker = section.getByLabelText('테스트에 사용할 레시피')
    expect(within(picker).getByRole('option', { name: '레시피 버전 2 · 초안' })).toBeInTheDocument()
  })

  it('시험 — 원천 · 대상 · 레시피를 차례로, 대상에 없는 타입은 빨갛게', async () => {
    relayApi.testDefinition.mockResolvedValue(DEFINITION_TRIAL)
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 테스트' }))

    await waitFor(() => expect(relayApi.testDefinition).toHaveBeenCalledWith('plm-tasks', 4, {}))
    expect(await screen.findByText('정의 버전 4 테스트')).toBeInTheDocument()
    const section = within(panel())
    // 대상에 없는 타입이 있으면 막힘.
    expect(section.getAllByText('실패').length).toBeGreaterThan(0)
    // 원천 — 받은 줄 · 열 · 늘 빈 열 · 보기 표.
    expect(section.getByText('수신 성공')).toBeInTheDocument()
    expect(section.getByText(/수신 행 9 · 삭제 표시 1/)).toBeInTheDocument()
    expect(section.getByText('code · due · dept')).toBeInTheDocument()
    expect(section.getByText(/모든 수신 행에서 값이 비어 있는 열 1개/)).toBeInTheDocument()
    expect(section.getByText('T-2')).toBeInTheDocument()
    // 대상 — 토큰 · 없는 타입(빨강) · 있는 타입.
    expect(section.getByText('연결됨')).toBeInTheDocument()
    expect(section.getByText('정상')).toBeInTheDocument()
    const missing = section.getByText(/대상 SP 정의에 없는 타입 1개/)
    expect(missing).toHaveClass('text-destructive')
    expect(within(missing).getByText('plm_part')).toBeInTheDocument()
    expect(section.getByText('plm_task(관리: plm)')).toBeInTheDocument()
    // 레시피의 관계가 쓰는 관계 종류도 대상에 없으면 빨갛게(타입 계획으로 생성한다).
    const kinds = section.getByText(/대상 SP 정의에 없는 관계 종류 1개/)
    expect(kinds).toHaveClass('text-destructive')
    expect(within(kinds).getByText('plm_task_part')).toBeInTheDocument()
    // 레시피 — 레시피 판 시험과 같은 그림, 무엇을 썼나가 제목이다.
    expect(section.getByText('레시피 — 사용 중인 레시피 판 1')).toBeInTheDocument()
    expect(section.getByText('사용 시 전송 예정')).toBeInTheDocument()
  })

  it('시험 — 레시피가 바꾸지 못한 값은 막지 않는다. 배지와 확인 창이 건수를 말한다', async () => {
    relayApi.testDefinition.mockResolvedValue({
      ...CLEAN_TRIAL,
      recipe: { ...TRIAL, used: '사용 중인 레시피 판 1', clean: false, withheld: HELD_TRIAL },
    })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 테스트' }))
    expect((await screen.findAllByText('전송 보류 있음')).length).toBeGreaterThan(0)
    await userEvent.click(screen.getByRole('button', { name: '정의 버전 4 사용' }))
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText(/테스트를 통과했습니다/)).toBeInTheDocument()
    expect(dialog.getByText(/전송 보류 7건이 있습니다/)).toBeInTheDocument()
  })

  it('시험에 쓸 레시피를 고르면 그 판으로 바꿔 본다', async () => {
    relayApi.testDefinition.mockResolvedValue(CLEAN_TRIAL)
    await mount()
    await userEvent.selectOptions(await screen.findByLabelText('테스트에 사용할 레시피'), '2')
    await userEvent.click(screen.getByRole('button', { name: '정의 버전 4 테스트' }))
    await waitFor(() =>
      expect(relayApi.testDefinition).toHaveBeenCalledWith('plm-tasks', 4, { recipe_version: 2 }),
    )
  })

  it('원천을 못 받으면 그 까닭을 말하고 막힘이다', async () => {
    relayApi.testDefinition.mockResolvedValue({
      version: 4,
      problems: [],
      target: { server: 'http://hub', reachable: false, error: '대상에 닿지 않습니다(응답 없음).' },
      source: { ok: false, error: '원천이 401 을 돌려주었습니다' },
    } satisfies DefinitionTrial)
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 테스트' }))

    const section = within(panel())
    expect(await section.findByText('원천이 401 을 돌려주었습니다')).toBeInTheDocument()
    expect(section.getByText('수신 실패')).toBeInTheDocument()
    expect(section.getByText('연결 불가')).toBeInTheDocument()
    expect(section.getByText('원천 수신에 실패해 레시피 변환을 테스트하지 않았습니다.')).toBeInTheDocument()
    expect(section.getAllByText('실패').length).toBeGreaterThan(0)
  })

  it('사용 — 확인 창이 시험 결과와 파일 대신 돈다는 것을 말하고, 판 목록과 상세를 다시 읽는다', async () => {
    relayApi.testDefinition.mockResolvedValue(CLEAN_TRIAL)
    relayApi.activateDefinition.mockResolvedValue({ ...DEFINITIONS[0], status: 'active' })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 테스트' }))
    await screen.findByText('정의 버전 4 테스트')
    await userEvent.click(screen.getByRole('button', { name: '정의 버전 4 사용' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('정의 버전 4 사용')).toBeInTheDocument()
    expect(within(dialog).getByText(/같은 slug의 정의 파일이 있으면 파일 대신 이 버전을 사용합니다/)).toBeInTheDocument()
    expect(within(dialog).getByText(/테스트를 통과했습니다\. 원천 9행을 변환했습니다\(레시피: 사용 중인 레시피 판 1\)/)).toBeInTheDocument()
    expect(relayApi.activateDefinition).not.toHaveBeenCalled()

    // 본문을 다 읽어야 누를 수 있다 — 자동 적용이 꺼진 판이라 그 말은 없다.
    const confirm = within(dialog).getByRole('button', { name: '사용' })
    await waitFor(() => expect(confirm).toBeEnabled())
    expect(relayApi.definition).toHaveBeenCalledWith('plm-tasks', 4)
    expect(within(dialog).queryByText(/자동 적용을 사용합니다/)).not.toBeInTheDocument()
    await userEvent.click(confirm)
    await waitFor(() => expect(relayApi.activateDefinition).toHaveBeenCalledWith('plm-tasks', 4))
    await waitFor(() => expect(relayApi.definitions).toHaveBeenCalledTimes(2))
    expect(relayApi.pipeline).toHaveBeenCalledTimes(2)
  })

  it('시험 — 원천이 커서 앞부분만 받았으면 그렇다고 말하고 「사용하면 보낼 것」 을 세지 않는다', async () => {
    relayApi.testDefinition.mockResolvedValue(CAPPED_TRIAL)
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 테스트' }))
    await screen.findByText('정의 버전 4 테스트')

    const section = within(panel())
    const note = section.getByText(/원천 데이터가 많아 처음 50행만 수신했습니다/)
    expect(note).toHaveClass('text-amber-700')
    expect(note).toHaveTextContent('일부만 비교하면 나머지가 모두 삭제로 집계되므로')
    // 상한 때문이지 쪽을 못 받은 것이 아니다 — 그 말은 안 낸다.
    expect(section.queryByText(/마지막 페이지까지 수신되지 않았습니다/)).not.toBeInTheDocument()
    // 보낼 것 표 대신 왜 안 셌나를 싣는다. 막는 것은 아니다.
    expect(section.getByText('레시피 — 사용 중인 레시피 판 1')).toBeInTheDocument()
    expect(section.queryByText('사용 시 전송 예정')).not.toBeInTheDocument()
    expect(section.getByText('앞부분만 받아 「사용하면 보낼 것」 은 세지 않았습니다.')).toBeInTheDocument()
    expect(section.getAllByText('통과').length).toBeGreaterThan(0)

    // 켜기 확인 창도 「사용하면 보낼 것: …」 대신 앞부분만 받았다고 말한다.
    await userEvent.click(screen.getByRole('button', { name: '정의 버전 4 사용' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/원천의 처음 50행을 변환했습니다\(레시피: 사용 중인 레시피 판 1\)/)).toBeInTheDocument()
    expect(
      within(dialog).getByText(/원천 데이터가 많아 일부만 수신했으므로 '사용 시 전송 예정'은 집계하지 않았습니다/),
    ).toBeInTheDocument()
    expect(within(dialog).queryByText(/사용 시 전송 예정:/)).not.toBeInTheDocument()
  })

  it('폐기 — 초안에만 서고, 확인 창을 거쳐 버리고 판 목록을 다시 읽는다', async () => {
    relayApi.discardDefinition.mockResolvedValue({ ...DEFINITIONS[0], status: 'discarded' })
    await mount()
    const section = within(panel())
    expect(await section.findByRole('button', { name: '정의 버전 4 폐기' })).toBeInTheDocument()
    expect(section.queryByRole('button', { name: '정의 버전 3 폐기' })).not.toBeInTheDocument()

    await userEvent.click(section.getByRole('button', { name: '정의 버전 4 폐기' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('정의 버전 4 폐기')).toBeInTheDocument()
    expect(within(dialog).getByText(/초안\(버전 4\)을 폐기합니다\. 복원할 수 없습니다/)).toBeInTheDocument()
    // 정의 파일이 도는 파이프라인 — 사라진다는 말은 없다.
    expect(within(dialog).queryByText(/마지막 초안입니다/)).not.toBeInTheDocument()

    await userEvent.click(within(dialog).getByRole('button', { name: '폐기' }))
    await waitFor(() => expect(relayApi.discardDefinition).toHaveBeenCalledWith('plm-tasks', 4))
    await waitFor(() => expect(relayApi.definitions).toHaveBeenCalledTimes(2))
    expect(relayApi.pipeline).toHaveBeenCalledTimes(1)
    expect(screen.queryByText('파이프라인 목록')).not.toBeInTheDocument()
  })

  it('폐기한 판은 「폐기」 로 흐리게 남고 본문만 볼 수 있다 — 시험에 쓸 레시피에서도 빠진다', async () => {
    expect(statusLabel('relay_definition', 'discarded')).toBe('폐기')
    expect(statusLabel('relay_recipe', 'discarded')).toBe('폐기')
    relayApi.definitions.mockResolvedValue([{ ...DEFINITIONS[0], status: 'discarded' }, DEFINITIONS[1]])
    relayApi.recipes.mockResolvedValue([{ ...VERSIONS[0], status: 'discarded' }, VERSIONS[1]])
    await mount()

    const section = within(panel())
    const row = (await section.findByText('버전 4')).closest('tr')!
    expect(within(row).getByText('폐기')).toBeInTheDocument()
    expect(row).toHaveClass('text-muted-foreground')
    expect(within(row).queryByRole('button', { name: '정의 버전 4 테스트' })).not.toBeInTheDocument()
    expect(within(row).queryByRole('button', { name: '정의 버전 4 사용' })).not.toBeInTheDocument()
    expect(within(row).queryByRole('button', { name: '정의 버전 4 폐기' })).not.toBeInTheDocument()
    expect(within(row).getByRole('button', { name: '정의 버전 4 원문 조회' })).toBeInTheDocument()
    const picker = section.getByLabelText('테스트에 사용할 레시피')
    expect(within(picker).queryByRole('option', { name: /레시피 버전 2/ })).not.toBeInTheDocument()
    expect(within(picker).getByRole('option', { name: '레시피 버전 1 · 사용 중' })).toBeInTheDocument()
  })

  it('폐기 — 새 파이프라인의 마지막 초안이면 사라진다고 말하고, 버린 뒤 목록으로 돌아간다', async () => {
    relayApi.pipeline.mockResolvedValue(detail(DRAFT_DETAIL))
    relayApi.definitions.mockResolvedValue([DEFINITIONS[0]])
    relayApi.discardDefinition.mockResolvedValue({ ...DEFINITIONS[0], status: 'discarded' })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 폐기' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/이 파이프라인의 마지막 초안입니다/)).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: '폐기' }))

    await waitFor(() => expect(relayApi.discardDefinition).toHaveBeenCalledWith('plm-tasks', 4))
    expect(await screen.findByText('파이프라인 목록')).toBeInTheDocument()
    // 404 가 될 상세는 다시 읽지 않는다.
    expect(relayApi.definitions).toHaveBeenCalledTimes(1)
    expect(relayApi.pipeline).toHaveBeenCalledTimes(1)
  })

  it('폐기 — 새 파이프라인이라도 초안이 남으면 판 목록과 상세를 다시 읽는다', async () => {
    relayApi.pipeline.mockResolvedValue(detail({ ...DRAFT_DETAIL, definition_label: '초안 5' }))
    relayApi.definitions.mockResolvedValue([{ ...DEFINITIONS[0], version: 5 }, DEFINITIONS[0]])
    relayApi.discardDefinition.mockResolvedValue({ ...DEFINITIONS[0], version: 5, status: 'discarded' })
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 5 폐기' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).queryByText(/마지막 초안입니다/)).not.toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: '폐기' }))

    await waitFor(() => expect(relayApi.discardDefinition).toHaveBeenCalledWith('plm-tasks', 5))
    await waitFor(() => expect(relayApi.definitions).toHaveBeenCalledTimes(2))
    expect(relayApi.pipeline).toHaveBeenCalledTimes(2)
    expect(screen.queryByText('파이프라인 목록')).not.toBeInTheDocument()
  })

  it('사용 — 본문에 자동 적용이 켜져 있으면 기준을 늘어놓고, 다 읽기 전에는 누르지 못한다', async () => {
    let answer: (value: unknown) => void = () => {}
    relayApi.definition.mockReturnValue(new Promise((resolve) => (answer = resolve)))
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 사용' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/자동 적용 사용 여부 확인 중/)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: '사용' })).toBeDisabled()

    answer(bodyOf({ auto_apply: { after_manual: 5, max_changes: 200 } }))
    expect(
      await within(dialog).findByText(
        '이 버전은 자동 적용을 사용합니다. 실행 주기에 따른 실행이 기준을 충족한 계획을 사람의 확인 없이 적용합니다.',
      ),
    ).toBeInTheDocument()
    // 적힌 것은 그대로, 빠진 칸(allow_gone)은 기본으로.
    expect(within(dialog).getByText('사람의 적용 5회 이후')).toBeInTheDocument()
    expect(within(dialog).getByText(/생성 \+ 변경 200건 이하/)).toBeInTheDocument()
    expect(within(dialog).getByText('삭제(사용 중지 · 관계 해제)가 없는 계획만 적용')).toBeInTheDocument()
    expect(
      within(dialog).getByText('auto_apply: {"after_manual":5,"max_changes":200}'),
    ).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: '사용' })).toBeEnabled()
  })

  it('사용 — auto_apply 가 true 면 기본 기준(사람 적용 3번 뒤 · 500건 이하 · 삭제 없을 때만)', async () => {
    relayApi.definition.mockResolvedValue(bodyOf({ auto_apply: true }))
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 사용' }))

    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText(/자동 적용을 사용합니다/)).toBeInTheDocument()
    expect(within(dialog).getByText('사람의 적용 3회 이후')).toBeInTheDocument()
    expect(within(dialog).getByText(/생성 \+ 변경 500건 이하/)).toBeInTheDocument()
    expect(within(dialog).getByText('삭제(사용 중지 · 관계 해제)가 없는 계획만 적용')).toBeInTheDocument()
    expect(
      within(dialog).getByText('전송 보류가 마지막 적용보다 100건 이하로 증가한 계획만 적용'),
    ).toBeInTheDocument()
    expect(within(dialog).getByText('auto_apply: true')).toBeInTheDocument()
  })

  it('사용 — max_changes 가 null 이면 건수 제한 없음(빠진 것의 기본 500과 다르다)', async () => {
    relayApi.definition.mockResolvedValue(
      bodyOf({ auto_apply: { after_manual: 2, max_changes: null, max_withheld: null } }),
    )
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 사용' }))

    const dialog = await screen.findByRole('dialog')
    expect(
      await within(dialog).findByText('대상의 미리 보기에 오류가 없으면 생성 + 변경 건수와 관계없이 적용'),
    ).toBeInTheDocument()
    expect(within(dialog).queryByText(/500건 이하/)).not.toBeInTheDocument()
    expect(within(dialog).getByText('전송 보류 건수와 관계없이 적용')).toBeInTheDocument()
    expect(within(dialog).getByText(/분할 번들 계획도 차례로 미리 보기 후 적용/)).toBeInTheDocument()
  })

  it('사용 — auto_apply 가 false 면 자동 적용을 말하지 않는다', async () => {
    relayApi.definition.mockResolvedValue(bodyOf({ auto_apply: false }))
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 사용' }))

    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(dialog).getByRole('button', { name: '사용' })).toBeEnabled())
    expect(within(dialog).queryByText(/자동 적용을 사용합니다/)).not.toBeInTheDocument()
  })

  it('사용 — 시험하지 않았으면 그렇다고 먼저 말한다', async () => {
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 4 사용' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/아직 이 화면에서 테스트하지 않았습니다/)).toBeInTheDocument()
  })

  it('초안 — 아직 안 돈다고 말하고, 실행 · 적용 단추가 없다', async () => {
    relayApi.pipeline.mockResolvedValue(detail(DRAFT_DETAIL))
    relayApi.definitions.mockResolvedValue([DEFINITIONS[0]])
    await mount()

    expect(
      screen.getByText('초안 파이프라인 — 정의 버전을 사용해야 실행됩니다'),
    ).toBeInTheDocument()
    expect(screen.getByText('초안(미사용)')).toBeInTheDocument()
    expect(screen.getByText('초안 4')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /즉시 실행/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /적용/ })).not.toBeInTheDocument()
    expect(screen.getByText(/초안은 실행되지 않습니다/)).toBeInTheDocument()
    // 켜는 길은 정의 판에 있다.
    expect(await screen.findByRole('button', { name: '정의 버전 4 사용' })).toBeInTheDocument()
    expect(within(panel()).getByText(/초안 4\(사용 중인 버전이 없어 실행되지 않음\)/)).toBeInTheDocument()
  })
})

describe('파이프라인 상세 · 사용 종료', () => {
  const ACTIVE = { definition_label: '버전 3' }
  const ENDED: Partial<PipelineDetail> = {
    status: 'ended',
    status_label: '사용 종료',
    ended: true,
    definition_label: '버전 3(사용 종료)',
    jobs: [],
  }

  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail(ACTIVE))
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue(DEFINITIONS)
    relayApi.definition.mockResolvedValue(bodyOf())
  })

  it('사용 중인 버전에만 서고, 무엇이 멈추고 무엇이 남는지 말한 뒤 종료하고 다시 읽는다', async () => {
    relayApi.endDefinition.mockResolvedValue({ ...DEFINITIONS[1], status: 'retired' })
    await mount()
    await screen.findByText('버전 4')
    expect(screen.queryByRole('button', { name: '정의 버전 4 사용 종료' })).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: '정의 버전 3 사용 종료' }))

    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText('정의 버전 3 사용 종료')).toBeInTheDocument()
    expect(dialog.getByText(/실행, 대조, 푸시 수신이 중단됩니다/)).toBeInTheDocument()
    expect(dialog.getByText(/대상에 전송한 데이터는 그대로 남습니다/)).toBeInTheDocument()
    // 적용을 기다리는 계획은 종료하면 여기서 적용할 수 없다.
    expect(dialog.getByText(/적용 대기 중인 계획이 있습니다/)).toBeInTheDocument()
    await userEvent.click(dialog.getByRole('button', { name: '사용 종료' }))

    await waitFor(() => expect(relayApi.endDefinition).toHaveBeenCalledWith('plm-tasks', 3))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(relayApi.definitions).toHaveBeenCalledTimes(2)
    expect(relayApi.pipeline).toHaveBeenCalledTimes(2)
  })

  it('작업이 도는 중이면 서버가 거절한다 — 창을 닫지 않고 까닭을 보인다', async () => {
    relayApi.pipeline.mockResolvedValue(detail({ ...ACTIVE, state: {} }))
    relayApi.endDefinition.mockRejectedValue(
      new ApiError(409, {
        error: { code: 'DRL-RELAY-0043', message: '작업이 끝난 후 사용을 종료하세요.' },
      }),
    )
    await mount()
    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 3 사용 종료' }))
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.queryByText(/적용 대기 중인 계획이 있습니다/)).not.toBeInTheDocument()
    await userEvent.click(dialog.getByRole('button', { name: '사용 종료' }))
    expect(await dialog.findByText(/작업이 끝난 후 사용을 종료하세요/)).toBeInTheDocument()
    expect(relayApi.pipeline).toHaveBeenCalledTimes(1)
  })

  it('종료한 것은 그렇다고 말하고, 실행 · 대조 · 미해결 처리함 대신 다시 사용하는 길만 둔다', async () => {
    relayApi.pipeline.mockResolvedValue(detail(ENDED))
    relayApi.definitions.mockResolvedValue([{ ...DEFINITIONS[1], status: 'retired' }])
    await mount()
    expect(
      screen.getByText('사용을 종료한 파이프라인 — 정의 버전을 다시 사용해야 실행됩니다'),
    ).toBeInTheDocument()
    expect(screen.queryByText(/초안 파이프라인/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /즉시 실행/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '대조' })).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '미해결 처리함' })).not.toBeInTheDocument()
    expect(relayApi.unresolved).not.toHaveBeenCalled()
    expect(within(panel()).getByText('버전 3(사용 종료, 실행되지 않음)')).toBeInTheDocument()

    await userEvent.click(await screen.findByRole('button', { name: '정의 버전 3 사용' }))
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText(/이 파이프라인은 사용을 종료한 상태입니다/)).toBeInTheDocument()
    expect(dialog.queryByText(/현재 사용 중인 정의/)).not.toBeInTheDocument()
  })

  it('타입 겹침 — 다른 파이프라인이 같은 타입을 채우면 맨 위에서 말한다', async () => {
    const said = 'plm_task 타입은 plm-tasks-old 파이프라인이 같은 대상에 이미 전송합니다.'
    relayApi.pipeline.mockResolvedValue(detail({ ...ACTIVE, overlaps: [said] }))
    await mount()
    expect(screen.getByText(/^타입 겹침 — 다른 파이프라인이/)).toBeInTheDocument()
    expect(screen.getByText(said)).toBeInTheDocument()
  })
})

describe('파이프라인 상세 · 대조', () => {
  /** 대조 칸 — 제목 「대조」 의 section. */
  const section = () => screen.getByRole('heading', { name: '대조' }).closest('section')!
  const NO_PENDING = { watermark: '2026-11-04T09:00:00Z', applied_run: 'runs/1', applied_at: '2026-11-03T09:00:00Z' }

  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail())
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
  })

  it('대조한 적이 없으면 그렇다고 말하고, 일정을 적는다', async () => {
    await mount()
    const box = within(section())
    expect(box.getByText('대조 이력 없음')).toBeInTheDocument()
    expect(box.getByText('수동')).toHaveClass('text-muted-foreground')
    expect(box.getByText(/\[대조\]를 클릭하면 대상 SP의 객체 · 관계를 조회해 기준 출력과 비교합니다/)).toBeInTheDocument()
    // 어긋남이 없으므로 보정 계획 단추는 서지 않는다.
    expect(box.getByRole('button', { name: '대조' })).toBeEnabled()
    expect(box.queryByRole('button', { name: /보정 계획 생성/ })).not.toBeInTheDocument()
  })

  it('타입마다 건수 · 본보기 — 잘린 본보기는 그렇다고 말하고 전체 보고서를 불러온다', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(
      detail({ reconcile: sampleReconcile(), reconcile_label: '7일마다 03:00' }),
    )
    relayApi.reconcileReport.mockResolvedValue(fullReconcile())
    await mount()
    const box = within(section())
    expect(box.getByText('7일마다 03:00')).not.toHaveClass('text-muted-foreground')
    expect(box.getByText(/대상 불일치 29건/)).toBeInTheDocument()
    expect(box.getByText('불일치')).toBeInTheDocument()

    // 건수 — 기준 객체 · 빠짐 · 안 씀 · 다름 · 대상에만 · 확인 못 한 참조.
    const task = within(screen.getByTestId('reconcile-type-plm_task'))
    const cells = screen.getByTestId('reconcile-type-plm_task').querySelectorAll('td')
    expect(Array.from(cells).slice(1, 7).map((one) => one.textContent)).toEqual(['30', '25', '1', '1', '1', '2'])
    expect(task.queryByText('(사람이 판단)')).not.toBeInTheDocument()
    // 관리하지 않는 타입의 「대상에만」 은 보정 계획에서 빠진다 — 사람이 판단.
    const project = within(screen.getByTestId('reconcile-type-plm_project'))
    expect(project.getByText('(사람이 판단)')).toBeInTheDocument()

    // 본보기 — 다름은 식별자 → 다른 칸.
    expect(screen.queryByText('T001')).not.toBeInTheDocument()
    await userEvent.click(box.getByRole('button', { name: 'plm_task 항목 표시' }))
    expect(screen.getByText('T001')).toBeInTheDocument()
    expect(screen.getByText('T020')).toBeInTheDocument()
    expect(screen.queryByText('T021')).not.toBeInTheDocument()
    expect(screen.getByText('(앞의 20건만 표시)')).toBeInTheDocument()
    expect(screen.getByText('T200').parentElement).toHaveTextContent('T200: label · due')
    await userEvent.click(box.getByRole('button', { name: 'plm_project 항목 표시' }))
    expect(screen.getByText(/보정 계획에 포함하지 않으며 사람이 판단합니다/)).toBeInTheDocument()

    // 전체 보고서 — 불러오면 잘린 본보기가 다 서고 단추는 사라진다.
    await userEvent.click(box.getByRole('button', { name: '전체 보고서 조회' }))
    await waitFor(() => expect(relayApi.reconcileReport).toHaveBeenCalledWith('plm-tasks'))
    expect(await screen.findByText('T025')).toBeInTheDocument()
    expect(screen.queryByText('(앞의 20건만 표시)')).not.toBeInTheDocument()
    expect(box.getByText('전체 보고서 표시 중')).toBeInTheDocument()
    expect(box.queryByRole('button', { name: '전체 보고서 조회' })).not.toBeInTheDocument()
  })

  it('대상 읽기 — 내보내기로 읽은 보고서', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile({ via: '내보내기' }) }))
    await mount()
    expect(within(section()).getByText('번들 내보내기(1회)')).toBeInTheDocument()
  })

  it('대상 읽기 — 목록으로 읽은 보고서(커서 · 이전 SP 의 offset)', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile({ via: '목록' }) }))
    await mount()
    expect(within(section()).getByText('목록 API(커서, 2,000개 단위)')).toBeInTheDocument()
  })

  it('대상 읽기 — 이전 SP 라 offset 으로 읽은 보고서', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile({ via: '목록(offset)' }) }))
    await mount()
    expect(within(section()).getByText('목록 API(offset, 페이지당 200개, 느림)')).toBeInTheDocument()
  })

  it('대상 읽기 — 코어로 읽은 보고서', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile({ via: '코어' }) }))
    await mount()
    expect(within(section()).getByText('코어 API(커서, 2,000개 단위)')).toBeInTheDocument()
  })

  it('시스템 관리자가 아니면 대조 · 보정 계획 단추가 안 선다', async () => {
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile(), state: NO_PENDING }))
    await mount()
    const box = within(section())
    expect(box.queryByRole('button', { name: '대조' })).not.toBeInTheDocument()
    expect(box.queryByRole('button', { name: /보정 계획 생성/ })).not.toBeInTheDocument()
    expect(box.getByText('[대조], [보정 계획 생성]은 시스템 관리자만 할 수 있습니다.')).toBeInTheDocument()
  })

  it('대조 — plan 없이 넣고, 작업 화면 링크를 남기고, 다시 읽는다', async () => {
    relayApi.reconcile.mockResolvedValue({ job_id: 'job-r1', kind: 'relay_reconcile' })
    await mount()
    await userEvent.click(within(section()).getByRole('button', { name: '대조' }))
    await waitFor(() => expect(relayApi.reconcile).toHaveBeenCalledWith('plm-tasks', false))
    expect(await screen.findByText('대조 작업을 등록했습니다')).toBeInTheDocument()
    expect(within(section()).getByRole('link', { name: '작업 화면에서 진행 상황 확인' })).toHaveAttribute(
      'href',
      '/jobs?job=job-r1',
    )
    await waitFor(() => expect(relayApi.pipeline).toHaveBeenCalledTimes(2))
  })

  it('보정 계획 — 적용을 기다리는 계획이 있으면 막고 까닭을 말한다', async () => {
    // 기본 상세는 원천의 계획(plan-1)이 적용을 기다린다.
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile() }))
    await mount()
    const box = within(section())
    expect(box.getByRole('button', { name: /보정 계획 생성/ })).toBeDisabled()
    expect(box.getByText(/적용 대기 중인 계획이 있어 보정 계획을 생성할 수 없습니다/)).toBeInTheDocument()
  })

  it('보정 계획 — 확인 창이 갈래마다 무엇을 하는지 말하고, plan 으로 넣는다', async () => {
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile(), state: NO_PENDING }))
    relayApi.reconcile.mockResolvedValue({ job_id: 'job-r2', kind: 'relay_reconcile' })
    await mount()
    const button = within(section()).getByRole('button', { name: /보정 계획 생성/ })
    expect(button).toBeEnabled()
    await userEvent.click(button)

    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText('보정 계획 생성')).toBeInTheDocument()
    expect(dialog.getByText(/대상 SP의 검토함에 미리 보기로 등록합니다/)).toBeInTheDocument()
    expect(dialog.getByText('누락 25건: 기준 출력대로 다시 추가')).toBeInTheDocument()
    expect(dialog.getByText("사용 중지 1건: 다시 '사용'으로 표시")).toBeInTheDocument()
    expect(dialog.getByText('값 불일치 1건: 기준 출력 값으로 수정')).toBeInTheDocument()
    expect(dialog.getByText('대상에만 존재 1건: 사용 중지(이 원천이 관리하는 타입)')).toBeInTheDocument()
    expect(
      dialog.getByText('대상에만 존재 1건: 포함하지 않음(이 원천이 관리하지 않는 타입, 사람이 판단)'),
    ).toBeInTheDocument()
    expect(relayApi.reconcile).not.toHaveBeenCalled()

    await userEvent.click(dialog.getByRole('button', { name: '생성' }))
    await waitFor(() => expect(relayApi.reconcile).toHaveBeenCalledWith('plm-tasks', true))
    expect(await screen.findByText('보정 계획 작업을 등록했습니다')).toBeInTheDocument()
    await waitFor(() => expect(relayApi.pipeline).toHaveBeenCalledTimes(2))
  })

  it('보정 계획 — 관리하지 않는 타입의 「대상에만」 뿐이면 실을 것이 없다고 말한다', async () => {
    const report = sampleReconcile({ drift: 1 })
    delete (report.types as Record<string, unknown>).plm_task
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: report, state: NO_PENDING }))
    await mount()
    const box = within(section())
    expect(box.getByRole('button', { name: /보정 계획 생성/ })).toBeDisabled()
    expect(box.getByText(/보정 계획에 포함할 항목이 없습니다\. 사람이 판단합니다/)).toBeInTheDocument()
  })

  it('관계 — 출발 타입마다 건수 · 본보기, 관리하지 않는 종류의 「대상에만」 은 사람이 판단', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({ reconcile: sampleReconcile({ relations: sampleRelations() }), state: NO_PENDING }),
    )
    await mount()
    const box = within(section())
    // 건수 — 기준 관계 · 누락 · 값 불일치 · 대상에만 존재 · 비교하지 못한 관계 종류.
    const row = screen.getByTestId('reconcile-relation-plm_task')
    const cells = Array.from(row.querySelectorAll('td')).map((one) => one.textContent)
    expect(cells.slice(1, 6)).toEqual(['12', '1', '1', '3(사람이 판단)', 'plm_owned_by'])

    // 본보기 — 선은 「출발 -관계-> 도착 (기간)」, 값 불일치는 다른 칸까지.
    expect(screen.queryByText('T001 -plm_belongs_to-> P001')).not.toBeInTheDocument()
    await userEvent.click(box.getByRole('button', { name: 'plm_task 관계 표시' }))
    expect(screen.getByText('T001 -plm_belongs_to-> P001')).toBeInTheDocument()
    expect(screen.getByText('T002 -plm_belongs_to-> P001 (2026-03-01~): evidence_note')).toBeInTheDocument()
    expect(screen.getByText(/이 중 1건은 이 원천이 관리하지 않는 관계 종류의 관계이므로/)).toBeInTheDocument()

    // 확인 창 — 관계도 갈래마다 무엇을 하는지 말한다.
    await userEvent.click(box.getByRole('button', { name: /보정 계획 생성/ }))
    const dialog = within(await screen.findByRole('dialog'))
    expect(dialog.getByText('관계 누락 1건: 기준 출력대로 다시 연결')).toBeInTheDocument()
    expect(dialog.getByText('관계 값 불일치 1건: 기준 출력 값으로 수정')).toBeInTheDocument()
    expect(
      dialog.getByText('대상에만 있는 관계 2건: 그 기간의 관계를 끊음(이 원천이 관리하는 관계 종류)'),
    ).toBeInTheDocument()
    expect(
      dialog.getByText('대상에만 있는 관계 1건: 포함하지 않음(이 원천이 관리하지 않는 관계 종류, 사람이 판단)'),
    ).toBeInTheDocument()
  })

  it('관계 — 관계만 어긋나도 보정 계획을 올리고, 잘린 관계 본보기도 전체 보고서를 권한다', async () => {
    const relations = sampleRelations()
    relations.plm_task.counts = { missing: 25, changed: 1, extra: 3 }
    const report = sampleReconcile({ drift: 30, relations })
    delete (report.types as Record<string, unknown>).plm_task // 남은 객체 불일치는 사람이 판단할 것뿐
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: report, state: NO_PENDING }))
    await mount()
    const box = within(section())
    expect(box.getByRole('button', { name: /보정 계획 생성/ })).toBeEnabled()
    expect(box.getByRole('button', { name: '전체 보고서 조회' })).toBeInTheDocument()
  })

  it('관계 — 관계도 사람이 판단할 「대상에만」 뿐이면 실을 것이 없다', async () => {
    const judged = sampleRelations()
    judged.plm_task = { ...judged.plm_task, missing: [], changed: {}, counts: { missing: 0, changed: 0, extra: 3 }, cut: 0 }
    const nothing = sampleReconcile({ drift: 4, relations: judged })
    delete (nothing.types as Record<string, unknown>).plm_task
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: nothing, state: NO_PENDING }))
    await mount()
    const box = within(section())
    expect(box.getByRole('button', { name: /보정 계획 생성/ })).toBeDisabled()
    expect(box.getByText(/관리하지 않는 타입 · 관계 종류의 '대상에만 존재' 항목뿐이라/)).toBeInTheDocument()
  })

  it('보정 계획 — 대조하지 못한 것이 있으면 막고, 그 까닭을 늘어놓는다', async () => {
    const report = sampleReconcile({ problems: ['대상에 타입이 없습니다: plm_task'] })
    report.types.plm_task.absent = true
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: report, state: NO_PENDING }))
    await mount()
    const box = within(section())
    expect(box.getByText('대조 실패')).toBeInTheDocument()
    expect(box.getByText('대상에 타입이 없습니다: plm_task')).toBeInTheDocument()
    expect(box.getByText('대상에 없는 타입')).toBeInTheDocument()
    expect(box.getByRole('button', { name: /보정 계획 생성/ })).toBeDisabled()
    expect(box.getByText(/마지막 대조가 완료되지 않아 보정 계획을 생성할 수 없습니다/)).toBeInTheDocument()
  })

  it('이력 · 작업 · 대기 계획 — 대조는 「대조」, 대조가 올린 계획은 「보정 계획」', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({
        reconcile: sampleReconcile(),
        state: {
          ...NO_PENDING,
          pending: { job_id: 'fix-1', ok: true, summary: '고침 2', at: '2026-11-05T03:10:00Z', origin: 'reconcile' },
        },
        history: [
          {
            at: '2026-11-05T03:10:00Z',
            event: 'planned',
            origin: 'reconcile',
            job_id: 'fix-1',
            ok: true,
            counts: { objects: { plm_task: { created: 1, changed: 1, unchanged: 0, gone: 0 } } },
          },
          { at: '2026-11-05T03:05:00Z', event: 'reconciled', drift: 2, summary: '대상과 어긋남 2건(빠짐 1 · 다름 1) — 기준 객체 9건.' },
          { at: '2026-10-29T03:00:00Z', event: 'reconciled', drift: 0, summary: '대상과 같습니다(객체 9건).' },
          { at: '2026-10-28T09:00:00Z', event: 'planned', job_id: 'plan-0', ok: true },
        ],
        jobs: [
          {
            id: 'job-r2',
            kind: 'relay_reconcile',
            status: 'done',
            created_at: '2026-11-05T03:10:00Z',
            finished_at: '2026-11-05T03:10:10Z',
            summary: '[planned] 대상과 어긋남 2건 보정 계획: 고침 2',
            error: null,
            retry: 0,
            follow: 0,
          },
          {
            id: 'job-r1',
            kind: 'relay_reconcile',
            status: 'done',
            created_at: '2026-11-05T03:05:00Z',
            finished_at: '2026-11-05T03:05:10Z',
            summary: '[drift] 대상과 어긋남 2건(빠짐 1 · 다름 1) — 기준 객체 9건.',
            error: null,
            retry: 0,
            follow: 0,
          },
        ],
      }),
    )
    await mount()

    const list = screen.getByRole('heading', { name: '실행 이력' }).closest('section')!.querySelector('ul')!
    const items = Array.from(list.children) as HTMLElement[]
    expect(within(items[0]).getByText('보정 계획')).toBeInTheDocument()
    expect(within(items[0]).getByText('생성 1 · 변경 1 · 삭제 0')).toBeInTheDocument()
    expect(within(items[1]).getByText('대조')).toBeInTheDocument()
    expect(within(items[1]).getByText('불일치')).toHaveClass('bg-amber-500/10')
    expect(within(items[1]).getByText('대상과 어긋남 2건(빠짐 1 · 다름 1) — 기준 객체 9건.')).toBeInTheDocument()
    expect(within(items[2]).getByText('일치')).toHaveClass('bg-muted')
    expect(within(items[3]).getByText('계획 생성')).toBeInTheDocument()

    const jobs = screen.getByRole('heading', { name: '최근 작업' }).closest('section')!
    const rows = within(jobs).getAllByRole('row').slice(1)
    expect(within(rows[0]).getByText('대조 · 보정 계획')).toBeInTheDocument()
    expect(within(rows[1]).getByText('대조')).toBeInTheDocument()

    // 대기 계획이 보정 계획이면 그렇게 적고, 보정 계획을 또 올리지 않는다.
    expect(screen.getByText('적용 대기 계획').closest('div')).toHaveTextContent('보정 계획')
    expect(within(section()).getByRole('button', { name: /보정 계획 생성/ })).toBeDisabled()
    expect(within(section()).getByText(/보정 계획이 이미 적용 대기 중입니다/)).toBeInTheDocument()
  })

  it('초안에는 대조 단추가 없다', async () => {
    relayApi.pipeline.mockResolvedValue(detail({ draft: true, status: 'draft', definition_label: '초안 4' }))
    relayApi.definitions.mockResolvedValue([])
    await mount()
    const box = within(section())
    expect(box.queryByRole('button', { name: '대조' })).not.toBeInTheDocument()
    expect(box.getByText(/초안은 실행되지 않으므로 비교할 기준 출력이 없습니다/)).toBeInTheDocument()
  })
})

describe('파이프라인 상세 · 값의 출처', () => {
  const area = () => screen.getByRole('heading', { name: '값의 출처' }).closest('section')!
  const TRACE: ValueTrace = {
    type_slug: 'plm_task',
    key: 'T200',
    label: '알파 1차 개발',
    found: true,
    run: 'runs/20261105T010000000000Z',
    applied_at: '2026-11-05T01:00:00Z',
    basis: '기준 실행의 원천 표',
    recipe_basis: '기준 실행의 레시피',
    note: '2행에서 모음',
    fields: [
      { name: 'key', rule: '열 TASK_CODE', columns: ['TASK_CODE'], value: 'T200', kept: '', seen: [{ value: 'T200', rows: [2, 3] }] },
      { name: 'label', rule: '열 TASK_NAME', columns: ['TASK_NAME'], value: '알파 1차 개발', kept: '', seen: [{ value: '알파 1차 개발', rows: [2, 3] }] },
      { name: 'due', rule: '열 DUE · 날짜로', columns: ['DUE'], value: '2026-08-01', kept: '', seen: [{ value: '2026.8.1', rows: [2, 3] }] },
    ],
    rows: [
      { row: 2, values: { TASK_CODE: 'T200', TASK_NAME: '알파 1차 개발', DUE: '2026.8.1' } },
      { row: 3, values: { TASK_CODE: 'T200', TASK_NAME: '알파 1차 개발', DUE: '2026.8.1' } },
    ],
    rows_total: 2,
    rows_hidden: false,
    relations: [{ relation: 'plm_task_of', direction: 'in', other: 'M-0001' }],
    reconcile: { state: 'changed', at: '2026-11-06T03:00:00Z', fields: ['label', 'due'], stale: false },
    problems: [],
  }

  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail({ reconcile: sampleReconcile() }))
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
    relayApi.trace.mockResolvedValue(TRACE)
  })

  it('대조 본보기의 식별자를 클릭하면 그 값의 출처를 조회한다 — 다른 칸 · 규칙 · 원천 값 · 관계', async () => {
    await mount()
    await userEvent.click(screen.getByRole('button', { name: 'plm_task 항목 표시' }))
    await userEvent.click(screen.getByRole('button', { name: 'plm_task T200 출처 조회' }))
    await waitFor(() => expect(relayApi.trace).toHaveBeenCalledWith('plm-tasks', 'plm_task', 'T200'))

    const box = within(await screen.findByTestId('value-trace-result'))
    expect(within(area()).getByLabelText('식별자')).toHaveValue('T200')
    expect(box.getByText(/값 불일치 속성: label · due/)).toBeInTheDocument()
    const due = within(box.getByTestId('trace-field-due'))
    expect(due.getByText('값 불일치')).toBeInTheDocument()
    expect(due.getByText('열 DUE · 날짜로')).toBeInTheDocument()
    expect(due.getByText('2026.8.1')).toBeInTheDocument() // 원천의 원래 값 — 규칙이 날짜로 바꿨다
    expect(within(box.getByTestId('trace-field-key')).queryByText('값 불일치')).not.toBeInTheDocument()
    expect(box.getByText(/기준 실행의 원천 표 · 2행 · 변환기: 2행에서 모음/)).toBeInTheDocument()
    expect(box.getByText('M-0001')).toBeInTheDocument()
    expect(box.queryByText(/현재 기준 출력을 적용하기 전의 대조입니다/)).not.toBeInTheDocument()
  })

  it('변환하지 못해 보내지 않은 속성은 기준 값이 대상에 둔 것이라고 말한다', async () => {
    const kept = '날짜로 변환할 수 없는 값'
    relayApi.trace.mockResolvedValue({
      ...TRACE,
      fields: TRACE.fields.map((one) => (one.name === 'due' ? { ...one, kept } : one)),
    })
    await mount('/relay/pipelines/plm-tasks?trace_type=plm_task&trace_key=T200')
    const box = within(await screen.findByTestId('value-trace-result'))
    expect(box.getByTestId('trace-field-due')).toHaveTextContent(
      `2026-08-01전송 보류: ${kept}. 대상의 기존 값을 유지합니다.`,
    )
    expect(box.getByTestId('trace-field-label')).not.toHaveTextContent('전송 보류')
  })

  it('주소의 trace_type · trace_key 로 바로 그 값의 출처를 조회한다 — SP 이력의 「원천에서 추적」', async () => {
    await mount('/relay/pipelines/plm-tasks?trace_type=plm_task&trace_key=T200')
    await waitFor(() => expect(relayApi.trace).toHaveBeenCalledWith('plm-tasks', 'plm_task', 'T200'))
    expect(within(area()).getByLabelText('식별자')).toHaveValue('T200')
    expect(await screen.findByTestId('value-trace-result')).toBeInTheDocument()
  })

  it('지금 기준보다 앞선 대조는 그렇다고 말한다', async () => {
    relayApi.trace.mockResolvedValue({ ...TRACE, reconcile: { ...TRACE.reconcile!, state: 'same', fields: [], stale: true } })
    await mount()
    const box = within(area())
    await userEvent.type(box.getByLabelText('식별자'), 'T200')
    await userEvent.click(box.getByRole('button', { name: '출처 조회' }))
    expect(await box.findByText(/현재 기준 출력을 적용하기 전의 대조입니다/)).toBeInTheDocument()
    expect(box.getByText('일치')).toBeInTheDocument()
  })

  it('원천 행을 서버가 뺐으면(관리자 아님) 그렇다고 말한다', async () => {
    const plain = TRACE.fields.map((one) => ({ ...one, seen: [] }))
    relayApi.trace.mockResolvedValue({ ...TRACE, rows: [], fields: plain, rows_hidden: true })
    await mount()
    const box = within(area())
    await userEvent.type(box.getByLabelText('식별자'), 'T200')
    await userEvent.click(box.getByRole('button', { name: '출처 조회' }))
    expect(await box.findByText(/원천 행과 원래 값은 시스템 관리자만 조회 가능/)).toBeInTheDocument()
    expect(within(box.getByTestId('trace-field-due')).getByText('관리자 전용')).toBeInTheDocument()
    expect(box.queryByText('2026.8.1')).not.toBeInTheDocument()
  })

  it('직접 입력해 조회하고, 못 찾으면 서버의 까닭을 보인다', async () => {
    relayApi.trace.mockRejectedValue(
      new ApiError(404, {
        error: {
          code: 'DRL-RELAY-0019',
          message: 'plm_task 의 T999 를 기준 출력에서도 원천 표에서도 찾지 못했습니다.',
          request_id: 'r1',
        },
      }),
    )
    await mount()
    const box = within(area())
    expect(box.getByRole('button', { name: '출처 조회' })).toBeDisabled() // 식별자 없이는 묻지 않는다
    await userEvent.type(box.getByLabelText('식별자'), 'T999')
    await userEvent.click(box.getByRole('button', { name: '출처 조회' }))
    await waitFor(() => expect(relayApi.trace).toHaveBeenCalledWith('plm-tasks', 'plm_task', 'T999'))
    expect(await box.findByText(/찾지 못했습니다/)).toBeInTheDocument()
    expect(screen.queryByTestId('value-trace-result')).not.toBeInTheDocument()
  })
})

describe('받기 점검 · 늦음 · 실행 추이', () => {
  const HELD = {
    at: '2026-11-07T01:00:00Z',
    reasons: ['대량 삭제 — 미러 1,000건 중 800건(80.0%)이 이번 받기로 삭제됩니다.'],
    findings: {
      before: 1000,
      deleted: 800,
      received: 200,
      blanks: [{ column: 'KIND', lost: 5, filled: 1000 }],
    },
  }

  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
  })

  it('받기 점검이 멈추면 까닭을 보이고, 확인 창이 숫자를 적은 뒤 accept 로 실행한다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'blocked',
        state: { ...detail().state, held: HELD },
        history: [{ at: HELD.at, event: 'held', reasons: HELD.reasons }],
      }),
    )
    relayApi.run.mockResolvedValue({ job_id: 'job-7', kind: 'relay_run' })
    await mount()

    expect(screen.getByText(/수신 검증으로 중단되었습니다/)).toBeInTheDocument()
    expect(screen.getAllByText(HELD.reasons[0]).length).toBeGreaterThan(0)
    expect(screen.getByText('수신 검증 중단')).toBeInTheDocument() // 이력의 이름

    await userEvent.click(screen.getByRole('button', { name: /확인 후 진행/ }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('800건')).toBeInTheDocument()
    expect(within(dialog).getByText('5건')).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: '확인 후 진행' }))

    await waitFor(() => expect(relayApi.run).toHaveBeenCalledWith('plm-tasks', 'keep', true))
    expect(await screen.findByText('확인 후 진행 작업을 등록했습니다')).toBeInTheDocument()
  })

  it('멈춘 것이 없으면 「확인 후 진행」 이 없다 — 받기 점검의 기준은 사실 목록에', async () => {
    relayApi.pipeline.mockResolvedValue(detail())
    await mount()
    expect(screen.queryByRole('button', { name: /확인 후 진행/ })).not.toBeInTheDocument()
    expect(screen.getByText(/빈 칸 3건 이상이면 멈춤/)).toBeInTheDocument()
  })

  it('늦으면 맨 위에 까닭을 말한다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'late',
        status_label: '늦음',
        late: '실행 작업이 5시간째 끝나지 않았습니다 — 작업 워커가 멈췄거나 원천 · 대상이 응답하지 않습니다.',
      }),
    )
    await mount()
    expect(screen.getByText(/실행 지연/)).toBeInTheDocument()
    expect(screen.getByText(/5시간째 끝나지 않았습니다/)).toBeInTheDocument()
    expect(screen.getAllByText(statusLabel('relay_pipeline', 'late')).length).toBeGreaterThan(0)
  })

  it('실행 추이 — 몇 번 중 실패 · 멈춤을 세고 그 줄을 보인다', async () => {
    relayApi.pipeline.mockResolvedValue(detail())
    relayApi.trend.mockResolvedValue({
      total: 3,
      rows: [
        {
          at: '2026-11-05T01:00:00Z',
          status: 'planned',
          seconds: 30,
          received: 1000,
          mirror: 1000,
          plan: { created: 1000, changed: 0, gone: 0 },
          held: false,
        },
        {
          at: '2026-11-06T01:00:00Z',
          status: 'blocked',
          seconds: 12,
          received: 200,
          mirror: 1000,
          held: true,
        },
        { at: '2026-11-07T01:00:00Z', status: 'failed', seconds: 3, stage: '받기', held: false },
      ],
    })
    await mount()
    expect(await screen.findByText(/최근 3회 · 실패 1 · 중단 1\(수신 검증 1\)/)).toBeInTheDocument()
    expect(screen.getByText('받기 단계')).toBeInTheDocument()
    expect(screen.getAllByText('수신 검증 중단').length).toBeGreaterThan(0)
    expect(relayApi.trend).toHaveBeenCalledWith('plm-tasks')
  })
})

describe('미해결 작업함', () => {
  const INBOX: InboxOut = {
    run: 'runs/20261107T010000000000Z',
    at: '2026-11-07T01:00:00Z',
    note: '',
    recipe_label: '레시피 판 1',
    llm: true,
    problems: [],
    references: [
      {
        target: 't_site',
        text: '서울시험소',
        places: ['plm_task.site', '관계 at.dst'],
        columns: ['SITE'],
        rows: 2,
        more: false,
        sample_rows: [3, 4],
        in_dictionary: null,
        candidates: [
          { key: 'S-SEOUL', label: '서울 시험소', score: 1, why: '이름 — 띄어쓰기만 다름', by: '규칙' },
          { key: 'S-SUWON', label: '수원 시험소', score: 0.5, why: '이름 — 비슷한 글자', by: '규칙' },
        ],
      },
    ],
    splits: [
      { what: "plm_task 'T1' 의 칸 label", question: '같은 식별자인데 행마다 값이 다릅니다', options: ['가', '나'], rows: 2 },
    ],
    split_fields: [],
  }

  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail())
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
    relayApi.unresolved.mockResolvedValue({ ...INBOX, run: '', note: '미해결로 멈춘 실행이 없습니다.', references: [], splits: [] })
  })

  it('후보를 선택해 레시피 초안으로 저장하고, 레시피 판 목록을 새로 읽는다', async () => {
    relayApi.unresolved.mockResolvedValue(INBOX)
    relayApi.draftAliases.mockResolvedValue({ version: 3, problems: [] })
    await mount()

    const row = await screen.findByTestId('inbox-reference')
    expect(within(row).getByText('서울시험소')).toBeInTheDocument()
    expect(within(row).getByText(/2행/)).toBeInTheDocument()
    const save = screen.getByRole('button', { name: /레시피 초안 저장\(0개\)/ })
    expect(save).toBeDisabled()

    await userEvent.click(within(row).getByRole('button', { name: /S-SEOUL/ }))
    expect(within(row).getByLabelText('서울시험소 대상 키')).toHaveValue('S-SEOUL')
    const recipesBefore = relayApi.recipes.mock.calls.length
    await userEvent.click(screen.getByRole('button', { name: /레시피 초안 저장\(1개\)/ }))

    await waitFor(() =>
      expect(relayApi.draftAliases).toHaveBeenCalledWith(
        'plm-tasks',
        [{ target: 't_site', text: '서울시험소', key: 'S-SEOUL' }],
        [],
      ),
    )
    expect(await screen.findByText('레시피 버전 3 초안을 저장했습니다')).toBeInTheDocument()
    await waitFor(() => expect(relayApi.recipes.mock.calls.length).toBeGreaterThan(recipesBefore))
    // 값 갈림은 고를 키가 없다 — 무엇을 수정할지만.
    expect(screen.getByText(/값 충돌 1건 — 레시피/)).toBeInTheDocument()
    expect(screen.getByText(/'가', '나'/)).toBeInTheDocument()
  })

  it('GLM 제안은 설정했을 때만 — 고른 키를 채우고 까닭을 보인다', async () => {
    relayApi.unresolved.mockResolvedValue(INBOX)
    relayApi.suggest.mockResolvedValue({
      key: 'S-SEOUL',
      label: '서울 시험소',
      confidence: 0.95,
      reason: '이름이 같습니다',
      note: '',
    })
    await mount()
    const row = await screen.findByTestId('inbox-reference')
    await userEvent.click(within(row).getByRole('button', { name: '서울시험소 GLM 제안' }))
    await waitFor(() =>
      expect(relayApi.suggest).toHaveBeenCalledWith('plm-tasks', 't_site', '서울시험소', 'SITE'),
    )
    expect(await within(row).findByText(/GLM 제안: S-SEOUL 서울 시험소 \(신뢰도 0.95\)/)).toBeInTheDocument()
    expect(within(row).getByLabelText('서울시험소 대상 키')).toHaveValue('S-SEOUL')
  })

  it('값이 갈리는 칸을 모으는 칸으로 — 대응과 함께 한 초안에, 다시 누르면 취소', async () => {
    relayApi.unresolved.mockResolvedValue({
      ...INBOX,
      references: [],
      split_fields: [
        { type_slug: 'plm_task', field: 'label', entities: 3 },
        { type_slug: 'plm_task', field: 'owner', entities: 1 },
      ],
    })
    relayApi.draftAliases.mockResolvedValue({ version: 4, problems: [] })
    await mount()
    const rows = await screen.findAllByTestId('inbox-split-field')
    expect(rows).toHaveLength(2)
    expect(within(rows[0]).getByText('객체 3개에서 충돌')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /레시피 초안 저장\(0개\)/ })).toBeDisabled()

    await userEvent.click(within(rows[0]).getByRole('button', { name: 'plm_task.label 문자열 결합' }))
    const separator = within(rows[0]).getByLabelText('plm_task.label 구분자')
    await userEvent.clear(separator)
    await userEvent.type(separator, ' / ')
    const collect = within(rows[1]).getByRole('button', { name: 'plm_task.owner 목록' })
    await userEvent.click(collect)
    await userEvent.click(collect) // 다시 누르면 취소
    await userEvent.click(collect)
    expect(collect).toHaveAttribute('aria-pressed', 'true')
    await userEvent.click(screen.getByRole('button', { name: /레시피 초안 저장\(2개\)/ }))
    await waitFor(() =>
      expect(relayApi.draftAliases).toHaveBeenCalledWith(
        'plm-tasks',
        [],
        [
          { type_slug: 'plm_task', field: 'label', mode: 'join', separator: ' / ' },
          { type_slug: 'plm_task', field: 'owner', mode: 'collect', separator: '; ' },
        ],
      ),
    )
    expect(await screen.findByText('레시피 버전 4 초안을 저장했습니다')).toBeInTheDocument()
  })

  it('멈춘 실행이 없으면 까닭과 별칭 요청 목록 다운로드만', async () => {
    relayApi.aliasCsv.mockResolvedValue(undefined)
    await mount()
    expect(await screen.findByText('미해결로 멈춘 실행이 없습니다.')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /별칭 요청 목록 다운로드/ }))
    expect(relayApi.aliasCsv).toHaveBeenCalledWith('plm-tasks')
  })

  it('관리자가 아니면 작업함을 읽지 않는다', async () => {
    auth.admin = false
    await mount()
    expect(screen.queryByText('미해결 처리함')).not.toBeInTheDocument()
    expect(relayApi.unresolved).not.toHaveBeenCalled()
  })
})

describe('보낸 것 걷어내기', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
  })

  it('적용을 기다리는 계획이 있으면 막힌다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({ state: { ...detail().state, applied_run: 'runs/20261103T090000000000Z' } }),
    )
    await mount()
    expect(screen.getByRole('button', { name: /전송 데이터 회수/ })).toBeDisabled()
  })

  it('대상에 넣은 것이 없으면 걷어내기 단추가 없다', async () => {
    relayApi.pipeline.mockResolvedValue(detail())
    await mount()
    expect(screen.queryByRole('button', { name: /전송 데이터 회수/ })).not.toBeInTheDocument()
  })

  it('식별자를 줄 · 쉼표로 받아 그 타입의 것만 보낸다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'ok',
        state: { ...detail().state, applied_run: 'runs/20261104T090000000000Z', pending: null },
      }),
    )
    relayApi.retract.mockResolvedValue({ job_id: 'job-9', kind: 'relay_retract' })
    await mount()
    await userEvent.click(screen.getByRole('button', { name: /전송 데이터 회수/ }))
    const dialog = await screen.findByRole('dialog')
    const send = within(dialog).getByRole('button', { name: '회수 계획 생성' })
    expect(send).toBeDisabled() // 아직 고른 것이 없다
    await userEvent.type(within(dialog).getByLabelText('회수할 식별자'), 'T-1, T-2{enter}T-1')
    expect(within(dialog).getByText('2개')).toBeInTheDocument()
    await userEvent.click(send)
    await waitFor(() =>
      expect(relayApi.retract).toHaveBeenCalledWith('plm-tasks', { keys: { plm_task: ['T-1', 'T-2'] } }),
    )
    expect(await screen.findByText('전송 데이터 회수 작업을 등록했습니다')).toBeInTheDocument()
  })

  it('걷어내고 멈추면 「지금 실행」 대신 「다시 켜기」 — 확인 창이 대기 중인 계획을 거둔다고 말한다', async () => {
    const stopped = {
      at: '2026-11-04T10:00:00Z',
      by: '관리자 (MCP)',
      why: 'retract',
      scope: '식별자 2개(plm_task 2)',
    }
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'pending',
        state: {
          ...detail().state,
          stopped,
          pending: { job_id: 'plan-9', ok: true, summary: '사용 중지 2', at: stopped.at, origin: 'retract' },
        },
        history: [
          { at: stopped.at, event: 'planned', origin: 'retract', ok: true, scope: stopped.scope, by: stopped.by },
        ],
      }),
    )
    relayApi.resume.mockResolvedValue({ message: '다시 켰습니다 — 다음 실행부터 돕니다.' })
    await mount()
    expect(screen.getByRole('button', { name: /즉시 실행/ })).toBeDisabled()
    expect(screen.getByText(/전송 데이터를 회수하고 파이프라인을 중지했습니다\. 회수 대상: 식별자 2개/)).toBeInTheDocument()
    expect(screen.getAllByText('회수 계획').length).toBeGreaterThan(0) // 대기 계획 · 이력의 이름
    await userEvent.click(screen.getByRole('button', { name: /재개/ }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/해당 계획을 취소합니다/)).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: '재개' }))
    await waitFor(() => expect(relayApi.resume).toHaveBeenCalledWith('plm-tasks'))
    expect(await screen.findByText(/다시 켰습니다/)).toBeInTheDocument()
  })

  it('상태 배지의 이름', () => {
    expect(statusLabel('relay_pipeline', 'stopped')).toBe('회수 후 중지')
  })

  it('대상이 지우기를 받으면 지우기와 「앞서 걷어낸 것」 을 고를 수 있다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'ok',
        target_version: 'v0.4.101',
        target_deletes: true,
        retracted: 3,
        state: { ...detail().state, applied_run: 'runs/20261104T090000000000Z', pending: null },
      }),
    )
    relayApi.retract.mockResolvedValue({ job_id: 'job-10', kind: 'relay_retract' })
    await mount()
    await userEvent.click(screen.getByRole('button', { name: /전송 데이터 회수/ }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.click(within(dialog).getByLabelText(/^삭제/))
    await userEvent.type(within(dialog).getByLabelText('회수할 식별자'), 'T-1')
    await userEvent.click(within(dialog).getByRole('button', { name: '회수 계획 생성' }))
    await waitFor(() =>
      expect(relayApi.retract).toHaveBeenCalledWith('plm-tasks', { action: 'delete', keys: { plm_task: ['T-1'] } }),
    )
  })

  it('앞서 걷어낸 것은 지우기로만 — 옛 SP 면 지우기를 막고 판을 말한다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'ok',
        target_deletes: true,
        target_version: 'v0.4.101',
        retracted: 2,
        state: { ...detail().state, applied_run: 'runs/20261104T090000000000Z', pending: null },
      }),
    )
    relayApi.retract.mockResolvedValue({ job_id: 'job-11', kind: 'relay_retract' })
    await mount()
    await userEvent.click(screen.getByRole('button', { name: /전송 데이터 회수/ }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.click(within(dialog).getByLabelText(/이전에 사용 중지로 회수한 객체 삭제/))
    expect(within(dialog).getByLabelText(/^사용 중지/)).toBeDisabled()
    await userEvent.click(within(dialog).getByRole('button', { name: '회수 계획 생성' }))
    await waitFor(() =>
      expect(relayApi.retract).toHaveBeenCalledWith('plm-tasks', { previous: true, action: 'delete' }),
    )
  })

  it('옛 SP 면 지우기를 고를 수 없고 판을 말한다', async () => {
    relayApi.pipeline.mockResolvedValue(
      detail({ status: 'ok', state: { ...detail().state, applied_run: 'runs/x', pending: null }, retracted: 4 }),
    )
    await mount()
    await userEvent.click(screen.getByRole('button', { name: /전송 데이터 회수/ }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByLabelText(/^삭제/)).toBeDisabled()
    expect(within(dialog).getByText(/SP 0\.4\.101 이상 지원\(현재 대상 v0\.4\.100\)/)).toBeInTheDocument()
    expect(within(dialog).queryByLabelText(/이전에 사용 중지로 회수한 객체/)).not.toBeInTheDocument()
  })
})

describe('전송 보류 · 자동 재시도', () => {
  const HELD: Withheld = {
    at: '2026-12-23T01:00:00Z',
    run: 'runs/20261223T010000000000Z',
    count: 45,
    before: 3,
    unread: 41,
    conflicts: 1,
    refused: 3,
    kept: 40,
    awaiting: 0,
    follows: false,
    examples_hidden: false,
    places: [
      {
        owner: 'plm_task',
        name: 'kind',
        why: '값 매핑에 없는 값',
        rows: 41,
        kinds: 7,
        more: false,
        kept: 40,
        examples: [{ text: '새 코드', rows: 30 }],
      },
      { owner: '관계 plm_task_of', name: 'dst', why: '값 충돌', rows: 1, kinds: 0, more: false, kept: 0, examples: [] },
    ],
    refusals: [
      {
        owner: 'plm_task',
        gone: false,
        rows: 3,
        examples: [{ key: 'T-9', why: '이름이 비어 있습니다' }],
      },
    ],
  }
  const box = () => within(screen.getByRole('heading', { name: /^전송 보류/ }).closest('section')!)

  beforeEach(() => {
    vi.clearAllMocks()
    auth.admin = true
    relayApi.pipeline.mockResolvedValue(detail({ withheld: HELD }))
    relayApi.recipes.mockResolvedValue(VERSIONS)
    relayApi.definitions.mockResolvedValue([])
  })

  it('보내지 않은 것을 속성 · 사유마다, 대상이 거부한 행은 대상의 응답과 함께 늘어놓는다', async () => {
    await mount()
    expect(screen.getByRole('heading', { name: '전송 보류 45건(마지막 적용 이후 42건 증가)' })).toBeInTheDocument()
    expect(box().getByText(/변환하지 못한 값 41건 · 값 충돌 1건/)).toHaveTextContent('(대상 값 유지 40건)')
    const [kind, edge] = box().getAllByTestId('withheld-place')
    expect(kind).toHaveTextContent('plm_task · kind값 매핑에 없는 값4140새 코드 (30건)외 6개 값')
    expect(edge).toHaveTextContent('관계 plm_task_of · 도착값 충돌1——')
    expect(box().getByTestId('withheld-refusal')).toHaveTextContent('plm_task생성 · 변경3T-9 이름이 비어 있습니다외 2건')
    expect(box().getByText(/레시피 버전에서 값 매핑/)).toBeInTheDocument()
  })

  it('관리자가 아니면 원천의 예시 값 자리에 그렇다고 말한다', async () => {
    auth.admin = false
    const places = HELD.places!.map((one) => ({ ...one, examples: [] }))
    relayApi.pipeline.mockResolvedValue(detail({ withheld: { ...HELD, places, examples_hidden: true } }))
    await mount()
    expect(box().getAllByText('관리자 전용')).toHaveLength(2)
    expect(box().queryByText(/레시피 버전에서 값 매핑/)).not.toBeInTheDocument()
  })

  it('대상에 없는 객체를 기다리는 것은 언제 다시 보내는지 말한다 — 실행 주기가 없으면 사람이 돌린다', async () => {
    relayApi.pipeline.mockResolvedValue(detail({ withheld: { ...HELD, awaiting: 1200, follows: true } }))
    await mount()
    expect(screen.getByTestId('withheld-awaiting')).toHaveTextContent(
      '이 중 1,200건은 대상에 없는 객체를 참조합니다. 그 객체를 전송하는 파이프라인의 계획이 적용되면 이 파이프라인을 자동으로 한 번 더 실행합니다(후속 실행).',
    )
    cleanup()
    relayApi.pipeline.mockResolvedValue(detail({ withheld: { ...HELD, awaiting: 2, follows: false } }))
    await mount()
    expect(screen.getByTestId('withheld-awaiting')).toHaveTextContent('적용한 후 이 파이프라인을 다시 실행하세요.')
  })

  it('보류한 것이 없으면 아무 말도 하지 않는다', async () => {
    relayApi.pipeline.mockResolvedValue(detail({ withheld: null }))
    await mount()
    expect(screen.queryByRole('heading', { name: /^전송 보류/ })).not.toBeInTheDocument()
  })

  it('이력은 실행의 전송 보류 건수를, 작업은 몇 번째 재시도인지 적고 다음 재시도 시각을 말한다', async () => {
    const at = '2026-12-23T01:50:00Z'
    relayApi.pipeline.mockResolvedValue(
      detail({
        status: 'failed',
        retry: { number: 2, of: 3, at },
        history: [
          { at: '2026-12-23T01:00:00Z', event: 'planned', job_id: 'p-1', ok: true, withheld: 45 },
          { at: '2026-12-22T01:00:00Z', event: 'applied', job_id: 'p-0', refused: 2 },
        ],
        jobs: [
          {
            id: 'job-9',
            kind: 'relay_run',
            status: 'failed',
            created_at: '2026-12-23T01:10:00Z',
            finished_at: '2026-12-23T01:20:00Z',
            summary: '',
            error: '원천에 연결할 수 없습니다',
            retry: 1,
            follow: 0,
          },
        ],
      }),
    )
    await mount()
    expect(screen.getByText('전송 보류 45건')).toBeInTheDocument()
    expect(screen.getByText('대상이 거부한 행 2건 제외')).toBeInTheDocument()
    expect(screen.getByText('실행 · 자동 재시도 1')).toBeInTheDocument()
    expect(screen.getByText('자동 재시도').closest('div')).toHaveTextContent(
      `${shownDateTime(at)} 예정(2/3회)`,
    )
  })

  it('기준 출력을 버리거나 줄인 것도 이력에 이름과 까닭으로 남는다', async () => {
    const at = '2026-12-23T01:00:00Z'
    relayApi.pipeline.mockResolvedValue(
      detail({
        history: [
          { at, event: 'released', reasons: ['mes_lot 타입은 mes-new 파이프라인이 전송하는 타입입니다.'] },
          { at, event: 'target_changed', reasons: ['파이프라인의 대상이 변경되었습니다(가 → 나).'] },
          { at, event: 'seen_applied' },
          { at, event: 'discarded', job_id: 'p-7' },
        ],
      }),
    )
    await mount()
    const list = screen.getByRole('heading', { name: '실행 이력' }).closest('section')!.querySelector('ul')!
    const rows = Array.from(list.children).map((one) => one.textContent ?? '')
    expect(rows[0]).toMatch(/기준 출력 제외.*mes-new 파이프라인이 전송하는/)
    expect(rows[1]).toMatch(/대상 변경.*변경되었습니다/)
    expect(rows[2]).toMatch(/적용 확인/)
    expect(rows[3]).toMatch(/대기 계획 취소/)
  })

  it('다른 파이프라인의 적용 뒤에 다시 돈 작업은 후속 실행이라고 적는다', async () => {
    const job = detail().jobs[0]
    relayApi.pipeline.mockResolvedValue(
      detail({
        schedule_label: '매주 월·금 01:00',
        jobs: [
          { ...job, id: 'job-3', follow: 2, retry: 1 },
          { ...job, id: 'job-2', follow: 1 },
        ],
      }),
    )
    await mount()
    expect(screen.getByText('실행 · 후속 실행 1')).toBeInTheDocument()
    expect(screen.getByText('실행 · 후속 실행 2 · 자동 재시도 1')).toBeInTheDocument()
    expect(screen.getByText('실행 주기').closest('div')).toHaveTextContent('매주 월·금 01:00')
  })

  it('담당자 — 누가 알림을 받는지 상세에 선다. 바꾸는 단추는 시스템 관리자에게만', async () => {
    const owner = { id: 'u7', name: '김담당', department: '시험팀', active: true, admin: false }
    relayApi.pipeline.mockResolvedValue(detail({ owners: [owner] }))
    await mount()
    const fact = () => screen.getByText('담당자').closest('div')
    expect(fact()).toHaveTextContent('김담당시험팀(시스템 관리자에게도 함께 알림)')
    expect(screen.getByRole('button', { name: '담당자 변경' })).toBeInTheDocument()

    cleanup()
    auth.admin = false
    relayApi.pipeline.mockResolvedValue(detail())
    await mount()
    expect(fact()).toHaveTextContent('미지정(시스템 관리자 전원에게 알림)')
    expect(screen.queryByRole('button', { name: '담당자 변경' })).not.toBeInTheDocument()
  })
})

