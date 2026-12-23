/**
 * 연결 지도 — **이 플랫폼의 첫 화면.** 어느 원천의 어느 API 가 어느 파이프라인을 거쳐 어느
 * Standard Platform 의 무슨 타입으로 가나, 그리고 그 너머 누가 그것을 가져가나.
 *
 * 서버가 정의에서 매번 계산한다(손으로 그린 그림이 없다). 대상에 못 닿으면 그 대상만 빨갛게
 * 그리고 나머지는 그대로 — 대상 하나가 꺼졌다고 지도 전체가 안 뜨면 원인을 볼 자리가 없다.
 *
 * 후속 수신처의 이름은 대상 SP 에서 토큰을 발급할 때 적은 것이다. 시스템 관리자는 그 칸을 눌러 지도에
 * 보일 표시 이름을 붙인다(`ConsumerNameDialog` — 대상 SP 의 토큰은 그대로).
 */

import { useMemo, useRef, useState } from 'react'
import { RadioTower, RefreshCw } from 'lucide-react'
import { useSearchParams } from 'react-router-dom'

import { isRenamable, relayApi } from '@/modules/relay/api'
import { ENDED } from '@/modules/relay/board'
import { ConsumerNameDialog } from '@/modules/relay/ConsumerNameDialog'
import { TYPES_FOLD_AT, foldOf, foldTypes } from '@/modules/relay/fold'
import {
  ATTENTION_FILTER,
  buildGraph,
  endedCount,
  isFiltered,
  nodesOfKind,
  statusOptions,
  typeOptions,
  visibleIds,
} from '@/modules/relay/graph'
import type { MapFilter } from '@/modules/relay/graph'
import { SUMMARY_AT, summaryGraph } from '@/modules/relay/summary'
import type { MapNode } from '@/modules/relay/api'
import { RelayFlow } from '@/modules/relay/RelayFlow'
import { useAuth } from '@/shared/auth/AuthContext'
import { isSystemAdmin } from '@/shared/auth/roles'
import { EmptyState } from '@/shared/components/EmptyState'
import { ErrorNotice } from '@/shared/components/ErrorNotice'
import { PageHeader } from '@/shared/components/PageHeader'
import { StatusBadge } from '@/shared/components/StatusBadge'
import { Alert, AlertDescription, AlertTitle } from '@/shared/components/ui/alert'
import { Button } from '@/shared/components/ui/button'
import { useResource } from '@/shared/hooks/useResource'
import { shownDateTime } from '@/shared/lib/datetime'

const SELECT = 'border-input bg-background h-8 rounded-md border px-2 text-sm'

/** 범례 — 선의 색 · 모양이 무엇을 말하나. 판정은 배지와 같은 표에서 온다. */
function Legend({ canRename, ended }: { canRename: boolean; ended: boolean }) {
  const line = (className: string, dashed = false) => (
    <svg width="28" height="8" aria-hidden className={className}>
      <line
        x1="0"
        y1="4"
        x2="28"
        y2="4"
        stroke="currentColor"
        strokeWidth="2"
        strokeDasharray={dashed ? '5 4' : undefined}
      />
    </svg>
  )
  return (
    <ul className="text-muted-foreground flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
      <li className="flex items-center gap-1">{line('text-muted-foreground/60')}정상</li>
      <li className="flex items-center gap-1">
        {line('text-amber-500 dark:text-amber-400', true)}적용 대기
      </li>
      <li className="flex items-center gap-1">
        {line('text-amber-500 dark:text-amber-400')}중단
      </li>
      <li className="flex items-center gap-1">{line('text-destructive')}실패 · 정의 오류</li>
      <li className="flex items-center gap-1">
        {line('text-muted-foreground/60', true)}초안(미사용, 정의 버전을 사용하기 전에는 실행되지 않음)
      </li>
      {ended && <li>사용 종료한 파이프라인은 상태 필터에서 '사용 종료'를 선택할 때만 표시</li>}
      <li className="flex items-center gap-1">
        {line('text-muted-foreground/40', true)}후속 수신처(이 플랫폼이 전송하지 않음)
      </li>
      <li>연결선 굵기 = 마지막 실행에서 해당 경로로 전송한 건수(타입 옆 숫자도 같음)</li>
      <li>타입이 {TYPES_FOLD_AT}개를 넘는 대상은 '타입 N개' 하나로 표시(클릭하면 각 타입 표시 · 숨김)</li>
      {canRename && (
        <li>후속 수신처를 클릭하면 표시 이름 변경(대상 SP의 토큰 이름은 그대로)</li>
      )}
      <li className="flex items-center gap-1">
        <StatusBadge kind="relay_reconcile" value="drift" />
        N건 = 마지막 대조에서 대상 SP와 기준 출력이 다른 객체 · 관계 수
      </li>
      <li className="flex items-center gap-1">
        <StatusBadge kind="relay_withheld" value="grown" />
        N건 = 마지막 실행에서 전송하지 않은 항목 수(마지막 적용 이후 증가한 경우만 표시)
      </li>
    </ul>
  )
}

type MapView = 'summary' | 'full'

/** 주소에서 타입을 펼친 대상(되풀이 가능) — `?types=<대상 id>&types=…`. */
const OPEN_TYPES = 'types'

/** 대상 상태를 조회한 시각 중 가장 오래된 것 — 지도에 보이는 연결 상태가 언제의 것인가. */
export function oldestCheck(nodes: MapNode[]): string | null {
  const times = nodes
    .filter((one) => one.kind === 'target')
    .map((one) => (one.detail as { checked_at?: string | null } | undefined)?.checked_at)
    .filter((one): one is string => Boolean(one))
    .sort()
  return times[0] ?? null
}

export default function RelayMapPage() {
  // [대상 다시 조회]는 다음 한 번만 대상을 지금 조회한다 — [새로 고침]은 저장값을 읽는다.
  const probeNext = useRef(false)
  const map = useResource(() => {
    const probe = probeNext.current
    probeNext.current = false
    return relayApi.map(probe)
  }, [])
  const [params, setParams] = useSearchParams()
  const { user } = useAuth()
  const canRename = isSystemAdmin(user)
  const [renaming, setRenaming] = useState<MapNode | null>(null)
  const filter: MapFilter = {
    system: params.get('system') ?? '',
    target: params.get('target') ?? '',
    status: params.get('status') ?? '',
    type: params.get('type') ?? '',
  }
  // 타입을 펼친 대상 — 주소에 남겨 새로 고침 · 뒤로 가기에도 그대로.
  const opened = params.getAll(OPEN_TYPES).join('\n')
  const graph = useMemo(() => (map.data ? buildGraph(map.data) : null), [map.data])
  const visible = useMemo(
    () => (graph ? visibleIds(graph, filter) : null),
    // 거르기는 주소의 글 넷이다 — 객체가 아니라 그 값이 바뀔 때만 다시 센다.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [graph, filter.system, filter.target, filter.status, filter.type],
  )

  const pick = (key: keyof MapFilter | 'view', value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    setParams(next, { replace: true })
  }

  const ended = graph ? endedCount(graph) : 0
  // 사용을 종료한 것은 고를 때만 그린다 — 수도 그렇게 센다(고르지 않으면 「사용 종료 N개 숨김」).
  const hidden = filter.status === ENDED ? 0 : ended
  const pipelines = graph ? nodesOfKind(graph, 'pipeline') : []
  const total = pipelines.length - hidden
  const shownPipelines = visible ? pipelines.filter((one) => visible.has(one.id)) : pipelines
  const viewParam = params.get('view')
  const view: MapView =
    viewParam === 'summary' || viewParam === 'full'
      ? viewParam
      : total > SUMMARY_AT
        ? 'summary'
        : 'full'
  const drawn = useMemo(() => {
    if (!graph) return null
    if (view === 'summary') return { graph: summaryGraph(graph, visible), visible: null }
    return foldTypes(graph, visible, new Set(opened ? opened.split('\n') : []))
  }, [graph, view, visible, opened])
  const checkedAt = map.data ? oldestCheck(map.data.nodes) : null
  // 펼치기 · 접기는 그림을 다시 맞추지 않는다 — 보던 자리에서 그 대상의 타입이 펴지고 접힌다.
  const flowKey = useMemo(() => {
    const kept = new URLSearchParams(params)
    kept.delete(OPEN_TYPES)
    return kept.toString()
  }, [params])

  /**
   * 원천 시스템 · 대상을 클릭하면 그 경로만 전체 보기로(초점 보기). 「타입 N개」 는 그 대상의
   * 타입을 펼치고 접는다. 후속 수신처는 표시 이름 변경 창을 연다(시스템 관리자).
   */
  const focus = (node: MapNode) => {
    if (node.kind === 'downstream') {
      if (canRename && isRenamable(node)) setRenaming(node)
      return
    }
    const fold = foldOf(node)
    if (node.kind === 'type' && fold) {
      const next = new URLSearchParams(params)
      const rest = next.getAll(OPEN_TYPES).filter((one) => one !== fold.target)
      next.delete(OPEN_TYPES)
      for (const one of rest) next.append(OPEN_TYPES, one)
      if (fold.fold === 'collapsed') next.append(OPEN_TYPES, fold.target)
      setParams(next, { replace: true })
      return
    }
    if (node.kind !== 'system' && node.kind !== 'target') return
    const next = new URLSearchParams(params)
    next.set(node.kind, node.id)
    next.set('view', 'full')
    setParams(next, { replace: true })
  }
  const probeTargets = () => {
    probeNext.current = true
    map.reload()
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title="연결 지도"
        description="원천 시스템의 API가 어느 파이프라인을 거쳐 어느 Standard Platform의 어떤 타입으로 전송되는지 표시합니다. 파이프라인을 클릭하면 상세 화면이, 원천 시스템이나 대상을 클릭하면 해당 경로만 표시됩니다. 타입이 많은 대상은 '타입 N개'를 클릭하면 각 타입이 표시됩니다. 대상 SP의 연결 상태는 5분마다 조회한 값입니다."
        actions={
          <>
            <Button size="sm" variant="outline" onClick={probeTargets} disabled={map.loading}>
              <RadioTower />
              대상 다시 조회
            </Button>
            <Button size="sm" variant="outline" onClick={map.reload} disabled={map.loading}>
              <RefreshCw className={map.loading ? 'animate-spin' : undefined} />
              새로 고침
            </Button>
          </>
        }
      />

      <ErrorNotice error={map.error} />

      {map.loading && !map.data && (
        <p className="text-muted-foreground text-sm">연결 지도를 불러오는 중…</p>
      )}

      {map.data && map.data.problems && map.data.problems.length > 0 && (
        <Alert className="border-amber-500/40 bg-amber-500/5">
          <AlertTitle>점검 항목 {map.data.problems.length}건</AlertTitle>
          <AlertDescription>
            <ul className="list-disc space-y-0.5 pl-4">
              {map.data.problems.map((one) => (
                <li key={one}>{one}</li>
              ))}
            </ul>
          </AlertDescription>
        </Alert>
      )}

      {graph && pipelines.length === 0 && (
        <EmptyState
          title="파이프라인 없음"
          hint={
            <>
              정의 파일(<span className="font-mono">relay-pipeline/1</span>)은 서버의 파이프라인
              폴더(<span className="font-mono">RELAY_PIPELINES_DIR</span>)에 둡니다. 폴더에 추가하고 [새로
              고침]을 클릭하면 지도에 표시됩니다. <span className="font-mono">*.example.json</span>은 예시
              파일이므로 제외됩니다. AI(MCP)가 작성한 정의 버전 초안도 '초안(미사용)'으로 표시됩니다.
            </>
          }
        />
      )}

      {graph && pipelines.length > 0 && (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex items-center gap-1" role="group" aria-label="보기">
              {(
                [
                  ['summary', '요약'],
                  ['full', '전체'],
                ] as const
              ).map(([value, label]) => (
                <Button
                  key={value}
                  size="sm"
                  variant={view === value ? 'secondary' : 'ghost'}
                  aria-pressed={view === value}
                  onClick={() => pick('view', value)}
                >
                  {label}
                </Button>
              ))}
            </div>
            <select
              aria-label="원천 시스템"
              className={SELECT}
              value={filter.system}
              onChange={(event) => pick('system', event.target.value)}
            >
              <option value="">원천 시스템 전체</option>
              {nodesOfKind(graph, 'system').map((one) => (
                <option key={one.id} value={one.id}>
                  {one.label}
                </option>
              ))}
            </select>
            <select
              aria-label="대상"
              className={SELECT}
              value={filter.target}
              onChange={(event) => pick('target', event.target.value)}
            >
              <option value="">대상 전체</option>
              {nodesOfKind(graph, 'target').map((one) => (
                <option key={one.id} value={one.id}>
                  {one.label}
                </option>
              ))}
            </select>
            <select
              aria-label="타입"
              className={SELECT}
              value={filter.type}
              onChange={(event) => pick('type', event.target.value)}
            >
              <option value="">타입 전체</option>
              {typeOptions(graph).map((one) => (
                <option key={one} value={one}>
                  {one}
                </option>
              ))}
            </select>
            <select
              aria-label="상태"
              className={SELECT}
              value={filter.status}
              onChange={(event) => pick('status', event.target.value)}
            >
              <option value="">상태 전체</option>
              <option value={ATTENTION_FILTER}>확인 필요만</option>
              {statusOptions(graph).map((one) => (
                <option key={one.value} value={one.value}>
                  {one.label}
                </option>
              ))}
            </select>
            {isFiltered(filter) && (
              <Button size="sm" variant="ghost" onClick={() => setParams({}, { replace: true })}>
                필터 해제
              </Button>
            )}
            <span className="text-muted-foreground ml-auto text-xs">
              파이프라인 {shownPipelines.length}
              {isFiltered(filter) ? ` / ${total}` : ''}
              {hidden > 0 && (
                <>
                  {' · '}
                  <button
                    type="button"
                    className="hover:text-foreground underline underline-offset-2"
                    title="클릭하면 사용을 종료한 파이프라인만 표시합니다."
                    onClick={() => pick('status', ENDED)}
                  >
                    사용 종료 {hidden}개 숨김
                  </button>
                </>
              )}
              {' · '}생성 시각{' '}
              {shownDateTime(map.data?.generated_at)}
              {checkedAt && ` · 대상 상태 조회 ${shownDateTime(checkedAt)}`}
            </span>
          </div>

          <Legend canRename={canRename} ended={ended > 0} />

          {total === 0 ? (
            <EmptyState
              title="사용 중인 파이프라인 없음"
              hint="모든 파이프라인의 사용을 종료했습니다. 상태 필터에서 '사용 종료'를 선택하면 표시됩니다."
            />
          ) : shownPipelines.length === 0 ? (
            <EmptyState
              title="필터 조건에 맞는 파이프라인 없음"
              hint="원천 시스템, 대상, 타입, 상태 중 하나를 '전체'로 변경하거나 [필터 해제]를 클릭하세요."
            />
          ) : (
            <div className="bg-muted/20 h-[70vh] min-h-[480px] overflow-hidden rounded-md border">
              {/* 거르기가 바뀌면 새로 맞춰 보인다 — 남은 것이 화면 한쪽 구석에 작게 남지 않게. */}
              <RelayFlow
                key={flowKey}
                graph={drawn?.graph ?? graph}
                visible={drawn ? drawn.visible : visible}
                onNodeClick={focus}
                canRename={canRename}
              />
            </div>
          )}
        </>
      )}

      <ConsumerNameDialog
        node={renaming}
        onClose={() => setRenaming(null)}
        onSaved={() => {
          setRenaming(null)
          map.reload()
        }}
      />
    </div>
  )
}
