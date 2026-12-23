/**
 * 실행 주기의 입력란 — 정의 편집과 새 연결이 같은 것을 쓴다. 두 벌로 두면 한쪽에만 새 칸이 생긴다.
 *
 * 값은 정의의 `schedule` 그대로다(없으면 수동). 방식(수동 · 시각 지정 · N분마다)을 고르고, 시각은 여럿을,
 * 요일은 안 고르면 매일로 읽는다. 모양을 바꾸는 규칙은 `definitionEdit` 에 있다(시험이 거기를 본다).
 */

import { Plus, X } from 'lucide-react'

import { scheduleKindOf, textOf, timesOf, WEEKDAYS, weekdaysOf, withSchedule, withScheduleDay } from '@/modules/relay/definitionEdit'
import type { ScheduleKind } from '@/modules/relay/definitionEdit'
import { Button } from '@/shared/components/ui/button'
import { Input } from '@/shared/components/ui/input'

const SELECT = 'border-input bg-background h-8 rounded-md border px-2 text-sm'

/** 방식을 바꾼 때의 첫 값. */
const FIRST: Record<ScheduleKind, string> = { manual: '', daily: '01:00', every: '60' }

/** 요일 일곱 — `label` 은 이름의 머리(「실행 요일」 · 「대조 요일」). */
export function WeekdayChecks({
  label,
  chosen,
  onToggle,
}: {
  label: string
  chosen: string[]
  onToggle: (day: string, on: boolean) => void
}) {
  return WEEKDAYS.map(([day, name]) => (
    <label key={day} className="flex items-center gap-1 text-sm">
      <input
        type="checkbox"
        aria-label={`${label} ${name}`}
        checked={chosen.includes(day)}
        onChange={(event) => onToggle(day, event.target.checked)}
      />
      {name}
    </label>
  ))
}

export function ScheduleInput({
  schedule,
  onChange,
}: {
  schedule: unknown
  onChange: (next: Record<string, unknown> | undefined) => void
}) {
  const kind = scheduleKindOf(schedule)
  const times = timesOf(schedule)
  const putTimes = (next: string[]) => onChange(withSchedule(schedule, 'daily', next))
  return (
    <span className="block space-y-1.5">
      <span className="flex flex-wrap items-center gap-2">
        <select
          aria-label="실행 주기"
          className={SELECT}
          value={kind}
          onChange={(event) => {
            const next = event.target.value as ScheduleKind
            onChange(withSchedule(schedule, next, FIRST[next]))
          }}
        >
          <option value="manual">수동</option>
          <option value="daily">시각 지정</option>
          <option value="every">N분마다</option>
        </select>
        {kind === 'daily' && (
          <>
            {times.map((time, index) => (
              <span key={index} className="flex items-center">
                <Input
                  aria-label={`실행 시각 ${index + 1}`}
                  type="time"
                  className="h-8 w-32"
                  value={time}
                  onChange={(event) => putTimes(times.map((one, at) => (at === index ? event.target.value : one)))}
                />
                {times.length > 1 && (
                  <Button
                    size="icon"
                    variant="ghost"
                    className="size-8"
                    aria-label={`실행 시각 ${index + 1} 삭제`}
                    onClick={() => putTimes(times.filter((_one, at) => at !== index))}
                  >
                    <X className="size-4" />
                  </Button>
                )}
              </span>
            ))}
            <Button size="sm" variant="outline" onClick={() => putTimes([...times, ''])}>
              <Plus className="size-4" />
              시각 추가
            </Button>
          </>
        )}
        {kind === 'every' && (
          <Input
            aria-label="분 간격"
            className="h-8 w-24 font-mono text-xs"
            value={textOf((schedule as Record<string, unknown>).every_minutes)}
            onChange={(event) => onChange(withSchedule(schedule, 'every', event.target.value))}
          />
        )}
      </span>
      {kind !== 'manual' && (
        <span className="flex flex-wrap items-center gap-2">
          <WeekdayChecks
            label="실행 요일"
            chosen={weekdaysOf(schedule)}
            onToggle={(day, on) => onChange(withScheduleDay(schedule, day, on))}
          />
          <span className="text-muted-foreground text-xs">요일을 선택하지 않으면 매일 실행</span>
        </span>
      )}
    </span>
  )
}
