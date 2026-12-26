import type { PoolAvailabilityState } from '@/types/panel-pools'
import type { Vm } from '@/types/panel-vm'
import { isCodexVm } from '@/lib/vm-kind'
import {
  availabilityStateOf,
  isRestrictedSchedule,
  vmManuallyOff,
} from '@/lib/vm-status'
import { degradationKey } from './openai-degradation-state'

// All views and the sort order use the same verified snapshot and notification pair.
export {
  vmWindows,
  codexWindowMode,
  codexWindowEvidence,
  type WindowKey,
  type WindowReadout,
  type CodexWindowMode,
} from './vm-windows'

/**
 * 顶层二态分区（可用 / 不可用）：
 * 受限（会话占位已满 / 429 / 额度触线 / 冷却 / 熔断 / 休息时段）保留在「可用」内自动沉底，不拆独立区。
 */
export type VmZone = PoolAvailabilityState

/** 看板按三态计数：「可用」再分出受限。 */
export const VM_STATES = {
  normal: { label: '正常', tone: 'ok' },
  restricted: { label: '受限', tone: 'warn' },
  unavailable: { label: '不可用', tone: 'bad' },
} as const
export type VmListState = keyof typeof VM_STATES
/** `focus` = 需关注，跨「受限」和「不可用」两档，见 `needsAttention`。 */
export type VmZoneFilter = VmZone | VmListState | 'all' | 'focus'

export function zoneOf(vm: Vm): VmZone {
  return availabilityStateOf(vm)
}

/**
 * Codex 账号按插件确认的降级或受限状态分档，单次信号不参与分档。
 * 只影响列表分档，不改 `isRestrictedSchedule`：未受限的降智账号实际仍可调度。
 */
export function openAiDegradedState(vm: Vm): 'restricted' | 'degraded' | null {
  if (!isCodexVm(vm)) return null
  const key = degradationKey(vm.openai_degradation ?? null)
  return key === 'restricted' || key === 'degraded' ? key : null
}

/** 「正常」只给没降智、完全可用的账号；不可用优先于降智。 */
export function vmListState(vm: Vm): VmListState {
  if (zoneOf(vm) === 'unavailable') return 'unavailable'
  return isRestrictedSchedule(vm) || openAiDegradedState(vm)
    ? 'restricted'
    : 'normal'
}

/** 需关注：受限，或者不可用且要人处理。运维自己关掉的不算。 */
export function needsAttention(vm: Vm): boolean {
  const state = vmListState(vm)
  return (
    state === 'restricted' || (state === 'unavailable' && !vmManuallyOff(vm))
  )
}

export function matchesZone(vm: Vm, filter: VmZoneFilter): boolean {
  if (filter === 'all') return true
  if (filter === 'focus') return needsAttention(vm)
  return zoneOf(vm) === filter || vmListState(vm) === filter
}

/** 已用换算成剩余。上游会给超过 100% 的已用，剩余最少是 0。 */
export function leftPct(used: number): number {
  return Math.max(0, Math.min(100, 100 - used))
}

/** GPT 的会话窗口会在请求结束后保留，不能用 session_active 代替在途请求。 */
export function rackCapacity(vm: Vm) {
  if (!vm.gemini && isCodexVm(vm)) {
    const max = vm.max_concurrency
    if (max == null || !Number.isSafeInteger(max) || max <= 0) return null
    const n = vm.inflight
    const used = n != null && Number.isSafeInteger(n) && n >= 0 ? n : null
    return { kind: 'codex' as const, used, max }
  }
  if (vm.seats_max == null) return null
  return {
    kind: vm.gemini ? ('gemini' as const) : ('claude' as const),
    used:
      vm.gemini && vm.seats_used == null ? null : Number(vm.seats_used) || 0,
    max: vm.seats_max,
  }
}
