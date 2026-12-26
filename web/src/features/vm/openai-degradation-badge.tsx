import type { Vm } from '@/types/panel-vm'
import { ImageIcon } from 'lucide-react'
import { cn } from '@/lib/utils'
import { isCodexVm } from '@/lib/vm-kind'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { nativeRoutingLabel } from './native-route'
import {
  DEGRADATION_TONE,
  RESTRICTED_CLEARED_TEXT,
  historyVerdict,
} from './openai-degradation-state'
import { degradationTooltip } from './openai-degradation-tooltip'

export { nativeRoutingLabel } from './native-route'

export function OpenAiDegradationBadge({
  vm,
  compact = false,
  className,
}: {
  vm: Vm
  compact?: boolean
  className?: string
}) {
  if (!isCodexVm(vm)) return null
  const deg = vm.openai_degradation ?? null
  const native = deg && nativeRoutingLabel(deg)
  const changed =
    deg?.native_observation?.state === 'ready' &&
    deg.native_observation.latest?.rerouted
  // Routing alert colors must never set the independent scheduler restriction.
  const verdict = historyVerdict(deg)
  const key = native && !deg?.restricted ? 'unknown' : verdict.key
  const count = deg?.consecutive_degraded ?? 0
  const threshold = deg?.degraded_threshold
  const showCount =
    threshold != null && (key === 'restricted' || key === 'degraded')
  const restrictedCleared =
    key === 'restricted' &&
    count === 0 &&
    deg?.restricted_reason !== 'manual_pelican_degraded'

  return (
    <>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type='button'
            data-openai-degradation={key}
            data-native-model-rerouted={changed ? 'true' : undefined}
            data-openai-degraded-restricted={
              key === 'restricted' ? 'true' : undefined
            }
            className={cn(
              'relative z-[1] inline-flex shrink-0 cursor-help items-center gap-1 rounded-full border font-semibold whitespace-nowrap outline-none',
              'focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background',
              compact
                ? 'px-1.5 py-0 text-[10.5px] leading-[1.5]'
                : 'px-2 py-0.5 text-xs',
              DEGRADATION_TONE[native?.tone ?? key],
              className
            )}
          >
            {native?.label ?? verdict.label}
            {native?.metric && !compact && (
              <span className='font-mono font-normal'>· {native.metric}</span>
            )}
            {showCount && !native ? (
              <span className='font-medium tabular-nums opacity-90'>
                · <span data-count-prefix=''>历史计数 </span>
                {count}/{threshold}
              </span>
            ) : null}
          </button>
        </TooltipTrigger>
        <TooltipContent className='max-w-xs whitespace-pre-line'>
          {native?.tip ?? degradationTooltip(deg)}
        </TooltipContent>
      </Tooltip>
      {key === 'restricted' && deg?.suspected_recovered === true ? (
        <span
          data-openai-suspected-recovered='true'
          title='后台或指纹检测已通过（疑似恢复），人工限制不会自动解限，确认后可手动恢复'
          className={cn(
            'inline-flex shrink-0 items-center gap-1 rounded-full border border-emerald-500/40 bg-emerald-500/15 font-semibold whitespace-nowrap text-emerald-800 dark:text-emerald-300',
            compact
              ? 'px-1.5 py-0 text-[10.5px] leading-[1.5]'
              : 'px-2 py-0.5 text-[11px]'
          )}
        >
          疑似恢复
        </span>
      ) : null}
      {key === 'restricted' && deg?.image_key_available === true ? (
        <span
          data-openai-image-key='true'
          title='受限期间常规密钥不调度，生图专属密钥仍可调用该账号'
          className={cn(
            'inline-flex shrink-0 items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/10 font-medium whitespace-nowrap text-sky-800 dark:text-sky-300',
            compact
              ? 'px-1.5 py-0 text-[10.5px] leading-[1.5]'
              : 'px-2 py-0.5 text-[11px]'
          )}
        >
          <ImageIcon className='size-3' aria-hidden='true' />
          生图可用
        </span>
      ) : null}
      {restrictedCleared && !compact ? (
        <span
          data-openai-restricted-cleared='true'
          className='text-[11px] text-amber-800 dark:text-amber-300'
        >
          {RESTRICTED_CLEARED_TEXT}
        </span>
      ) : null}
    </>
  )
}
