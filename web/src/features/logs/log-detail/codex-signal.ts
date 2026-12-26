import type { UsageLogRow } from '@/types/panel-usage-logs'

/** Older native rows marked sampling differences as quality verdicts. */
export function historicalNativeSample(row: UsageLogRow): boolean {
  return (
    row.codexDegradation?.transport === 'app-server' ||
    row.errorDetails?.codex_transport === 'app-server'
  )
}

export function hasCodexDegradation(row: UsageLogRow): boolean {
  return (
    !historicalNativeSample(row) &&
    (row.codexDegradation?.degraded === true ||
      row.errorDetails?.codex_degraded === true)
  )
}

/** 打开详情时读到的该 Codex 槽位实时降智信号计数（不是日志写入时的值）。 */
export type CodexSignalSnapshot = {
  vmId: string
  count: number
  threshold: number
  /** 该槽位当前是否受限（常规密钥不调度）。 */
  restricted: boolean
}
