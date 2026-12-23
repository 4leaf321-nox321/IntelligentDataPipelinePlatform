/**
 * 「전송 보류 N건」 — 마지막 실행이 보내지 않고 남긴 것의 수(변환하지 못한 값 · 값 충돌 · 대상이 거부한 행). 지도의
 * 마디와 파이프라인 목록이 같은 것을 그린다. 0 이면 아무것도 안 그린다.
 *
 * **마지막 적용 이후 늘었을 때만 주의의 색이다** — 늘 못 읽는 값이 몇 건 있는 원천이 날마다 경고로 서 있으면 그
 * 색은 곧 안 읽힌다. 지도는 자리가 좁아 늘어난 것만 단다(`grownOnly`).
 */

import { withheldLine, withheldOf } from '@/modules/relay/api'
import type { MapNode } from '@/modules/relay/api'
import { StatusBadge } from '@/shared/components/StatusBadge'

export function WithheldBadge({ node, grownOnly = false }: { node: MapNode; grownOnly?: boolean }) {
  const found = withheldOf(node)
  if (!(grownOnly ? found.grown : found.count)) return null
  return (
    <span
      data-testid="relay-withheld"
      title={withheldLine(found)}
      className="inline-flex shrink-0 items-center gap-1 text-xs"
    >
      <StatusBadge kind="relay_withheld" value={found.grown ? 'grown' : 'steady'} />
      <span>{found.count.toLocaleString()}건</span>
    </span>
  )
}
