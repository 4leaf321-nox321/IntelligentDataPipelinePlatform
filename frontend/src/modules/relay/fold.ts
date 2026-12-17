/**
 * 연결 지도의 타입 접기 — 대상 하나가 받는 타입이 많으면 마디 하나(「타입 N개」)로 접는다. 순수 함수다.
 *
 * 타입은 대상 둘레에 부채꼴로 선다(`layout`). 대상이 타입 수십 개를 받으면 그 열만 몇 화면 길이가
 * 되고, 「화면에 맞춤」 을 하면 그림 전체가 읽을 수 없을 만큼 작아졌다(2026-12-17). 그래서 보이는 타입이
 * `TYPES_FOLD_AT` 개를 넘는 대상은 접어 두고, 사람이 그 마디를 누르면 그 대상의 것만 펼친다. 펼친
 * 대상의 부채 맨 위에는 다시 접는 마디가 선다.
 *
 * 접은 마디로 가는 선은 접힌 타입 선의 몫(`parts`)을 그대로 모은다 — 거르기로 파이프라인을 가리면 그
 * 몫의 건수가 빠지는 것도 같다(`edgeWeight`).
 */

import type { MapNode } from '@/modules/relay/api'
import type { FlowEdge, RelayGraph } from '@/modules/relay/graph'

/** 대상 하나의 보이는 타입이 이보다 많으면 접는다. */
export const TYPES_FOLD_AT = 5

/** 접기 마디의 `detail` — 접혔나 펼쳤나, 어느 대상의 것인가, 타입이 몇 개인가. */
export interface FoldDetail {
  fold: 'collapsed' | 'expanded'
  target: string
  count: number
}

export function foldOf(node: Pick<MapNode, 'detail'>): FoldDetail | null {
  const detail = node.detail as Partial<FoldDetail> | undefined
  return detail?.fold === 'collapsed' || detail?.fold === 'expanded' ? (detail as FoldDetail) : null
}

const foldId = (target: string) => `fold:${target}`

function add(map: Map<string, string[]>, key: string, value: string) {
  const list = map.get(key)
  if (!list) map.set(key, [value])
  else if (!list.includes(value)) list.push(value)
}

/**
 * 접은 그래프와 그에 맞춘 `visible`. `expanded` 는 펼친 대상의 id.
 *
 * - 접힌 대상: 그 타입 마디 · 선을 빼고 「타입 N개」 마디 하나와 그리로 가는 선 하나.
 * - 펼친 대상: 타입은 그대로, 부채 맨 위에 「접기」 마디(선은 그리지 않는다 — `RelayFlow`).
 * - 타입이 적은 대상: 그대로.
 */
export function foldTypes(
  graph: RelayGraph,
  visible: ReadonlySet<string> | null,
  expanded: ReadonlySet<string>,
): { graph: RelayGraph; visible: Set<string> | null } {
  const shown = (id: string) => !visible || visible.has(id)
  const typesOf = new Map<string, FlowEdge[]>()
  for (const edge of graph.edges) {
    const from = graph.byId.get(edge.source)
    const to = graph.byId.get(edge.target)
    if (from?.kind !== 'target' || to?.kind !== 'type') continue
    if (!shown(from.id) || !shown(to.id)) continue
    typesOf.set(from.id, [...(typesOf.get(from.id) ?? []), edge])
  }

  const hidden = new Set<string>()
  const folds = new Map<string, { node: MapNode; edge: FlowEdge }>()
  for (const [target, edges] of typesOf) {
    if (edges.length <= TYPES_FOLD_AT) continue
    const open = expanded.has(target)
    if (!open) for (const edge of edges) hidden.add(edge.target)
    const id = foldId(target)
    const detail = {
      fold: open ? 'expanded' : 'collapsed',
      target,
      count: edges.length,
    } satisfies FoldDetail
    folds.set(target, {
      node: {
        id,
        kind: 'type',
        label: `타입 ${edges.length.toLocaleString()}개`,
        // 화면의 말은 표시 · 숨김이다(용어.md 「바뀐 말」 — 펼치기 · 접기를 쓰지 않는다).
        sub: open ? '타입 숨김' : '타입 표시',
        status: '',
        status_label: '',
        link: '',
        detail,
      },
      edge: {
        id: `${target}->${id}`,
        source: target,
        target: id,
        status: '',
        parts: edges.flatMap((one) => one.parts),
      },
    })
  }
  if (folds.size === 0) return { graph, visible: visible ? new Set(visible) : null }

  // 접기 마디는 제 대상의 타입 선들 **앞에** — 부채의 맨 위에 선다(형제의 차례 = 선의 차례).
  const edges: FlowEdge[] = []
  const placed = new Set<string>()
  for (const edge of graph.edges) {
    const fold = folds.get(edge.source)
    if (fold && graph.byId.get(edge.target)?.kind === 'type' && !placed.has(edge.source)) {
      edges.push(fold.edge)
      placed.add(edge.source)
    }
    if (hidden.has(edge.target) && folds.has(edge.source)) continue
    edges.push(edge)
  }
  const nodes = [
    ...graph.nodes.filter((one) => !hidden.has(one.id)),
    ...[...folds.values()].map((one) => one.node),
  ]
  const out = new Map<string, string[]>()
  const into = new Map<string, string[]>()
  for (const edge of edges) {
    add(out, edge.source, edge.target)
    add(into, edge.target, edge.source)
  }
  const nextVisible = visible ? new Set(visible) : null
  if (nextVisible) {
    for (const id of hidden) nextVisible.delete(id)
    for (const { node } of folds.values()) nextVisible.add(node.id)
  }
  return {
    graph: { nodes, byId: new Map(nodes.map((one) => [one.id, one])), edges, out, in: into },
    visible: nextVisible,
  }
}
