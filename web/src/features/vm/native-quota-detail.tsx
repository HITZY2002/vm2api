import type { Vm } from '@/types/panel-vm'
import { useNow } from '@/hooks/use-now'
import { buildVmRecentEvents } from './detail-events'
import { useNativeRuntime } from './use-native-runtime'
import { CardWindows } from './vm-quota-card'

export function NativeRuntimeStatus({ vm }: { vm: Vm }) {
  const { cooling, coolTime, pending, toolTime } = useNativeRuntime(vm)
  if (!cooling && !pending) return null
  return (
    <span
      className='inline-flex flex-wrap gap-x-2 text-[11px] font-medium text-[var(--status-warn)] tabular-nums'
      data-native-runtime
    >
      {cooling && (
        <span>
          {cooling} · {coolTime}
        </span>
      )}
      {pending && (
        <span title='重启控制器可能会中断等待中的工具。'>
          {pending} · 最早 {toolTime} 后到期
        </span>
      )}
    </span>
  )
}

export function NativeQuotaDetail({ vm }: { vm: Vm }) {
  const now = useNow(15_000)
  const events = buildVmRecentEvents({ vm })
  return (
    <section
      className='mb-4 grid min-w-0 gap-4 rounded-xl border bg-card p-4 lg:grid-cols-2'
      aria-label='账号用量与路由'
    >
      <div className='grid min-w-0 content-start gap-3'>
        <h3 className='text-sm font-semibold'>用量窗口</h3>
        <CardWindows vm={vm} now={now} />
      </div>
      <div className='min-w-0 space-y-2'>
        <div className='flex flex-wrap items-center gap-2'>
          <h3 className='text-sm font-semibold'>路由与历史探测</h3>
          <NativeRuntimeStatus vm={vm} />
        </div>
        {events.length ? (
          <ul className='space-y-2 text-xs'>
            {events.map((item) => (
              <li className='space-y-0.5' key={item.id}>
                <div className='flex flex-wrap items-baseline justify-between gap-1'>
                  <span
                    className={
                      item.tone === 'warn' || item.tone === 'caution'
                        ? 'text-[var(--status-warn)]'
                        : undefined
                    }
                  >
                    {item.title}
                  </span>
                  <time className='text-muted-foreground tabular-nums'>
                    {item.timeText}
                  </time>
                </div>
                {item.detail && (
                  <div className='wrap-anywhere text-muted-foreground'>
                    {item.detail}
                  </div>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <p className='text-xs text-muted-foreground'>
            暂无可用路由记录。下次收到有效响应后再查看。
          </p>
        )}
      </div>
    </section>
  )
}
