import type { OpenAiDegradationState } from '@/types/panel-vm'
import { fmtAgo } from '@/lib/format'
import { nativeRoutingLabel } from '@/features/vm/native-route'
import { DEGRADATION_TONE } from '@/features/vm/openai-degradation-state'

export function NativeObservationCell({
  state,
  status,
}: {
  state?: OpenAiDegradationState | null
  status: 'pending' | 'success' | 'error'
}) {
  if (status === 'pending') return <span>读取中</span>
  if (status === 'error') return <span>状态暂不可用</span>
  const native = state?.native_observation
  const view = state && nativeRoutingLabel(state)
  if (!native || !view) return <span>无进程数据</span>
  const latest = native.state === 'ready' ? native.latest : null
  const change =
    native.state === 'ready'
      ? latest?.rerouted
        ? latest
        : native.last_reroute
      : null

  return (
    <div
      className='flex min-w-0 flex-col gap-0.5 text-xs [overflow-wrap:anywhere]'
      title={view.tip}
    >
      <span
        className={
          'w-fit rounded-md border px-1.5 py-0.5 font-medium ' +
          DEGRADATION_TONE[view.tone]
        }
      >
        {view.label}
        {view.metric && ' · ' + view.metric}
      </span>
      {view.latestLabel && (
        <span className='font-medium'>最近一次 · {view.latestLabel}</span>
      )}
      {latest && (
        <span className='text-muted-foreground'>
          {latest.response_model
            ? '返回 ' + latest.response_model + ' · '
            : latest.reported
              ? '报告 ' + latest.reported + ' · '
              : ''}
          {fmtAgo(new Date(latest.at_ms).toISOString())}
        </span>
      )}
      {view.recent && (
        <span className='text-muted-foreground tabular-nums'>
          {view.recent}
        </span>
      )}
      {change?.rerouted && change.to_model && (
        <span className='text-muted-foreground'>
          {latest?.rerouted ? '改派 ' : '上次改派 '}
          {change.from_model || '未知'} → {change.to_model}
          {!latest?.rerouted &&
            ' · ' + fmtAgo(new Date(change.at_ms).toISOString())}
        </span>
      )}
    </div>
  )
}
