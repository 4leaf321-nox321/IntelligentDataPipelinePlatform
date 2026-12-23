/**
 * 담당자 — 이 파이프라인의 알림을 받을 사람(`relay/owners.py`). 상세의 사실 목록 한 줄과, 시스템 관리자가 바꾸는
 * 창이다.
 *
 * 지정하지 않으면 시스템 관리자 전원이 받는다. 담당자 가운데 시스템 관리자가 없으면 시스템 관리자에게도 함께 간다
 * — 실행 · 적용은 관리자만 하므로, 손쓸 수 있는 사람이 모르는 실패를 만들지 않는다. 누가 받는지 화면이 그대로
 * 말한다.
 */

import { useEffect, useState } from 'react'
import { X } from 'lucide-react'

import { relayApi } from '@/modules/relay/api'
import type { Owner, OwnerCandidate } from '@/modules/relay/api'
import { ErrorNotice } from '@/shared/components/ErrorNotice'
import { SearchablePicker } from '@/shared/components/SearchablePicker'
import { Button } from '@/shared/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/shared/components/ui/dialog'

/** 검색어를 치는 동안 글자마다 묻지 않게 기다리는 때(밀리초). */
const TYPING = 200

/** 알림이 누구에게 가나 — 담당자의 이름 뒤에 붙는 한 마디. 담당자만 받으면 빈 글. */
export function alsoTold(owners: Pick<Owner, 'active' | 'admin'>[]): string {
  const able = owners.filter((one) => one.active)
  if (able.length === 0) return '시스템 관리자 전원에게 알림'
  return able.some((one) => one.admin) ? '' : '시스템 관리자에게도 함께 알림'
}

export function OwnersLine({
  slug,
  owners,
  admin,
  onChanged,
}: {
  slug: string
  owners: Owner[]
  admin: boolean
  onChanged: () => void
}) {
  const [open, setOpen] = useState(false)
  const also = alsoTold(owners)
  return (
    <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
      {owners.length === 0 && <span className="text-muted-foreground">미지정</span>}
      {owners.map((one) => (
        <span key={one.id}>
          {one.name}
          {one.department && <span className="text-muted-foreground ml-1 text-xs">{one.department}</span>}
          {!one.active && <span className="ml-1 text-xs text-amber-700 dark:text-amber-400">정지된 계정</span>}
        </span>
      ))}
      {also && <span className="text-muted-foreground text-xs">({also})</span>}
      {admin && (
        <Button size="sm" variant="outline" className="h-6 px-2 text-xs" onClick={() => setOpen(true)}>
          담당자 변경
        </Button>
      )}
      {open && (
        <OwnersDialog
          slug={slug}
          owners={owners}
          onClose={() => setOpen(false)}
          onSaved={() => {
            setOpen(false)
            onChanged()
          }}
        />
      )}
    </span>
  )
}

function OwnersDialog({
  slug,
  owners,
  onClose,
  onSaved,
}: {
  slug: string
  owners: Owner[]
  onClose: () => void
  onSaved: () => void
}) {
  const [chosen, setChosen] = useState<{ id: string; name: string; hint: string }[]>(() =>
    owners.map((one) => ({ id: one.id, name: one.name, hint: one.active ? one.department : '정지된 계정' })),
  )
  const [query, setQuery] = useState('')
  const [found, setFound] = useState<{ people: OwnerCandidate[]; total: number }>({ people: [], total: 0 })
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<Error | null>(null)
  const fail = (caught: unknown) =>
    setError(caught instanceof Error ? caught : new Error('알 수 없는 오류'))

  // 계정은 수백 명일 수 있어 서버가 찾는다 — 앞 검색의 답이 늦게 와서 지금 것을 덮지 않게 한다.
  useEffect(() => {
    let current = true
    setLoading(true)
    const timer = setTimeout(() => {
      relayApi
        .ownerCandidates(query)
        .then((got) => current && setFound(got))
        .catch((caught: unknown) => current && fail(caught))
        .finally(() => current && setLoading(false))
    }, query ? TYPING : 0)
    return () => {
      current = false
      clearTimeout(timer)
    }
  }, [query])

  const add = (id: string) => {
    const one = found.people.find((person) => person.id === id)
    if (one) setChosen((before) => [...before, { id, name: one.name, hint: one.login }])
  }

  async function save() {
    setBusy(true)
    setError(null)
    try {
      await relayApi.putOwners(slug, chosen.map((one) => one.id))
      onSaved()
    } catch (caught) {
      fail(caught)
      setBusy(false)
    }
  }

  return (
    <Dialog open onOpenChange={(open) => !open && !busy && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>담당자 변경</DialogTitle>
          <DialogDescription>
            이 파이프라인의 실행 실패 · 중단 · 지연, 적용 대기, 전송 보류, 대상 불일치 알림을 받을 사람입니다.
            지정하면 시스템 관리자 전원 대신 담당자에게 알립니다. 담당자 중 시스템 관리자가 없으면 시스템
            관리자에게도 함께 알립니다. 실행과 적용의 권한은 변경되지 않습니다.
          </DialogDescription>
        </DialogHeader>

        <ul className="divide-y rounded-md border" aria-label="담당자">
          {chosen.length === 0 && (
            <li className="text-muted-foreground px-3 py-2 text-sm">
              담당자가 없습니다. 시스템 관리자 전원에게 알립니다.
            </li>
          )}
          {chosen.map((one) => (
            <li key={one.id} className="flex items-center gap-2 px-3 py-1.5 text-sm">
              <span className="min-w-0 flex-1 truncate">
                {one.name}
                {one.hint && <span className="text-muted-foreground ml-1.5 text-xs">{one.hint}</span>}
              </span>
              <Button
                size="icon"
                variant="ghost"
                className="size-7"
                aria-label={`${one.name} 제외`}
                onClick={() => setChosen((before) => before.filter((other) => other.id !== one.id))}
              >
                <X className="size-4" />
              </Button>
            </li>
          ))}
        </ul>

        <SearchablePicker
          value={null}
          onChange={add}
          ariaLabel="담당자 추가"
          placeholder="담당자 추가"
          searchPlaceholder="이름 또는 로그인 아이디로 검색"
          emptyText="일치하는 계정 없음"
          onQueryChange={setQuery}
          loading={loading}
          total={found.total}
          options={found.people.map((one) => ({
            value: one.id,
            label: one.name,
            hint: one.login,
            disabledReason: chosen.some((other) => other.id === one.id)
              ? '추가됨'
              : one.active
                ? undefined
                : '사용할 수 없는 계정',
          }))}
        />

        <ErrorNotice error={error} />

        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={busy}>
            취소
          </Button>
          <Button onClick={() => void save()} disabled={busy}>
            {busy ? '저장 중…' : '저장'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
