import type { Vm } from '@/types/panel-vm'
import { fmtCountdown } from '@/lib/format'
import { useNow } from '@/hooks/use-now'

function remaining(ms: number) {
  return ms <= 60_000 ? Math.ceil(ms / 1000) + 's' : fmtCountdown(ms)
}

// Use one shared second clock only for rows with a live deadline. The normal
// list and card clocks can stay at their much slower quota refresh interval.
export function useNativeRuntime(vm: Vm) {
  const runtime = vm.native_runtime
  const coolUntil = runtime?.cooldown_until_ms ?? 0
  const toolUntil = runtime?.tool_expires_ms ?? 0
  const now = useNow(1000, Boolean(coolUntil || toolUntil))
  const reason = runtime?.cooldown_reason
  const cooldown =
    reason === 'native_rate_limited'
      ? '限额冷却'
      : reason === 'server_is_overloaded'
        ? '过载冷却'
        : null
  const count = runtime?.pending_tools ?? 0
  return {
    cooling: cooldown && coolUntil > now ? cooldown : null,
    coolTime: cooldown && coolUntil > now ? remaining(coolUntil - now) : null,
    pending: count > 0 && toolUntil > now ? count + ' 个工具待回传' : null,
    toolTime: count > 0 && toolUntil > now ? remaining(toolUntil - now) : null,
  }
}
