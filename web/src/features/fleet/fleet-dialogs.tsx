import type { RefObject } from 'react'
import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { BlockLeave } from '@/components/block-leave'

export type FleetDialogKind = 'fleet'

type FleetAction = 'roll' | 'collect'

type FleetReport = {
  action?: FleetAction
  total?: number
  ok_count?: number
  items?: { id?: string; ok?: boolean }[]
}

export function FleetDialogs({
  open,
  onClose,
  returnFocusRef,
  moreBtnRef,
  invalidate,
}: {
  open: FleetDialogKind | null
  onClose: () => void
  returnFocusRef: RefObject<HTMLButtonElement | null>
  moreBtnRef: RefObject<HTMLButtonElement | null>
  invalidate: () => Promise<unknown>
}) {
  const fleet = useMutation({
    mutationFn: (action: FleetAction) =>
      api<FleetReport>('/api/panel/vms/fleet-update', {
        method: 'POST',
        body: JSON.stringify({ action, concurrency: 4 }),
      }),
    onSuccess: async (report) => {
      const items = report.items || []
      const total = report.total ?? items.length
      const ok = report.ok_count ?? items.filter((x) => x?.ok).length
      const failed = items.filter((x) => x && !x.ok).map((x) => x.id || '?')
      const label = report.action === 'collect' ? '仅采集' : '重载并采集'
      if (failed.length) {
        toast.error(`${label} ${ok}/${total} · 失败 ${failed.join('、')}`)
      } else {
        toast.success(`${label} ${ok}/${total}`)
      }
      onClose()
      await invalidate()
    },
    onError: (error: Error) => toast.error(error.message),
  })
  const stopBusy = (e: Event) => {
    if (fleet.isPending) e.preventDefault()
  }
  const dialogProps = {
    onCloseAutoFocus: (e: Event) => {
      e.preventDefault()
      const t = returnFocusRef.current
      ;(t?.offsetParent ? t : moreBtnRef.current)?.focus()
    },
    onEscapeKeyDown: stopBusy,
    onPointerDownOutside: stopBusy,
  }

  return (
    <>
      {fleet.isPending ? <BlockLeave /> : null}
      <Dialog
        open={open === 'fleet'}
        onOpenChange={(next) => {
          if (!next && !fleet.isPending) onClose()
        }}
      >
        <DialogContent {...dialogProps}>
          <DialogHeader>
            <DialogTitle>全槽更新</DialogTitle>
            <DialogDescription>
              全槽更新只重载已在跑的 runtime 并采集特征，不换二进制。KVM
              槽在适配器未接线时会失败并跳过。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant='outline'
              onClick={() => onClose()}
              disabled={fleet.isPending}
            >
              取消
            </Button>
            <Button
              variant='outline'
              loading={fleet.isPending}
              onClick={() => fleet.mutate('collect')}
            >
              只采集
            </Button>
            <Button
              loading={fleet.isPending}
              onClick={() => fleet.mutate('roll')}
            >
              重载并采集
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}
