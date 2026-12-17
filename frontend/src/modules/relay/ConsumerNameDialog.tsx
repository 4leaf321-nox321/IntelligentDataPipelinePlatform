/**
 * 후속 수신처의 표시 이름 변경 — 대상 SP 가 발급한 토큰의 이름 대신 지도 · 대상 목록에 보일 이름.
 *
 * 대상 SP 의 토큰은 그대로다(SP 에 이름을 바꾸는 API 가 없다 — `relay/consumers.py`). 비우고 저장하면
 * 표시 이름이 없어지고 토큰 이름이 다시 보인다. 시스템 관리자만(서버가 판정한다).
 */

import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'

import { downstreamDetailOf, relayApi } from '@/modules/relay/api'
import type { MapNode } from '@/modules/relay/api'
import { ErrorNotice } from '@/shared/components/ErrorNotice'
import { Button } from '@/shared/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/shared/components/ui/dialog'
import { Input } from '@/shared/components/ui/input'
import { Label } from '@/shared/components/ui/label'

/** 서버의 상한(`consumers.MAX_NAME`)과 같다 — SP 의 토큰 이름 상한. */
const MAX_NAME = 100

export function ConsumerNameDialog({
  node,
  onClose,
  onSaved,
}: {
  /** 이름을 바꿀 후속 수신처 마디 — null 이면 닫혀 있다. */
  node: MapNode | null
  onClose: () => void
  onSaved: () => void
}) {
  const detail = node ? downstreamDetailOf(node) : {}
  const tokenName = detail.token_name ?? ''
  const current = node && node.label !== tokenName ? node.label : ''
  const [name, setName] = useState(current)
  const [error, setError] = useState<Error | null>(null)
  const [busy, setBusy] = useState(false)

  // 다른 마디로 열리면 그 마디의 지금 이름으로 시작한다.
  useEffect(() => {
    setName(current)
    setError(null)
  }, [node?.id, current])

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!detail.server || !detail.token_id) return
    setBusy(true)
    setError(null)
    try {
      await relayApi.putConsumerName(detail.server, detail.token_id, name.trim())
      onSaved()
    } catch (caught) {
      setError(caught instanceof Error ? caught : new Error('알 수 없는 오류'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open={node !== null} onOpenChange={(open) => !open && !busy && onClose()}>
      <DialogContent>
        <form onSubmit={submit} className="space-y-4">
          <DialogHeader>
            <DialogTitle>후속 수신처 표시 이름 변경</DialogTitle>
            <DialogDescription>
              연결 지도와 [대상 인스턴스] 목록에 토큰 이름 대신 표시할 이름입니다. 대상 SP의 토큰 이름은
              변경되지 않습니다. 비워 두고 저장하면 토큰 이름으로 표시됩니다.
            </DialogDescription>
          </DialogHeader>
          <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
            <dt className="text-muted-foreground">토큰 이름</dt>
            <dd className="min-w-0 truncate font-mono">{tokenName}</dd>
            {detail.owner && (
              <>
                <dt className="text-muted-foreground">계정</dt>
                <dd className="min-w-0 truncate">{detail.owner}</dd>
              </>
            )}
            <dt className="text-muted-foreground">대상 주소</dt>
            <dd className="min-w-0 truncate font-mono">{detail.server}</dd>
          </dl>
          <div className="space-y-2">
            <Label htmlFor="consumer-name">표시 이름</Label>
            <Input
              id="consumer-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder={tokenName}
              maxLength={MAX_NAME}
              autoComplete="off"
              autoFocus
            />
          </div>
          <ErrorNotice error={error} />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose} disabled={busy}>
              취소
            </Button>
            <Button type="submit" disabled={busy}>
              {busy ? '저장 중…' : '저장'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
