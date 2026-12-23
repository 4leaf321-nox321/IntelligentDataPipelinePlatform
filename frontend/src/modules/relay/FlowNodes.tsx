/**
 * 흐름도의 마디 — 이름 · 작은 글 · 상태. **색은 `StatusBadge` 의 판정을 따른다**(`statusTone`).
 *
 * 파이프라인 마디는 통째로 눌러 상세로 간다. 적용을 기다리면 「계획 보기」 가 대상 SP 의 작업
 * 화면을 새 탭으로 연다 — 계획은 거기서 읽고 거기서(또는 상세의 「적용」 으로) 넣는다. 초안(미사용)은
 * 점선 테두리다 — 상세의 「정의 판」 에서 켜기 전까지 안 돈다.
 *
 * 마지막 대조에서 대상과 어긋났으면 이름 곁에 「어긋남 N건」 을 단다(`DriftBadge`) — 테두리는 실행의
 * 상태 그대로다(대조는 흐름을 멈추지 않는다). 대조 시각은 풍선 도움말이 말한다. 어긋나지 않았고 전송 보류가 마지막
 * 적용 이후 늘었으면 그 자리에 「전송 보류 N건」 을 단다(`WithheldBadge`) — 둘을 나란히 두면 이름이 밀려난다.
 *
 * 타입은 이름 한 줄과 마지막 실행에서 보낸 건수만 싣는 작은 칸이다(대상 이름은 선이 말한다). 타입이 많은
 * 대상은 「타입 N개」 하나로 접혀 있고 누르면 펼친다(`fold.ts` — 화면의 말은 「타입 표시 · 타입 숨김」).
 *
 * 후속 수신처는 시스템 관리자에게만 눌린다 — 대상 SP 의 토큰 이름 대신 보일 표시 이름을 붙인다
 * (`ConsumerNameDialog`). 붙인 것이면 작은 글이 원래 토큰 이름을 말한다.
 */

import { Handle, Position } from '@xyflow/react'
import type { Node, NodeProps } from '@xyflow/react'
import { ChevronDown, ChevronRight, ExternalLink, Pencil } from 'lucide-react'
import { Link } from 'react-router-dom'

import { driftOf, pipelineDetailOf, withheldLine, withheldOf } from '@/modules/relay/api'
import type { MapNode } from '@/modules/relay/api'
import { ENDED } from '@/modules/relay/board'
import { DriftBadge, driftTitle } from '@/modules/relay/DriftBadge'
import { foldOf } from '@/modules/relay/fold'
import { WithheldBadge } from '@/modules/relay/WithheldBadge'
import { StatusBadge, statusTone } from '@/shared/components/StatusBadge'
import type { StatusKind, Tone } from '@/shared/components/StatusBadge'
import { cn } from '@/shared/lib/utils'

/**
 * `sent` — 타입 마디로 오는 선의 건수(마지막 실행에서 보낸 것, 보이는 파이프라인 몫).
 * `renamable` — 눌러서 표시 이름을 바꿀 수 있는 후속 수신처(시스템 관리자 · 토큰 id 를 앎).
 */
export type RelayFlowNode = Node<{ node: MapNode; sent?: number; renamable?: boolean }, 'relay'>
export type ColumnFlowNode = Node<{ title: string }, 'column'>

/** 마디의 상태를 어느 표로 읽나 — 상태가 있는 것은 파이프라인과 대상뿐이다. */
export function statusKindOf(kind: string): StatusKind | null {
  if (kind === 'pipeline') return 'relay_pipeline'
  if (kind === 'target') return 'relay_target'
  return null
}

export function toneOf(node: Pick<MapNode, 'kind' | 'status'>): Tone {
  const kind = statusKindOf(node.kind)
  return kind && node.status ? statusTone(kind, node.status) : 'neutral'
}

const BORDER: Record<Tone, string> = {
  neutral: 'border-border',
  good: 'border-emerald-500/50',
  warn: 'border-amber-500/70',
  bad: 'border-destructive/70',
}

/** 선은 늘 보이는 점 하나 없이 — 끌어 잇는 그림이 아니다. 자리만 있으면 된다. */
const HIDDEN_HANDLE = { opacity: 0, border: 0, width: 1, height: 1, minWidth: 0, minHeight: 0 }

/** 타입 마디 — 이름 한 줄과 건수. 「타입 N개」 접기 마디면 펼치기 · 접기도. */
function TypeChip({ node, sent }: { node: MapNode; sent?: number }) {
  const fold = foldOf(node)
  const count = (sent ?? 0).toLocaleString()
  return (
    <div
      data-testid={fold ? 'relay-node-fold' : 'relay-node-type'}
      className={cn(
        'bg-card text-card-foreground border-border pointer-events-auto flex h-full w-full items-center gap-1.5 rounded-md border px-2.5 shadow-xs',
        fold && 'bg-muted/40 hover:bg-muted cursor-pointer border-dashed',
      )}
      title={
        fold
          ? `${node.label}: 클릭하면 각 타입을 ${fold.fold === 'collapsed' ? '표시합니다' : '숨깁니다'}. 마지막 실행에서 ${count}건 전송`
          : `${node.label}\n마지막 실행에서 ${count}건 전송`
      }
    >
      <Handle type="target" position={Position.Left} isConnectable={false} style={HIDDEN_HANDLE} />
      {fold &&
        (fold.fold === 'collapsed' ? (
          <ChevronRight className="text-muted-foreground size-4 shrink-0" aria-hidden />
        ) : (
          <ChevronDown className="text-muted-foreground size-4 shrink-0" aria-hidden />
        ))}
      <div className="min-w-0 flex-1">
        <p className={cn('truncate text-xs', fold ? 'font-medium' : 'font-mono')}>{node.label}</p>
        {fold && <p className="text-muted-foreground truncate text-xs">{node.sub}</p>}
      </div>
      <span className="text-muted-foreground shrink-0 text-xs tabular-nums">{count}</span>
      <Handle type="source" position={Position.Right} isConnectable={false} style={HIDDEN_HANDLE} />
    </div>
  )
}

export function RelayNodeCard({ data }: NodeProps<RelayFlowNode>) {
  const node = data.node
  if (node.kind === 'type') return <TypeChip node={node} sent={data.sent} />
  const statusKind = statusKindOf(node.kind)
  const drift = driftOf(node)
  const pending = node.kind === 'pipeline' ? pipelineDetailOf(node) : null
  const planLink = node.status === 'pending' ? pending?.pending_link : ''
  const beyond = node.kind === 'downstream'
  const renamable = beyond && Boolean(data.renamable)
  const title = [
    node.label,
    node.sub,
    renamable ? '클릭하면 표시 이름을 변경합니다.' : '',
    pending?.late ? `지연: ${pending.late}` : '',
    ...(pending?.held ?? []).map((reason) => `수신 검증 중단: ${reason}`),
    driftTitle(node),
    withheldLine(withheldOf(node)),
  ]
    .filter(Boolean)
    .join('\n')
  return (
    <div
      data-testid={`relay-node-${node.kind}`}
      // **pointer-events 를 되살린다** — 고를 수도 끌 수도 없는 마디는 React Flow 가 감싼 자리에서
      // 이벤트를 끈다(`pointer-events: none`). 그대로 두면 이름 링크 · 「계획 보기」 가 안 눌린다.
      className={cn(
        'bg-card text-card-foreground pointer-events-auto relative flex h-full w-full flex-col justify-between rounded-md border px-2.5 py-1.5 shadow-xs',
        BORDER[toneOf(node)],
        node.kind === 'pipeline' && 'hover:bg-muted/50 border-2',
        // 원천 시스템 · 대상은 클릭하면 그 경로만 표시한다(지도의 초점 보기).
        (node.kind === 'system' || node.kind === 'target') && 'hover:bg-muted/50 cursor-pointer',
        // 초안 · 사용 종료는 안 돈다 — 선처럼 테두리도 점선으로.
        node.kind === 'pipeline' &&
          (node.status === 'draft' || node.status === ENDED) &&
          'border-dashed',
        beyond && 'bg-muted/30 text-muted-foreground border-dashed shadow-none',
        renamable && 'hover:bg-muted/60 cursor-pointer',
      )}
      title={title}
    >
      <Handle type="target" position={Position.Left} isConnectable={false} style={HIDDEN_HANDLE} />
      <div className="min-w-0">
        <div className="flex min-w-0 items-center gap-1.5">
          {node.kind === 'pipeline' && node.link ? (
            // **마디 전체가 눌린다** — 이름에 건 링크가 카드 전체를 덮는다(`after:inset-0`).
            <Link
              to={node.link}
              className="block min-w-0 truncate font-mono text-sm font-medium after:absolute after:inset-0 hover:underline"
            >
              {node.label}
            </Link>
          ) : (
            <p className="min-w-0 truncate text-sm font-medium">{node.label}</p>
          )}
          {renamable && <Pencil className="size-3 shrink-0 opacity-60" aria-label="표시 이름 변경" />}
          {drift.drift || drift.problem ? <DriftBadge node={node} /> : <WithheldBadge node={node} grownOnly />}
        </div>
        {node.sub && <p className="text-muted-foreground truncate text-xs">{node.sub}</p>}
      </div>
      <div className="flex min-h-5 items-center gap-2">
        {statusKind && node.status && <StatusBadge kind={statusKind} value={node.status} />}
        {planLink && (
          <a
            href={planLink}
            target="_blank"
            rel="noreferrer"
            className="relative z-10 inline-flex items-center gap-0.5 text-xs underline"
          >
            계획 확인
            <ExternalLink className="size-3" />
          </a>
        )}
      </div>
      <Handle type="source" position={Position.Right} isConnectable={false} style={HIDDEN_HANDLE} />
    </div>
  )
}

export function ColumnTitle({ data }: NodeProps<ColumnFlowNode>) {
  return (
    <p className="text-muted-foreground border-b pb-1 text-xs font-semibold tracking-wide">
      {data.title}
    </p>
  )
}

/** 컴포넌트 바깥에 한 번 — 그릴 때마다 새 객체면 React Flow 가 마디를 전부 다시 만든다. */
export const NODE_TYPES = { relay: RelayNodeCard, column: ColumnTitle }
