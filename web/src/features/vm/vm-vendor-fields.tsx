import type { Vm } from '@/types/panel-vm'
import { isGeminiQuotaUnprobeable } from '@/lib/gemini-account-status'
import { summarizeGeminiQuotaFamilies } from '@/lib/gemini-quota-groups'
import { cn } from '@/lib/utils'
import { claudeTier } from '@/lib/vm-status'

export function ListPlan({ vm, mobile = false }: { vm: Vm; mobile?: boolean }) {
  const { key, text } = claudeTier(vm)
  if (key === 'none') return mobile ? null : '—'
  const pro = key === 'pro' || (key === 'codex' && text.startsWith('Pro '))
  return (
    <span
      className={cn(
        'rounded px-1.5 py-1 font-semibold',
        mobile
          ? 'max-w-[60%] truncate text-[11px] @min-[920px]/vms:hidden'
          : 'inline-block max-w-full text-xs wrap-anywhere',
        key === 'max'
          ? 'bg-[color:var(--tier-max-badge-bg)] text-[color:var(--tier-max-fg)]'
          : pro
            ? 'bg-[color:var(--tier-pro-badge-bg)] text-[color:var(--tier-pro-fg)]'
            : 'bg-muted text-muted-foreground'
      )}
    >
      {text}
    </span>
  )
}

export function googleReadings(vm: Vm, now: number) {
  const env = vm.gemini
  if (
    !env ||
    env.auth_method === 'api_key' ||
    isGeminiQuotaUnprobeable(env) ||
    env.quota_status?.snapshot_state === 'stale'
  )
    return []
  return summarizeGeminiQuotaFamilies(env, now).filter(
    (family) => family.remainingPct != null
  )
}
