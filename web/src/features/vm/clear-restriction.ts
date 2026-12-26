import type { Vm } from '@/types/panel-vm'
import { api } from '@/lib/api'
import {
  hasQualityRestriction,
  isRestrictedSchedule,
  restrictionBadgeText,
  vmCircuit,
  vmCircuitTitle,
  vmCooldown,
  vmCooldownTitle,
} from '@/lib/vm-status'
import { geminiResource } from '@/features/import/gemini-operations'
import { firstRecoverFailure, type RecoverReport } from './vm-recovery-types'

export const qualityHint =
  '清除冷却或熔断会保留质量限制。需要解除时，请到「插件 → OpenAI 降级检测」选择「手动恢复」。'

export function recoveryHint(vm: Vm): string {
  if (hasQualityRestriction(vm)) return qualityHint
  return restrictionTitle(vm) ?? (vm.restriction_text?.trim() || '当前没有冷却或熔断')
}

export function recoveryDescription(vm: Vm, clearBan = false): string {
  const target = clearBan ? '本地封禁标记、冷却和熔断' : '冷却和熔断'
  const hint = hasQualityRestriction(vm) ? qualityHint : '其他调度条件保持不变。'
  return `清除 ${vm.id} 的${target}。${hint}`
}

/**
 * 「清冷却」一个按钮收口：清运行时冷却；熔断未关闭时一并重置熔断。
 * 操作员不需要分辨槽位是在冷却还是在熔断。
 */
export async function clearVmRestriction(
  vm: Vm,
  opts?: { clearBan?: boolean }
): Promise<void> {
  if (!opts?.clearBan && hasQualityRestriction(vm) && !restrictionTitle(vm)) {
    throw new Error(qualityHint)
  }
  const body = JSON.stringify(opts?.clearBan ? { clear_ban: true } : {})
  if (vm.gemini) {
    await api(`${geminiResource(vm.id)}/recover`, {
      method: 'POST',
      body: JSON.stringify({}),
    })
    return
  }
  const id = encodeURIComponent(vm.id)
  if (vm.restriction_reason === 'kernel_faulted') {
    const report = await api<RecoverReport>(`/api/panel/vms/${id}/recover`, {
      method: 'POST',
      body: JSON.stringify({}),
    })
    if (!report.ok) throw new Error(firstRecoverFailure(report).message)
  }
  await api(`/api/panel/vms/${id}/cooldown/clear`, {
    method: 'POST',
    body,
  })
  if (vmCircuit(vm)) {
    await api(`/api/panel/vms/${id}/circuit/reset`, {
      method: 'POST',
      body: JSON.stringify({}),
    })
  }
}

/** 冷却、熔断或受限状态未关闭时返回原因文案；无可恢复的限制返回 null。 */
export function restrictionTitle(vm: Vm): string | null {
  if (vmCircuit(vm)) return vmCircuitTitle(vm)
  if (vmCooldown(vm)) return vmCooldownTitle(vm)
  if (vm.restriction_reason === 'kernel_faulted') {
    return vm.restriction_text?.trim() || '内核故障：自动恢复预算已耗尽'
  }
  // A plugin hold is independent of runtime health and has its own recovery action.
  if (hasQualityRestriction(vm)) {
    const verdict = vm.health_verdict
    const now = Date.now()
    if (verdict?.path?.kind === 'fault') return '链路故障'
    if ((verdict?.operator_pause?.until_ms ?? 0) > now) return '人工暂停中'
    if (verdict?.capacity?.some((c) => c.kind !== 'ok' && c.until_ms > now)) {
      return '额度或负载冷却中'
    }
    return null
  }
  if (isRestrictedSchedule(vm)) {
    return vm.restriction_text?.trim() || restrictionBadgeText(vm)
  }
  return null
}

/** 单台「解除受限 / 清冷却」确认框与成功提示的文案；运行状态与质量限制分别处理。 */
export function recoverCopy(vm: Vm): {
  title: string
  desc: string
  confirmText: string
  done: string
} {
  if (vm.gemini) {
    return {
      title: '立即复测模型',
      desc: '使用当前账号测试模型，测试通过后恢复调度。',
      confirmText: '立即复测',
      done: '模型复测完成',
    }
  }
  if (hasQualityRestriction(vm)) {
    return {
      title: '清除冷却 / 熔断',
      desc: recoveryDescription(vm),
      confirmText: '确认清除',
      done: '已清除冷却 / 熔断，保留质量限制',
    }
  }
  return {
    title: '清除冷却 / 熔断',
    desc: `清除 ${vm.id} 冷却或熔断限制并恢复调度。`,
    confirmText: '确认清除',
    done: '已清除冷却 / 熔断并刷新状态',
  }
}
