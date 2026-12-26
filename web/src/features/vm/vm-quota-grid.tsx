import { useRef, type KeyboardEvent } from 'react'
import type { Vm } from '@/types/panel-vm'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { cn } from '@/lib/utils'
import {
  slotCodeOf,
  slotCustomName,
  slotRawEmail,
  slotUnboundLabel,
} from '@/lib/vm-kind'
import { MAIN_POOL_LABELS, mainPoolOf } from '@/lib/vm-status'
import { useNow } from '@/hooks/use-now'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { VmActionMenu } from './vm-action-menu'
import type { VmBatchSelection } from './vm-batch-selection'
import { VendorIcon } from './vm-vendor-icon'
import { VmQuotaCard } from './vm-quota-card'

function CardIdentity({ vm, showCode, onOpen }: { vm: Vm; showCode: boolean; onOpen: (vm: Vm) => void }) {
  const pool = mainPoolOf(vm)
  const email = slotRawEmail(vm)
  const code = showCode ? slotCodeOf(vm) : null
  const name = slotCustomName(vm) || code || email || vm.id
  return (
    <button
      type='button'
      data-vm-name
      onClick={() => onOpen(vm)}
      className='flex min-h-11 min-w-0 flex-1 items-center gap-2 rounded text-start hover:text-primary focus-visible:outline-ring sm:gap-3'
      title={[name, code === name ? null : code, email === name ? null : email]
        .filter(Boolean)
        .join(' · ')}
    >
      <span
        role='img'
        aria-label={MAIN_POOL_LABELS[pool]}
        className={cn(
          'grid size-9 shrink-0 place-items-center rounded-xl',
          pool === 'google'
            ? 'bg-chart-2/10'
            : pool === 'openai'
              ? 'bg-chart-1/10'
              : 'bg-brand-anthropic/15'
        )}
      >
        <VendorIcon pool={pool} />
      </span>
      <span className='min-w-0 space-y-1'>
        <span className='flex items-baseline gap-2'>
          <strong className='truncate text-sm font-semibold'>{name}</strong>
          {code && name !== code && (
            <span className='max-w-[55%] shrink-0 truncate font-mono text-xs text-muted-foreground'>
              {code}
            </span>
          )}
        </span>
        {email !== name && (
          <span className='block truncate text-xs text-muted-foreground'>
            {email || slotUnboundLabel(vm)}
          </span>
        )}
      </span>
    </button>
  )
}

export function VmQuotaGrid({
  rows,
  total,
  page,
  pages,
  onPageChange,
  selection,
  showSlotCode,
  onOpen,
}: {
  onOpen: (vm: Vm) => void
  rows: Vm[]
  total: number
  page: number
  pages: number
  onPageChange: (page: number) => void
  selection?: VmBatchSelection
  showSlotCode: boolean
}) {
  const table = useRef<HTMLDivElement>(null)
  const now = useNow(15_000)
  const selected = selection
    ? rows.filter((vm) => selection.selectedIds.has(vm.id)).length
    : 0
  function move(event: KeyboardEvent<HTMLDivElement>, index: number) {
    if (
      event.defaultPrevented ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      !table.current ||
      !(event.target instanceof Element) ||
      !event.target.closest('[data-vm-name]')
    )
      return
    const vertical = event.key === 'ArrowUp' || event.key === 'ArrowDown'
    if (!vertical && event.key !== 'ArrowRight' && event.key !== 'ArrowLeft')
      return
    event.preventDefault()
    const cards = table.current.querySelectorAll<HTMLElement>('[data-vm-card]')
    let step = 1
    const direction =
      event.key === 'ArrowDown' || event.key === 'ArrowRight' ? 1 : -1
    if (vertical) {
      while (
        step < cards.length &&
        cards[step].offsetTop === cards[0].offsetTop
      )
        step++
    } else if (cards[index + direction]?.offsetTop !== cards[index]?.offsetTop)
      return
    cards[index + step * direction]
      ?.querySelector<HTMLButtonElement>('[data-vm-name]')
      ?.focus()
  }
  function jump(next: number) {
    onPageChange(next)
    table.current?.scrollIntoView({ block: 'start' })
  }
  return (
    <div ref={table} className='min-w-0 scroll-mt-20'>
      {selection && (
        <label className='mb-3 flex w-fit items-center gap-2 text-xs font-medium'>
          <Checkbox
            aria-label='全选本页槽位'
            checked={
              selected === rows.length
                ? true
                : selected > 0
                  ? 'indeterminate'
                  : false
            }
            onCheckedChange={(checked) =>
              selection.onToggleMany?.(
                rows.map((vm) => vm.id),
                checked === true
              )
            }
          />
          全选本页 · {selected} / {rows.length}
        </label>
      )}
      <div
        role='list'
        aria-label='槽位用量卡片'
        className='grid grid-cols-[repeat(auto-fill,minmax(min(100%,19rem),1fr))] gap-3'
      >
        {rows.map((vm, index) => (
          <div
            role='listitem'
            key={vm.id}
            data-vm-card={vm.id}
            onKeyDown={(event) => move(event, index)}
            className={cn(
              'flex min-w-0 flex-col rounded-xl border bg-card p-4 shadow-xs transition-colors focus-within:border-primary hover:border-primary/40',
              selection?.selectedIds.has(vm.id) && 'border-primary bg-primary/5'
            )}
          >
            <VmQuotaCard vm={vm} now={now}>
              {selection && (
                <Checkbox
                  aria-label={'选择 ' + (vm.name || vm.id)}
                  checked={selection.selectedIds.has(vm.id)}
                  onClick={(event) => selection.onToggle(vm.id, event.shiftKey)}
                />
              )}
              <CardIdentity vm={vm} showCode={showSlotCode} onOpen={onOpen} />
              <VmActionMenu
                vm={vm}
                className='size-9 text-muted-foreground pointer-coarse:size-11'
              />
            </VmQuotaCard>
          </div>
        ))}
      </div>
      {pages > 1 && (
        <nav
          className='mt-4 flex items-center justify-center gap-3 text-xs tabular-nums'
          aria-label='用量卡片分页'
        >
          <Button
            variant='outline'
            size='sm'
            aria-label='上一页'
            disabled={page === 1}
            onClick={() => jump(page - 1)}
          >
            <ChevronLeft />
          </Button>
          <span aria-live='polite'>
            第 {page} / {pages} 页 · 共 {total} 个槽位
          </span>
          <Button
            variant='outline'
            size='sm'
            aria-label='下一页'
            disabled={page === pages}
            onClick={() => jump(page + 1)}
          >
            <ChevronRight />
          </Button>
        </nav>
      )}
    </div>
  )
}
