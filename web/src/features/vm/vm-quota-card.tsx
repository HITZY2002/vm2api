import type { ReactNode } from 'react'
import type { Vm } from '@/types/panel-vm'
import { Activity, Clock3 } from 'lucide-react'
import { expiresAtToMs, fmtResetClock, resetCountdown } from '@/lib/fable-status'
import { fmtAgo, fmtNum, fmtUsd } from '@/lib/format'
import { cn } from '@/lib/utils'
import { isCodexVm } from '@/lib/vm-kind'
import { restrictionBadgeText, unavailableReasonLabel } from '@/lib/vm-status'
import { describeCodexCredits } from './openai-credits'
import { OpenAiDegradationBadge } from './openai-degradation-badge'
import { UsageMeter, riskFg } from './usage-meter'
import { useNativeRuntime } from './use-native-runtime'
import { VM_STATES, vmListState } from './vm-rack-model'
import { googleReadings, ListPlan } from './vm-vendor-fields'
import {
  codexWindowMeterLabel,
  vmWindows,
  type WindowReadout,
} from './vm-windows'

function WindowSources({
  windows,
  now,
}: {
  windows: WindowReadout[]
  now: number
}) {
  const values = windows
    .filter((w) => w.source && (w.pct != null || w.provisionalZero))
    .map((w) => {
      const at = w.sampledAt ? new Date(w.sampledAt).toISOString() : null
      const label = w.source === 'app-server' ? '官方通知' : '额度快照'
      const age = at ? fmtAgo(at, now) : '时间未知'
      return { key: w.key, source: w.source, at, label, age }
    })
  if (!values.length) return null
  const combined =
    values.length === windows.length &&
    values.every((x) => x.source === values[0].source && x.at === values[0].at)
  return (
    <div
      className='flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground tabular-nums'
      aria-label='额度读数来源'
    >
      {(combined ? values.slice(0, 1) : values).map((v) => (
        <span
          key={v.key}
          data-quota-source={v.source}
          className='whitespace-nowrap'
          title={
            (v.source === 'app-server'
              ? 'App Server 额度通知接收时间，可能晚于实际采样。有效额度会同步用于调度'
              : '网关额度快照') +
            (v.at ? ' · ' + new Date(v.at).toLocaleString() : '')
          }
        >
          {!combined && v.key.toUpperCase() + ' '}
          {v.label} · {v.at ? <time dateTime={v.at}>{v.age}</time> : v.age}
        </span>
      ))}
    </div>
  )
}

// A window can block a request on its own. A stale or undated snapshot
// cannot prove that the account is currently out of quota.
function fullWindows(windows: WindowReadout[], now: number) {
  return windows.filter((w) =>
    (w.key === '5h' || w.key === '7d') && w.pct === 100 && expiresAtToMs(w.reset) > now
  )
}

function quotaNotice(windows: WindowReadout[], now: number) {
  const full = fullWindows(windows, now)
  if (!full.length) return null
  if (full.length === 2) return '5 小时和 7 天额度均已用尽，需等待两个窗口重置。'
  const short = full[0].key === '5h'
  const other = windows.find((w) => w.key === (short ? '7d' : '5h'))
  const label = short ? '5 小时' : '7 天'
  if (other?.pct != null && other.pct < 100 && expiresAtToMs(other.reset) > now) {
    return label + '额度已用尽，' + (short ? '7 天' : '5 小时') + '窗口的余额不能抵扣。'
  }
  return label + '额度已用尽，等待该窗口重置。'
}

function usedPercent(value: number) {
  if (value < 100 && value >= 99.5) return '<100%'
  if (value > 0 && value < 0.5) return '<1%'
  return Math.round(value) + '%'
}

export function CardWindows({ vm, now }: { vm: Vm; now: number }) {
  const windows: WindowReadout[] = vm.gemini
    ? googleReadings(vm, now).map(({ key, label, remainingPct }) => ({
        key,
        label,
        pct: remainingPct == null ? null : 100 - remainingPct,
        reset: null,
        note: null,
      }))
    : vmWindows(vm, now)
  if (!windows.length)
    return <p className='py-2 text-xs text-muted-foreground'>暂无用量窗口</p>
  const message = isCodexVm(vm) && quotaNotice(windows, now)
  const meters = windows.map((w) => {
    const pct = w.pct
    const reset = vm.has_token && resetCountdown(w.reset, now)
    const clock = fmtResetClock(w.reset)
    const name =
      vm.gemini || w.key === 'fable'
        ? w.label + ' 已用'
        : codexWindowMeterLabel(w.key, w.windowMinutes)
    return (
      <div
        key={w.key}
        className='grid min-w-0 gap-1.5 text-xs'
        data-quota-window={w.key}
      >
        <div className='flex min-w-0 items-baseline gap-2'>
          <span className='truncate font-medium' title={name}>
            {name}
          </span>
          <strong
            className={cn(
              'shrink-0 tabular-nums',
              pct == null ? 'text-muted-foreground' : riskFg(pct)
            )}
          >
              {w.note || (pct == null ? '—' : usedPercent(pct))}
          </strong>
          {w.provisionalZero && (
            <span
              title='快照记录后已有模型响应，当前用量和重置时间待确认。'
              className='ms-auto text-end text-[11px] text-[var(--status-warn)]'
            >
              快照 0% · 此后有响应
            </span>
          )}
          {reset && (
            <span
              className='ms-auto shrink-0 text-[11px] text-muted-foreground tabular-nums'
              title={clock ? '重置于 ' + clock : undefined}
            >
              {reset === '已过重置' ? '待刷新' : reset + ' 后重置'}
            </span>
          )}
        </div>
        {pct != null ? (
          <UsageMeter value={pct} ticks={false} size='md' />
        ) : (
          <div className='h-2 rounded-full bg-muted' aria-hidden />
        )}
      </div>
    )
  })
  return (
    <>
      {meters}
      <WindowSources windows={windows} now={now} />
      {message && (
        <p className='text-xs leading-5 text-[var(--status-warn)]' data-quota-exhausted>
          {message}
        </p>
      )}
    </>
  )
}

export function VmQuotaCard({
  vm,
  now,
  children,
}: {
  vm: Vm
  now: number
  children: ReactNode
}) {
  const state = vmListState(vm)
  const observation = vm.openai_degradation?.native_observation
  const sampleTime =
    observation?.state === 'ready' ? observation.latest?.at_ms : null
  const { tone, label } = VM_STATES[state]
  const runtime = useNativeRuntime(vm)
  const { pending, toolTime } = runtime
  const cooling = runtime.cooling && runtime.cooling + ' · ' + runtime.coolTime
  const normal = state === 'normal'
  const exhausted = isCodexVm(vm) && fullWindows(vmWindows(vm, now), now).length > 0
  const warning = cooling || (exhausted ? '额度触顶' : null)
  const reason =
    state === 'unavailable'
      ? vm.unschedulable_text ||
        vm.unavailable_reasons?.map(unavailableReasonLabel).join(' / ')
      : restrictionBadgeText(vm)
  const credits =
    isCodexVm(vm) && vm.codex_credits ? describeCodexCredits(vm, now) : null
  const today = [
    ['今日请求', vm.today_requests?.toLocaleString('en-US') ?? '—'],
    ['今日 Token', vm.today_tokens == null ? '—' : fmtNum(vm.today_tokens)],
    ['今日费用', vm.today_cost == null ? '—' : fmtUsd(vm.today_cost, 2)],
  ]
  return (
    <>
      <div className='flex min-w-0 items-center gap-2'>{children}</div>
      <div className='mt-2 flex flex-wrap items-center gap-2 text-xs'>
        <span
          title={reason || undefined}
          className='inline-flex items-center gap-1.5 font-medium'
          style={{
            color: 'var(--status-' + (normal && warning ? 'warn' : tone) + ')',
          }}
        >
          <i className='size-1.5 rounded-full bg-current' />
          {normal ? (warning ?? '可调度') : label}
        </span>
        <ListPlan vm={vm} />
        {credits && (
          <span className='text-muted-foreground' title={credits.statusText}>
            {credits.balanceText}
          </span>
        )}
        <div
          className='ms-auto flex items-center gap-1.5 text-muted-foreground tabular-nums'
          title='在途请求 / 排队请求'
        >
          <Activity aria-hidden className='size-3.5' />
          <span className='sr-only'>在途</span>
          {vm.inflight ?? '—'}
          <Clock3 aria-hidden className='ms-1 size-3.5' />
          <span className='sr-only'>排队</span>
          {vm.queue_depth ?? '—'}
        </div>
      </div>
      {isCodexVm(vm) && (
        <div className='mt-2 flex flex-wrap items-center gap-1.5'>
          <OpenAiDegradationBadge vm={vm} />
          {sampleTime != null &&
            sampleTime > 0 &&
            sampleTime <= now + 300000 && (
              <time
                className='ms-auto text-[11px] text-muted-foreground tabular-nums'
                dateTime={new Date(sampleTime).toISOString()}
                title='最近一次模型路由观测'
              >
                路由 · {fmtAgo(new Date(sampleTime).toISOString(), now)}
              </time>
            )}
        </div>
      )}
      {((!normal && cooling) || pending) && (
        <div className='mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-xs text-[var(--status-warn)] tabular-nums'>
          {!normal && cooling && <span>{cooling}</span>}
          {pending && (
            <span title='待客户端回传的工具调用。切换控制器可能中断这些调用。'>
              {pending} · 最早 {toolTime} 后到期
            </span>
          )}
        </div>
      )}
      {reason && reason !== label && (
        <p
          className='mt-1 truncate text-xs text-muted-foreground'
          title={reason}
        >
          {reason}
        </p>
      )}
      <div
        className='grid flex-1 content-start gap-3 py-4'
        aria-label='用量窗口'
      >
        <CardWindows vm={vm} now={now} />
      </div>
      <dl className='grid grid-cols-3 gap-2 border-t pt-3 text-xs tabular-nums'>
        {today.map(([title, value]) => (
          <div key={title} className='min-w-0 last:text-end nth-2:text-center'>
            <dt className='text-[11px] text-muted-foreground'>{title}</dt>
            <dd className='mt-0.5 truncate text-sm font-semibold' title={value}>
              {value}
            </dd>
          </div>
        ))}
      </dl>
    </>
  )
}
