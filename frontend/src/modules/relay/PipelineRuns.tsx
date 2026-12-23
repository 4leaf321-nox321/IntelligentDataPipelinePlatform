/**
 * 파이프라인이 지금 어디까지 왔나 — 워터마크 · 마지막 적용 · 적용을 기다리는 계획, 그리고 이력과
 * 최근 작업.
 *
 * 계획은 **대상 SP 의 작업 화면**에서 읽는다(새 탭). 이 플랫폼의 작업(실행 · 적용)은 여기
 * 작업 화면에서 본다.
 *
 * 이력은 자동 적용이 한 적용(「자동 적용」)을 사람의 적용과 가른다. 타이머의 실행이 기준을 못 넘어
 * 계획이 사람을 기다리면(「자동 적용 안 함」) 그 까닭을 줄 아래에 늘어놓는다.
 *
 * 보내지 않은 것이 있던 실행은 건수 옆에 「전송 보류 N건」 을 적는다. 타이머의 실행이 실패해 자동으로 다시 돌
 * 차례가 있으면 사실 목록이 그 시각을 말하고, 다시 돈 작업은 몇 번째 재시도인지 적는다.
 *
 * 대조(「대조」)는 결과 한 줄과 함께 — 어긋남이 있으면 주의의 배지. 대조가 올린 계획은 원천이 바뀌어
 * 올린 계획과 다른 이름(「보정 계획」)을 쓴다 — 같은 「계획 생성」 이면 원천이 바뀐 줄로 읽힌다. 보낸 것
 * 걷어내기의 계획도 그렇다(「걷어내기 계획」 — 무엇을 골랐나와 함께).
 */

import type { ReactNode } from 'react'
import { ExternalLink } from 'lucide-react'
import { Link } from 'react-router-dom'

import {
  countsLine,
  historyOf,
  isPlanJob,
  jobLink,
  partsOf,
  stateOf,
  targetJobLink,
} from '@/modules/relay/api'
import type { HistoryEvent, PipelineDetail, RelayJob } from '@/modules/relay/api'
import { StatusBadge } from '@/shared/components/StatusBadge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/shared/components/ui/table'
import { shownDateTime } from '@/shared/lib/datetime'

const EVENT_LABEL: Record<string, string> = {
  planned: '계획 생성',
  applied: '적용',
  part_applied: '분할 번들 적용',
  blocked: '중단',
  held: '수신 검증 중단',
  held_accepted: '확인 후 진행',
  nothing: '변경 사항 없음',
  auto_skipped: '자동 적용 보류',
  reconciled: '대조',
  retract_cancelled: '회수 계획 취소',
  apply_cancelled: '적용 취소',
  resumed: '재개',
  discarded: '대기 계획 취소',
  seen_applied: '적용 확인',
  target_changed: '대상 변경',
  released: '기준 출력 제외',
}

/**
 * 이력 한 줄의 이름 — 자동 적용이 한 적용은 사람의 적용과, 대조가 올린 계획은 원천이 바뀌어 올린
 * 계획과 다른 이름을 쓴다.
 */
function eventLabel(one: HistoryEvent): string {
  if (one.event === 'applied' && one.by === 'auto') return '자동 적용'
  if (one.event === 'planned' && one.origin === 'reconcile') return '보정 계획'
  if (one.event === 'planned' && one.origin === 'retract') return '회수 계획'
  if (one.event === 'blocked' && one.origin === 'retract') return '회수 계획 오류'
  return EVENT_LABEL[one.event ?? ''] ?? one.event ?? '—'
}

const JOB_KIND: Record<string, string> = {
  relay_run: '실행',
  relay_apply: '적용',
  relay_reconcile: '대조',
  relay_retract: '회수',
}

/** 작업의 종류 — 대조 작업 중 보정 계획까지 간 것, 후속 실행, 자동 재시도로 다시 돈 것은 그렇다고 적는다. */
function jobKind(one: RelayJob): string {
  const kind = isPlanJob(one) ? '대조 · 보정 계획' : (JOB_KIND[one.kind] ?? one.kind)
  const why = [one.follow && `후속 실행 ${one.follow}`, one.retry && `자동 재시도 ${one.retry}`]
  return [kind, ...why.filter(Boolean)].join(' · ')
}

/** 이름 · 값 한 줄 — 상세의 사실 목록이 같은 꼴을 쓴다. */
export function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[8rem_1fr] gap-2 text-sm">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-all">{children}</dd>
    </div>
  )
}

export function PipelineState({ detail }: { detail: PipelineDetail }) {
  const state = stateOf(detail)
  const pending = state.pending
  return (
    <dl className="space-y-1.5">
      <Fact label="워터마크">
        <span className="font-mono text-xs">{state.watermark || '—'}</span>
        {state.watermark ? null : (
          <span className="text-muted-foreground ml-1 text-xs">(다음 실행 시 전체 수신)</span>
        )}
      </Fact>
      <Fact label="마지막 적용">{shownDateTime(state.applied_at)}</Fact>
      {detail.retry && (
        <Fact label="자동 재시도">
          {shownDateTime(detail.retry.at)} 예정
          <span className="text-muted-foreground ml-1 text-xs">
            ({detail.retry.number}/{detail.retry.of}회)
          </span>
        </Fact>
      )}
      {state.stopped && (
        <Fact label="중지">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <StatusBadge kind="relay_pipeline" value="stopped" />
              <span className="text-muted-foreground text-xs">
                {shownDateTime(state.stopped.at)}
                {state.stopped.by ? ` · ${state.stopped.by}` : ''}
              </span>
            </div>
            {state.stopped.scope && <p className="text-xs">회수 대상: {state.stopped.scope}</p>}
            <p className="text-muted-foreground text-xs">
              실행과 실행 주기 타이머가 동작하지 않습니다. 원천에 해당 행이 남아 있으면 다음 실행이 다시
              생성하기 때문입니다.
            </p>
          </div>
        </Fact>
      )}
      {state.held && (
        <Fact label="수신 검증">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <StatusBadge kind="relay_pipeline" value="blocked" />
              <span className="text-muted-foreground text-xs">{shownDateTime(state.held.at)}</span>
            </div>
            <ul className="list-disc space-y-0.5 pl-4 text-xs">
              {state.held.reasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
            <p className="text-muted-foreground text-xs">
              미러와 워터마크에 반영하지 않았습니다. 다음 실행에서 같은 데이터를 다시 수신합니다.
            </p>
          </div>
        </Fact>
      )}
      <Fact label="적용 대기 계획">
        {pending ? (
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <StatusBadge kind="relay_pipeline" value={pending.ok ? 'pending' : 'blocked'} />
              {pending.origin === 'reconcile' && (
                <span className="text-xs font-medium">보정 계획</span>
              )}
              {pending.origin === 'retract' && (
                <span className="text-xs font-medium">회수 계획</span>
              )}
              {partsOf(pending) > 1 && (
                <span className="text-xs font-medium">
                  분할 번들 {(pending.part ?? 0) + 1}/{partsOf(pending)}
                </span>
              )}
              <span className="text-muted-foreground text-xs">{shownDateTime(pending.at)}</span>
              {detail.target_server && pending.job_id && (
                <a
                  href={targetJobLink(detail.target_server, pending.job_id)}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-0.5 text-xs underline"
                >
                  대상 SP에서 계획 확인
                  <ExternalLink className="size-3" />
                </a>
              )}
            </div>
            {pending.summary && <p className="text-xs whitespace-pre-line">{pending.summary}</p>}
            {!pending.ok && (
              <p className="text-destructive text-xs">
                {(pending.part ?? 0) > 0
                  ? `분할 번들 ${(pending.part ?? 0) + 1}의 미리 보기에 오류가 있습니다. 앞의 분할 번들 ${pending.part}개는 적용되었습니다. 원인을 해결한 후 [적용]하면 이 분할 번들부터 다시 전송합니다.`
                  : '계획에 오류가 있어 적용할 수 없습니다. 원인을 해결한 후 다시 실행하세요.'}
              </p>
            )}
          </div>
        ) : (
          <span className="text-muted-foreground">없음</span>
        )}
      </Fact>
    </dl>
  )
}

export function PipelineHistory({ detail }: { detail: PipelineDetail }) {
  const history = historyOf(detail)
  if (history.length === 0) {
    return (
      <p className="text-muted-foreground text-sm">
        실행 이력이 없습니다. 시스템 관리자가 [즉시 실행]을 클릭하면 첫 항목이 기록됩니다.
      </p>
    )
  }
  return (
    <ul className="divide-y rounded-md border">
      {history.map((one, index) => {
        const line = countsLine(one.counts)
        return (
          <li key={`${one.at}:${index}`} className="flex flex-wrap items-baseline gap-x-3 gap-y-1 px-3 py-2 text-sm">
            <span className="text-muted-foreground w-36 shrink-0 text-xs">{shownDateTime(one.at)}</span>
            <span className="font-medium">
              {eventLabel(one)}
              {one.event === 'planned' && one.ok === false && (
                <span className="text-destructive ml-1 text-xs">(계획 오류)</span>
              )}
            </span>
            {one.event === 'reconciled' && (
              <StatusBadge kind="relay_reconcile" value={one.drift ? 'drift' : 'same'} />
            )}
            {line && <span className="text-muted-foreground text-xs">{line}</span>}
            {Boolean(one.withheld) && (
              <span className="text-xs text-amber-700 dark:text-amber-400">
                전송 보류 {one.withheld!.toLocaleString()}건
              </span>
            )}
            {Boolean(one.refused) && (
              <span className="text-xs text-amber-700 dark:text-amber-400">
                대상이 거부한 행 {one.refused!.toLocaleString()}건 제외
              </span>
            )}
            {(one.event === 'held_accepted' || one.origin === 'retract' || one.event === 'resumed' ||
              one.event === 'retract_cancelled') &&
              one.by && <span className="text-muted-foreground text-xs">{one.by}</span>}
            {one.scope && <span className="text-muted-foreground text-xs">{one.scope}</span>}
            {one.event === 'reconciled' && one.summary && (
              <span className="text-muted-foreground text-xs">{one.summary}</span>
            )}
            {one.job_id && (
              <span className="text-muted-foreground font-mono text-xs">{one.job_id.slice(0, 8)}</span>
            )}
            {(one.reasons ?? []).length > 0 && (
              <ul className="text-muted-foreground w-full list-disc pl-4 text-xs sm:pl-40">
                {one.reasons!.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            )}
          </li>
        )
      })}
    </ul>
  )
}

export function PipelineJobs({ detail }: { detail: PipelineDetail }) {
  if (detail.jobs.length === 0) {
    return <p className="text-muted-foreground text-sm">이 파이프라인의 작업 없음</p>
  }
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>시각</TableHead>
          <TableHead>종류</TableHead>
          <TableHead>상태</TableHead>
          <TableHead>결과</TableHead>
          <TableHead />
        </TableRow>
      </TableHeader>
      <TableBody>
        {detail.jobs.map((one) => (
          <TableRow key={one.id}>
            <TableCell className="whitespace-nowrap">{shownDateTime(one.created_at)}</TableCell>
            <TableCell className="whitespace-nowrap">{jobKind(one)}</TableCell>
            <TableCell>
              <StatusBadge kind="job" value={one.status} />
            </TableCell>
            <TableCell className="max-w-md text-xs whitespace-normal">
              {one.error ? (
                <span className="text-destructive">{one.error}</span>
              ) : (
                <span className="text-muted-foreground">{one.summary || '—'}</span>
              )}
            </TableCell>
            <TableCell className="text-right">
              <Link to={jobLink(one.id)} className="text-xs underline">
                작업 화면
              </Link>
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

