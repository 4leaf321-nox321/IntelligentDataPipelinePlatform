/**
 * 전송 보류 — 마지막 실행이 **보내지 않고 남긴 것**. 문제가 있는 항목 하나 때문에 나머지를 멈추지 않고, 그렇다고
 * 조용히 넘기지도 않는다: 어느 속성의 어떤 값이 왜 안 갔나를 여기서 읽고 원천이나 레시피를 고친다.
 *
 * 두 표다 — 변환하지 못한 값 · 값 충돌은 속성과 사유마다 한 줄(원천의 예시 값까지), 대상이 거부한 행은 타입마다
 * 한 줄(식별자와 대상의 응답). 예시 값은 원천의 날것이라 시스템 관리자에게만 온다.
 *
 * 앞의 표(`WithheldPlaces`)는 레시피 시험의 결과도 쓴다 — 사용하면 보내지 않을 것을 같은 모양으로 말한다.
 */

import type { Withheld, WithheldPlace } from '@/modules/relay/api'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/shared/components/ui/table'
import { shownDateTime } from '@/shared/lib/datetime'

/** 처음에 보이는 줄 · 행의 수 — 나머지는 건수로 말한다. */
const PLACES_SHOWN = 20
const ROWS_SHOWN = 5

/** 객체의 뼈대와 관계의 끝은 속성 이름 대신 말로 — 속성 매핑표와 같은 말. */
const FIELD_LABEL: Record<string, string> = {
  key: '식별자',
  label: '이름',
  src: '출발',
  dst: '도착',
}

function Examples({ place, hidden }: { place: WithheldPlace; hidden: boolean }) {
  if (hidden) return <span className="text-muted-foreground">관리자 전용</span>
  const examples = place.examples ?? []
  if (!examples.length) return <span className="text-muted-foreground">—</span>
  const rest = (place.kinds ?? 0) - examples.length
  return (
    <ul className="space-y-0.5">
      {examples.map((one) => (
        <li key={one.text}>
          <span className="font-mono break-all">{one.text}</span>
          <span className="text-muted-foreground"> ({one.rows.toLocaleString()}건)</span>
        </li>
      ))}
      {rest > 0 && (
        <li className="text-muted-foreground">
          외 {rest.toLocaleString()}개{place.more && ' 이상의'} 값
        </li>
      )}
    </ul>
  )
}

/** 변환하지 못한 값 · 값 충돌 — 속성과 사유마다 한 줄. */
export function WithheldPlaces({ places, hidden = false }: { places: WithheldPlace[]; hidden?: boolean }) {
  if (!places.length) return null
  const shown = places.slice(0, PLACES_SHOWN)
  return (
    <div className="space-y-1">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>타입 · 속성</TableHead>
            <TableHead>사유</TableHead>
            <TableHead className="text-right">건수</TableHead>
            <TableHead className="text-right">대상 값 유지</TableHead>
            <TableHead>원천의 예시 값</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {shown.map((one) => (
            <TableRow key={`${one.owner}:${one.name}:${one.why}`} data-testid="withheld-place">
              <TableCell>
                <span className="font-mono text-xs">{one.owner}</span>
                <span className="text-muted-foreground"> · </span>
                {FIELD_LABEL[one.name] ?? <span className="font-mono text-xs">{one.name}</span>}
              </TableCell>
              <TableCell className="whitespace-normal">{one.why}</TableCell>
              <TableCell className="text-right">{one.rows.toLocaleString()}</TableCell>
              <TableCell className="text-right">
                {one.kept ? one.kept.toLocaleString() : <span className="text-muted-foreground">—</span>}
              </TableCell>
              <TableCell className="text-xs whitespace-normal">
                <Examples place={one} hidden={hidden} />
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {places.length > shown.length && (
        <p className="text-muted-foreground text-xs">
          외 {(places.length - shown.length).toLocaleString()}개 항목
        </p>
      )}
    </div>
  )
}

function Refusals({ found }: { found: Withheld }) {
  const refusals = found.refusals ?? []
  if (!refusals.length) return null
  return (
    <div className="space-y-1">
      <p className="text-sm font-medium">대상이 거부한 행 {(found.refused ?? 0).toLocaleString()}건</p>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>타입</TableHead>
            <TableHead>작업</TableHead>
            <TableHead className="text-right">건수</TableHead>
            <TableHead>식별자와 대상의 응답</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {refusals.map((one) => {
            const shown = (one.examples ?? []).slice(0, ROWS_SHOWN)
            return (
              <TableRow key={`${one.owner}:${one.gone}`} data-testid="withheld-refusal">
                <TableCell className="font-mono text-xs">{one.owner}</TableCell>
                <TableCell>{one.gone ? '삭제' : '생성 · 변경'}</TableCell>
                <TableCell className="text-right">{one.rows.toLocaleString()}</TableCell>
                <TableCell className="text-xs whitespace-normal">
                  <ul className="space-y-0.5">
                    {shown.map((row, index) => (
                      <li key={`${row.key}:${index}`}>
                        <span className="font-mono break-all">{row.key}</span>
                        <span className="text-muted-foreground"> {row.why}</span>
                      </li>
                    ))}
                    {one.rows > shown.length && (
                      <li className="text-muted-foreground">
                        외 {(one.rows - shown.length).toLocaleString()}건
                      </li>
                    )}
                  </ul>
                </TableCell>
              </TableRow>
            )
          })}
        </TableBody>
      </Table>
    </div>
  )
}

export function WithheldSection({ found, admin }: { found: Withheld; admin: boolean }) {
  const grown = Math.max(0, found.count - (found.before ?? 0))
  const kept = found.kept ?? 0
  const unreadable = (found.unread ?? 0) + (found.conflicts ?? 0)
  const awaiting = found.awaiting ?? 0
  return (
    <section className="space-y-2" aria-labelledby="withheld-title">
      <h2 id="withheld-title" className="text-base font-semibold">
        전송 보류
        <span className="ml-2 text-sm font-normal text-amber-700 dark:text-amber-400">
          {found.count.toLocaleString()}건
          {grown > 0 && `(마지막 적용 이후 ${grown.toLocaleString()}건 증가)`}
        </span>
      </h2>
      <p className="text-muted-foreground text-sm">
        마지막 실행{found.at && `(${shownDateTime(found.at)})`}에서 전송하지 않은 항목입니다. 나머지 변경
        사항은 전송하며, 보류한 항목은 대상의 기존 값을 유지합니다. 실행할 때마다 다시 확인해 문제가
        해결되면 전송합니다.
      </p>
      {awaiting > 0 && (
        <p className="text-muted-foreground text-sm" data-testid="withheld-awaiting">
          이 중 {awaiting.toLocaleString()}건은 대상에 없는 객체를 참조합니다.{' '}
          {found.follows
            ? '그 객체를 전송하는 파이프라인의 계획이 적용되면 이 파이프라인을 자동으로 한 번 더 실행합니다(후속 실행).'
            : '그 객체를 전송하는 파이프라인의 계획을 적용한 후 이 파이프라인을 다시 실행하세요.'}
        </p>
      )}
      {unreadable > 0 && (
        <div className="space-y-1">
          <p className="text-sm font-medium">
            변환하지 못한 값 {(found.unread ?? 0).toLocaleString()}건 · 값 충돌{' '}
            {(found.conflicts ?? 0).toLocaleString()}건
            {kept > 0 && (
              <span className="text-muted-foreground font-normal">
                {' '}
                (대상 값 유지 {kept.toLocaleString()}건)
              </span>
            )}
          </p>
          <WithheldPlaces places={found.places ?? []} hidden={Boolean(found.examples_hidden)} />
          {admin && (
            <p className="text-muted-foreground text-xs">
              레시피 버전에서 값 매핑, 날짜 형식, 단위를 추가하거나 원천의 값을 수정하세요. 대상에 없는
              참조와 값 충돌은 [미해결 처리함]에서도 처리할 수 있습니다.
            </p>
          )}
        </div>
      )}
      <Refusals found={found} />
    </section>
  )
}
