/**
 * 레시피 판 시험의 결과 — **켜면 무엇이 바뀌나.** 대상에는 아무것도 안 갔다.
 *
 * 보낼 것 표는 움직이는 줄(새 · 바뀜 · 무덤)만 싣는다 — 그대로인 타입까지 늘어놓으면 바뀌는 것이
 * 그 사이에 묻힌다.
 *
 * 정의 판 시험의 레시피 쪽도 같은 모양이라 이것으로 그린다 — 거기엔 판 번호 대신 무엇을
 * 썼나(`used`)가 오므로 제목을 따로 준다. 그 시험이 원천을 앞부분만 받았으면 보낼 것(`would_send`)이
 * 없다 — 그때는 표 대신 왜 안 셌나(`against`)를 싣는다.
 *
 * 바꾸지 못한 값은 실행을 막지 않는다 — 그 항목만 보내지 않고 남긴다(전송 보류). 켜기 전에 사람이 읽도록 보낼 것
 * 바로 아래에 속성 · 사유 · 예시 값을 싣는다. 막는 것은 변환이 멈춘 것(`error`)뿐이다.
 */

import type { RecipeTrial } from '@/modules/relay/api'
import { WithheldPlaces } from '@/modules/relay/WithheldSection'
import { StatusBadge } from '@/shared/components/StatusBadge'
import { Alert, AlertDescription, AlertTitle } from '@/shared/components/ui/alert'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/shared/components/ui/table'

const KIND_LABEL: Record<string, string> = { objects: '객체', relations: '관계' }
const UNRESOLVED_SHOWN = 5

/** 판 번호가 없을 수 있다 — 정의 판 시험의 레시피 쪽. */
type TrialShape = Omit<RecipeTrial, 'version'> & { version?: number }

/** 시험의 판정 — 막힘(변환이 멈춤) › 전송 보류 있음 › 통과. 배지 · 확인 창이 같은 것을 쓴다. */
export function recipeVerdict(
  trial: Pick<RecipeTrial, 'clean' | 'error' | 'withheld'>,
): 'blocked' | 'withheld' | 'clean' {
  if (trial.error) return 'blocked'
  return trial.withheld?.count || !trial.clean ? 'withheld' : 'clean'
}

/** 보낼 것 중 움직이는 줄 — `[종류, 타입, 건수]`. */
export function movingRows(trial: Pick<RecipeTrial, 'would_send'>) {
  const out: { kind: string; type: string; created: number; changed: number; gone: number }[] = []
  for (const [kind, group] of Object.entries(trial.would_send ?? {})) {
    for (const [type, one] of Object.entries(group ?? {})) {
      const created = Number(one.created ?? 0)
      const changed = Number(one.changed ?? 0)
      const gone = Number(one.gone ?? 0)
      if (created + changed + gone > 0) out.push({ kind, type, created, changed, gone })
    }
  }
  return out
}

export function RecipeTrialView({
  trial,
  title = `레시피 버전 ${trial.version} 테스트`,
}: {
  trial: TrialShape
  title?: string
}) {
  const moving = movingRows(trial)
  const rows = Object.entries(trial.rows ?? {})
  const unresolved = trial.unresolved ?? []
  const withheld = trial.withheld
  const problems = trial.problems ?? []
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-medium">{title}</span>
        <StatusBadge kind="relay_trial" value={recipeVerdict(trial)} />
        <span className="text-muted-foreground text-xs">대상에는 아무것도 전송하지 않았습니다.</span>
      </div>

      {trial.error && (
        <Alert variant="destructive">
          <AlertTitle>변환 중단</AlertTitle>
          <AlertDescription>{trial.error}</AlertDescription>
        </Alert>
      )}
      {problems.length > 0 && (
        <Alert className="border-amber-500/40 bg-amber-500/5">
          <AlertTitle>레시피의 문제 {problems.length}건</AlertTitle>
          <AlertDescription>
            <ul className="list-disc pl-4">
              {problems.map((one) => (
                <li key={one}>{one}</li>
              ))}
            </ul>
          </AlertDescription>
        </Alert>
      )}

      {rows.length > 0 && (
        <p className="text-sm">
          <span className="text-muted-foreground">변환 행: </span>
          {rows.map(([type, count]) => `${type} ${count.toLocaleString()}`).join(' · ')}
        </p>
      )}

      {trial.would_send ? (
        <div className="space-y-1">
          <p className="text-sm font-medium">
            사용 시 전송 예정
            {trial.against && (
              <span className="text-muted-foreground ml-1 text-xs font-normal">
                (비교 기준: {trial.against})
              </span>
            )}
          </p>
          {moving.length === 0 ? (
            <p className="text-muted-foreground text-sm">변경 사항 없음</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>종류</TableHead>
                  <TableHead>타입</TableHead>
                  <TableHead className="text-right">생성</TableHead>
                  <TableHead className="text-right">변경</TableHead>
                  <TableHead className="text-right">삭제</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {moving.map((one) => (
                  <TableRow key={`${one.kind}:${one.type}`}>
                    <TableCell>{KIND_LABEL[one.kind] ?? one.kind}</TableCell>
                    <TableCell className="font-mono text-xs">{one.type}</TableCell>
                    <TableCell className="text-right">{one.created.toLocaleString()}</TableCell>
                    <TableCell className="text-right">{one.changed.toLocaleString()}</TableCell>
                    <TableCell className="text-right">{one.gone.toLocaleString()}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      ) : (
        trial.against && <p className="text-muted-foreground text-sm">{trial.against}.</p>
      )}

      {withheld && withheld.count > 0 && (
        <div className="space-y-1" data-testid="trial-withheld">
          <p className="text-sm font-medium">
            사용 시 전송 보류 예정 {withheld.count.toLocaleString()}건
            <span className="text-muted-foreground ml-1 text-xs font-normal">
              (해당 항목만 전송하지 않습니다.
              {withheld.kept
                ? ` 대상의 기존 값 ${withheld.kept.toLocaleString()}건은 유지합니다.`
                : ''}
              )
            </span>
          </p>
          <WithheldPlaces places={withheld.places ?? []} />
        </div>
      )}

      {(trial.unresolved_count ?? 0) > 0 && (
        <div className="space-y-1">
          <p className="text-sm text-amber-700 dark:text-amber-400">
            미해결 {trial.unresolved_count?.toLocaleString()}건. 사용 후 [미해결 처리함]에서 처리할 수
            있습니다. 처음 {Math.min(UNRESOLVED_SHOWN, unresolved.length)}건:
          </p>
          <pre className="bg-muted/30 max-h-48 overflow-auto rounded-md border p-2 text-xs">
            {unresolved
              .slice(0, UNRESOLVED_SHOWN)
              .map((one) => JSON.stringify(one))
              .join('\n')}
          </pre>
        </div>
      )}

      {trial.report && (
        <details className="rounded-md border">
          <summary className="cursor-pointer px-2 py-1 text-sm">변환 보고서</summary>
          <pre className="bg-muted/30 max-h-80 overflow-auto border-t p-2 text-xs whitespace-pre-wrap">
            {trial.report}
          </pre>
        </details>
      )}
    </div>
  )
}
