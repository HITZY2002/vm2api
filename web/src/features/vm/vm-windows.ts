import type { Vm } from '@/types/panel-vm'
import { expiresAtToMs } from '@/lib/fable-status'
import { pct } from '@/lib/format'
import { isCodexVm } from '@/lib/vm-kind'
import { fableRow } from '@/features/vm/usage-meter'

export type WindowKey = '5h' | '7d' | 'fable' | (string & {})

/** 只描述额度占用；费用与 token 走 `vmCostLedger`，两处不重复。 */
export type WindowReadout = {
  key: WindowKey
  label: string
  /** null = 未探测（或无凭证）；note 非空时也为 null（Fable 拒 / 满）。 */
  pct: number | null
  note: string | null
  reset: unknown
  windowMinutes?: number | null
  source?: 'snapshot' | 'app-server'
  sampledAt?: number
  provisionalZero?: boolean
}

export function codexWindowMeterLabel(
  id: string,
  windowMinutes?: number | null
): string {
  const m = id.match(/^(\d+)([mhd])$/)
  if (m) {
    const unit = m[2] === 'd' ? '天' : m[2] === 'h' ? '小时' : '分钟'
    return `${m[1]} ${unit}已用`
  }
  if (windowMinutes != null && windowMinutes > 0) {
    if (windowMinutes > 1440 && windowMinutes % 1440 === 0) {
      return `${windowMinutes / 1440} 天已用`
    }
    if (windowMinutes % 60 === 0) {
      return `${windowMinutes / 60} 小时已用`
    }
    return `${windowMinutes} 分钟已用`
  }
  return `${id} 已用`
}

/** 快看与详情按服务端实际周期取前两个窗口；单周号与自定义窗口只展示实际存在的窗口，不补空位。 */
export function summaryWindows(vm: Vm, now: number) {
  const windows = vmWindows(vm, now).filter((w) => w.key !== 'fable')
  if (
    codexWindowMode(vm, now || Date.now()) !== 'standard' &&
    windows.length > 0
  ) {
    return windows.slice(0, 2).map((window) => ({
      key: window.key,
      label: codexWindowMeterLabel(window.key, window.windowMinutes),
      window,
    }))
  }
  return [0, 1].map((index) => {
    const window = windows[index]
    return {
      key: window?.key ?? `missing-${index}`,
      label: window
        ? codexWindowMeterLabel(window.key, window.windowMinutes)
        : '次窗口',
      window,
    }
  })
}

function clampCodexPercent(value: unknown): number | null {
  if (value == null || value === '') return null
  const n = Number(value)
  if (!Number.isFinite(n)) return null
  return Math.max(0, Math.min(100, n))
}

function hasFiniteNumber(value: unknown): boolean {
  if (value == null || value === '') return false
  return Number.isFinite(Number(value))
}

function hasResetValue(value: unknown): boolean {
  if (value == null) return false
  if (typeof value === 'string') return value.trim().length > 0
  if (typeof value === 'number') return Number.isFinite(value) && value > 0
  return Boolean(value)
}

function hasCodexStandardWindowData(vm: Vm, key: '5h' | '7d'): boolean {
  const rows = vm.codex_usage?.windows
  const row = Array.isArray(rows) ? rows.find((w) => w?.id === key) : undefined
  const ratio =
    vm.codex_usage?.quota?.[`utilization_${key}`] ?? vm[`utilization_${key}`]
  const reset =
    row?.reset_at ??
    vm.codex_usage?.quota?.[`reset_${key}`] ??
    vm[`reset_${key}`]
  return (
    clampCodexPercent(row?.used_percent) != null ||
    hasFiniteNumber(ratio) ||
    hasResetValue(reset) ||
    hasFiniteNumber(row?.reset_after_seconds)
  )
}

export type CodexWindowMode = 'custom' | 'weekly_only' | 'standard'

/** 仅有 5H 或尚无读数时，列表保留两格，但概况不能据此确认双窗口。 */
export function codexWindowEvidence(
  vm: Vm,
  now = Date.now()
): CodexWindowMode | 'unconfirmed' {
  const rows = vm.codex_usage?.windows
  if (
    Array.isArray(rows) &&
    rows.some((w) => w?.id && w.id !== '5h' && w.id !== '7d')
  ) {
    return 'custom'
  }
  // A previous weekly-only poll must not hide a real new five-hour reading.
  // An actual custom duration remains authoritative, including a 24h plan.
  if (!hasCodexStandardWindowData(vm, '7d') && !nativeReading(vm, '7d', now))
    return 'unconfirmed'
  return hasCodexStandardWindowData(vm, '5h') || nativeReading(vm, '5h', now)
    ? 'standard'
    : 'weekly_only'
}

/**
 * 判定 Codex 槽位的窗口展示形态（各列表、详情、额度面板共用）：
 * - `'custom'`：含非 5h/7d 的自定义周期（如 24h），按实际窗口展示；
 * - `'weekly_only'`：仅探测到 7d 有数据、5h 无数据（如 pro/prolite 单周号），只展示 7d；
 * - `'standard'`：双窗口（5h + 7d）、仅 5h 有数据，或 5h/7d 均未探测的新账号，保持 5h + 7d 两格。
 */
export function codexWindowMode(vm: Vm, now = Date.now()): CodexWindowMode {
  if (!isCodexVm(vm)) return 'standard'
  const evidence = codexWindowEvidence(vm, now)
  return evidence === 'unconfirmed' ? 'standard' : evidence
}

function nativeReading(vm: Vm, key: '5h' | '7d', now: number) {
  const w = vm.native_runtime?.windows?.[key]
  if (!w || !vm.has_token || !isCodexVm(vm)) return null
  const span = (key === '5h' ? 300 : 10080) * 60_000
  if (
    !Number.isSafeInteger(w.at_ms) ||
    w.at_ms < 1e12 ||
    w.at_ms > now + 300_000 ||
    !Number.isSafeInteger(w.reset_at_ms) ||
    w.reset_at_ms <= Math.max(w.at_ms, now) ||
    w.reset_at_ms > w.at_ms + span + 300_000 ||
    !Number.isFinite(w.used_percent) ||
    w.used_percent < 0 ||
    w.used_percent > 100
  )
    return null
  return w
}

// Source changes are atomic per window. Do not combine a new percentage with
// the previous period's reset, replace unknown-age values, or edit the VM.
function withNativeQuota(
  vm: Vm,
  key: '5h' | '7d',
  row: WindowReadout,
  now: number
): WindowReadout {
  if (!vm.native_runtime || !vm.has_token || !isCodexVm(vm)) return row
  const stamp = vm.native_runtime.snapshot?.[key]
  const live = nativeReading(vm, key, now)
  const reset = expiresAtToMs(row.reset)
  const incoming = live?.at_ms ?? 0
  const newPeriod = reset > 0 && reset <= now && incoming >= reset
  const held = Math.max(stamp?.used_ms ?? 0, stamp?.reset_ms ?? 0)
  // Tool callbacks sometimes release delayed notifications. Their timestamp is
  // the receipt time. A later receipt alone cannot prove a same-window drop.
  const compatiblePeriod =
    !reset || (live && Math.abs(live.reset_at_ms - reset) < 60_000)
  // Before the first request, an unused rolling window may be reported as
  // exactly five hours from the poll. First use can move that deadline in
  // either direction. Compare only fresh, positive, authenticated readings.
  const rollingZero =
    key === '5h' &&
    row.pct === 0 &&
    !!stamp?.used_ms &&
    Math.abs(reset - stamp.used_ms - 5 * 3600000) <= 15000
  const firstUse = rollingZero && live && live.used_percent > 0
  const advances =
    row.pct == null ||
    (!!stamp?.used_ms && live && live.used_percent >= row.pct)
  if (
    live &&
    incoming > held &&
    (newPeriod || firstUse || (advances && compatiblePeriod))
  ) {
    return {
      ...row,
      pct: live.used_percent,
      reset: live.reset_at_ms,
      note: null,
      source: 'app-server',
      sampledAt: incoming,
    }
  }
  const at = stamp?.used_ms
  if (row.pct == null) return row
  // The reset for an unused rolling window is relative to the poll. Once we
  // have seen later business activity, neither the live balance nor the actual
  // first-use reset can be inferred from that old zero. Keep its provenance.
  const obs = vm.openai_degradation?.native_observation
  const seen = obs?.state === 'ready' ? obs.latest?.at_ms : null
  if (
    rollingZero &&
    reset > now &&
    at &&
    at >= 1e12 &&
    at <= now &&
    seen != null &&
    Number.isSafeInteger(seen) &&
    seen > held &&
    seen <= now + 30_000
  ) {
    return {
      ...row,
      pct: null,
      reset: null,
      note: '待更新',
      provisionalZero: true,
      source: 'snapshot',
      sampledAt: at,
    }
  }
  return {
    ...row,
    source: 'snapshot',
    sampledAt: at && at >= 1e12 && at <= now + 300_000 ? at : undefined,
  }
}

/** 5H → 7D → Fable；Codex 若为自定义周期（如 24h）或仅探测到 7d 的单周号则只按实际窗口展示；Gemini API Key 无订阅窗口。 */
export function vmWindows(vm: Vm, now = 0): WindowReadout[] {
  if (vm.gemini?.auth_method === 'api_key') return []
  const codex = isCodexVm(vm) ? vm.codex_usage : undefined
  const nativeNow = now || Date.now()
  const mode = codexWindowMode(vm, nativeNow)
  const read = (w: WindowReadout): WindowReadout => {
    const reset = expiresAtToMs(w.reset)
    if (
      w.pct != null &&
      reset > 0 &&
      reset <= (vm.native_runtime ? nativeNow : now)
    ) {
      return {
        ...w,
        pct: null,
        reset: null,
        note: '待刷新',
        source: undefined,
        sampledAt: undefined,
      }
    }
    return w
  }
  if (mode === 'custom') {
    const rows = codex?.windows ?? []
    const distinct = new Map(rows.map((row) => [row.id || row.label, row]))
    return Array.from(distinct.values(), (w) => {
      const id = String(w.id || w.label || 'window')
      return read({
        key: id,
        label: String(w.label || id).toUpperCase(),
        pct: vm.has_token ? clampCodexPercent(w.used_percent) : null,
        note: null,
        reset:
          w.reset_at ??
          (id === '5h' ? vm.reset_5h : id === '7d' ? vm.reset_7d : null),
        windowMinutes: w.window_minutes ?? null,
      })
    })
  }
  const standardKeys: readonly ('5h' | '7d')[] =
    mode === 'weekly_only' ? ['7d'] : ['5h', '7d']
  const windows = standardKeys.map((key) => {
    const row = codex?.windows?.find((w) => w.id === key)
    const ratio =
      codex?.quota?.[`utilization_${key}`] ?? vm[`utilization_${key}`]
    const percent =
      clampCodexPercent(row?.used_percent) ??
      (ratio != null && Number.isFinite(ratio) ? pct(ratio) : null)
    return read(
      withNativeQuota(
        vm,
        key,
        {
          key,
          label: key.toUpperCase(),
          pct: vm.has_token ? percent : null,
          note: null,
          reset:
            row?.reset_at ??
            codex?.quota?.[`reset_${key}`] ??
            vm[`reset_${key}`],
          windowMinutes: row?.window_minutes ?? null,
        },
        nativeNow
      )
    )
  })
  if (vm.gemini || codex) return windows
  const fable = fableRow(vm)
  if (fable) {
    windows.push(
      read({
        key: 'fable',
        label: 'Fable',
        pct: fable.kind === 'bar' ? fable.pct : null,
        note: fable.kind === 'note' ? fable.text : null,
        reset: vm.reset_7d_oi,
      })
    )
  }
  return windows
}
