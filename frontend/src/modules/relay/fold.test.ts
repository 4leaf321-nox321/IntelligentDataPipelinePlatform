/**
 * 연결 지도의 타입 접기 — 타입이 많은 대상은 「타입 N개」 하나로, 펼친 대상은 타입 그대로에 맨 위 접기
 * 마디. 건수 · 거르기는 접기 전과 같게 센다.
 */

import { describe, expect, it } from 'vitest'

import { TYPES_FOLD_AT, foldOf, foldTypes } from '@/modules/relay/fold'
import { sampleMap, withManyTypes } from '@/modules/relay/fixtures'
import { NO_FILTER, buildGraph, edgeWeight, visibleIds } from '@/modules/relay/graph'

/** 자주검증 Datahub 의 타입 8개(plm_task · plm_project · plm_model + 5) — 문턱 5 를 넘는다. */
const graph = buildGraph(withManyTypes(sampleMap(), 5))
const none = new Set<string>()

describe('타입 접기', () => {
  it('타입이 문턱 이하면 그대로 — 같은 그래프', () => {
    const plain = buildGraph(sampleMap())
    expect(TYPES_FOLD_AT).toBe(5)
    expect(foldTypes(plain, null, none).graph).toBe(plain)
  })

  it('넘는 대상은 「타입 N개」 하나로 접고, 그리로 가는 선은 접힌 선의 건수를 모은다', () => {
    const { graph: folded, visible } = foldTypes(graph, null, none)
    expect(visible).toBeNull()
    const fold = folded.byId.get('fold:target:hub')!
    expect(fold).toMatchObject({ kind: 'type', label: '타입 8개', sub: '타입 표시' })
    expect(foldOf(fold)).toEqual({ fold: 'collapsed', target: 'target:hub', count: 8 })
    expect(folded.byId.has('type:hub:plm_task')).toBe(false)
    // 다른 대상의 적은 타입은 그대로.
    expect(folded.byId.has('type:mfg:lot')).toBe(true)
    const edge = folded.edges.find((one) => one.target === 'fold:target:hub')!
    expect(edgeWeight(edge)).toBe(7 + 3 + 4 + 5)
    // 그 너머는 그대로 대상에 붙는다.
    expect(folded.out.get('target:hub')).toContain('downstream:hub:report')
  })

  it('거르기에 남은 타입만 센다 — 가린 파이프라인의 몫은 건수에서도 빠진다', () => {
    const shown = visibleIds(graph, { ...NO_FILTER, status: 'pending' })!
    const { graph: folded, visible } = foldTypes(graph, shown, none)
    expect(folded.byId.get('fold:target:hub')!.label).toBe('타입 6개')
    expect(visible!.has('fold:target:hub')).toBe(true)
    expect(visible!.has('type:hub:plm_model')).toBe(false)
    const edge = folded.edges.find((one) => one.target === 'fold:target:hub')!
    expect(edgeWeight(edge, visible!)).toBe(4 + 5)

    // 타입으로 거르면 남는 것이 하나라 접지 않는다.
    const one = visibleIds(graph, { ...NO_FILTER, type: 'plm_extra_2' })!
    expect(foldTypes(graph, one, none).graph.byId.has('fold:target:hub')).toBe(false)
  })

  it('펼친 대상은 타입이 그대로 서고, 부채 맨 위에 접기 마디', () => {
    const { graph: opened } = foldTypes(graph, null, new Set(['target:hub']))
    const fold = opened.byId.get('fold:target:hub')!
    expect(fold.sub).toBe('타입 숨김')
    expect(foldOf(fold)!.fold).toBe('expanded')
    const types = opened.out.get('target:hub')!.filter((id) => opened.byId.get(id)?.kind === 'type')
    expect(types).toHaveLength(9)
    expect(types[0]).toBe('fold:target:hub')
    expect(types).toContain('type:hub:plm_extra_5')
  })
})
