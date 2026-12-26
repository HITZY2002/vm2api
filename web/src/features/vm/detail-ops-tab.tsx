import type { Vm, VmKernelSnapshot, VmProxySnap } from '@/types/panel-vm'
import {
  isCodexVm,
  isHostRuntimeVm,
} from '@/lib/vm-kind'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Separator } from '@/components/ui/separator'
import { TabsContent } from '@/components/ui/tabs'
import { isActiveVmPointer } from '@/features/vm/active-vm'
import { Field } from '@/features/vm/detail-section-primitives'
import { VmEnvironmentCard } from '@/features/vm/environment-card'
import { NodeChip } from '@/features/vm/node-chip'
import { VmPhysicalFeaturesCard } from '@/features/vm/physical-features-card'
import { RuntimeChip } from '@/features/vm/runtime-chip'
import { VmOwnerAdminCard } from '@/features/vm/vm-owner-admin-card'
import { VmShellCard } from '@/features/vm/vm-shell-card'

type VmOpsTabProps = {
  vm: Vm
  kernel?: VmKernelSnapshot | null
  proxy: VmProxySnap
  savingTimezone: boolean
  onAction: (path: string, body?: unknown) => Promise<boolean> | void
  /** 该路径的操作正在进行。 */
  busy: (path: string) => boolean
  /** 终端快捷指令执行后刷新详情。 */
  onRefresh: () => void
  onTimezoneSave: (timezone: string) => void
  onTimezoneFollowProxy: () => void
  onReset: () => void
  onDelete: () => void
}

export function VmOpsTab(props: VmOpsTabProps) {
  const {
    vm,
    proxy,
    savingTimezone,
    onAction,
    busy,
    onRefresh,
    onTimezoneSave,
    onTimezoneFollowProxy,
    onReset,
    onDelete,
  } = props

  const gpt = isCodexVm(vm)
  const hostRuntime = isHostRuntimeVm(vm)
  return (
    <TabsContent value='ops' className='space-y-3 pt-4'>
      <VmOwnerAdminCard vm={vm} />
      {hostRuntime ? (
        <Card>
          <CardHeader className='pb-2'>
            <CardTitle className='text-sm'>宿主机运行形态</CardTitle>
          </CardHeader>
          <CardContent className='divide-y pt-0'>
            <Field label='形态'>
              <RuntimeChip vm={vm} />
            </Field>
            <Field label='服务器'>
              <NodeChip nodeId={vm.node_id} className='text-[11px]' />
            </Field>
            <Field label='主机名'>
              <span className='font-mono text-xs'>
                {String(
                  vm.computer_profile?.device?.hostname ||
                    (vm.fingerprint as Record<string, unknown> | undefined)
                      ?.hostname ||
                    '—'
                )}
              </span>
            </Field>
          </CardContent>
        </Card>
      ) : (
        <Card>
          <CardHeader className='pb-2'>
            <CardTitle className='text-sm'>容器</CardTitle>
          </CardHeader>
          <CardContent className='divide-y pt-0'>
            <Field label='服务器'>
              <NodeChip nodeId={vm.node_id} className='text-[11px]' />
            </Field>
            <Field label='容器'>
              <span className='font-mono text-xs'>
                {String(
                  (vm.runtime as Record<string, unknown> | undefined)
                    ?.container ||
                    vm.container ||
                    '—'
                )}
              </span>
            </Field>
            {(vm.runtime as Record<string, unknown> | undefined)
              ?.egress_container ? (
              <Field label='出口容器'>
                <span className='font-mono text-xs'>
                  {String(
                    (vm.runtime as Record<string, unknown>).egress_container
                  )}
                </span>
              </Field>
            ) : null}
            <Field label='guest'>
              <span className='font-mono text-xs'>
                {String(
                  (vm.fingerprint as Record<string, unknown> | undefined)
                    ?.hostname || '未采集'
                )}
              </span>
            </Field>
          </CardContent>
        </Card>
      )}
      <VmPhysicalFeaturesCard
        vm={vm}
        proxy={proxy}
        collecting={busy('/collect-identity')}
        resetting={busy('/fingerprint/reset')}
        onCollect={() => onAction('/collect-identity')}
        onResetFingerprint={() => onAction('/fingerprint/reset', {})}
      />
      <VmEnvironmentCard
        vm={vm}
        proxy={proxy}
        saving={savingTimezone}
        onSave={onTimezoneSave}
        onFollowProxy={onTimezoneFollowProxy}
      />
      <div className='flex flex-wrap gap-2'>
        <Button
          size='sm'
          variant='outline'
          disabled={busy('/activate') || busy('/deactivate')}
          loading={busy('/activate') || busy('/deactivate')}
          title={
            isActiveVmPointer(vm)
              ? '清空面板默认实例，不影响调度'
              : '写入 vms/active.json，面板默认接口指向当前实例'
          }
          onClick={() =>
            onAction(isActiveVmPointer(vm) ? '/deactivate' : '/activate')
          }
        >
          {isActiveVmPointer(vm) ? '取消活跃' : '设为活跃'}
        </Button>
        <Button
          size='sm'
          variant='outline'
          loading={busy('/reload')}
          onClick={() => onAction('/reload')}
        >
          {gpt ? '重载 Codex 服务' : '重载进程'}
        </Button>
        {gpt ? null : (
          <Button
            size='sm'
            variant='outline'
            loading={busy('/reconcile-fingerprint')}
            onClick={() => onAction('/reconcile-fingerprint', {})}
          >
            对齐官方指纹
          </Button>
        )}
      </div>
      {gpt ? null : <VmShellCard vm={vm} onChanged={onRefresh} />}
      <Separator />
      <div className='flex flex-wrap gap-2'>
        <Button size='sm' variant='destructive-outline' onClick={onReset}>
          重置槽位
        </Button>
        <Button size='sm' variant='destructive-outline' onClick={onDelete}>
          删除此实例
        </Button>
      </div>
    </TabsContent>
  )
}
