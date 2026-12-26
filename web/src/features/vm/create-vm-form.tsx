import { useId, useState, type ReactNode } from 'react'
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
} from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import type { VmRoutingConfig } from '@/types/panel-routing'
import type { RuntimeType } from '@/types/panel-vm'
import { ChevronRight } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { importErrorMessage } from '@/lib/import-errors'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { ChoiceTiles, Segmented } from '@/components/choice-tiles'
import { PlatformChip } from '@/components/platform-chip'
import { meQueryOptions } from '@/features/auth/queries'
import { dashboardQueryOptions } from '@/features/overview/queries'
import {
  CreateExitField,
  useCreateExit,
  type CreateExit,
} from '@/features/vm/create-exit-field'
import {
  KERNELS,
  VM_CREATE_AFTER,
  VM_LOCALES,
  VM_REGION_AUTO,
  VM_REGIONS,
  kernelProfile,
} from '@/features/vm/create-options'
import {
  VM_MEMORY_LABELS,
  VM_MEMORY_OPTIONS,
  isMemoryOption,
  normalizeVmConfig,
  type VmMemoryOption,
} from '@/features/vm/machine-spec'
import {
  vmCreateOptionsQueryOptions,
  vmsListQueryOptions,
} from '@/features/vm/queries'

/** 「之后」的 5 档，对齐 index.html `createVmFromPage()` 的派生逻辑。 */
export type CreateVmAfter = 'idle' | 'start' | 'proxy' | 'active' | 'full'

type CreateVmResponse = {
  id?: string
  vm_id?: string
  vm?: { id?: string }
  start_error?: string
  /** 指定出口在创建瞬间没绑上（被别处占满等）。 */
  proxy_error?: string
}

/**
 * 「之后」→ 三个布尔的派生。index.html `createVmFromPage()`:
 *   start = after !== 'idle'
 *   auto_allocate_proxy = after === 'proxy' || after === 'full'
 *   activate = after === 'active' || after === 'full'
 */
function deriveAfter(after: string) {
  return {
    start: after !== 'idle',
    auto_allocate_proxy: after === 'proxy' || after === 'full',
    activate: after === 'active' || after === 'full',
  }
}

const MEMORY_SHORT: Record<VmMemoryOption, string> = {
  '256m': '256M',
  '512m': '512M',
  '1g': '1G',
  '1536m': '1.5G',
  '2g': '2G',
  '3g': '3G',
  '4g': '4G',
  '8g': '8G',
  '16g': '16G',
}

type CreateVmResult = { id: string; startError: string; proxyError: string }

/** 创建表单的草稿：表单与规格单读同一份。 */
export interface CreateVmDraft {
  isAdmin: boolean
  pinnedAfter?: CreateVmAfter
  platform: 'openai'
  kernel: string
  setKernel: (next: string) => void
  name: string
  setName: (next: string) => void
  typedName: string
  after: string
  setAfter: (next: string) => void
  region: string
  setRegion: (next: string) => void
  locale: string
  setLocale: (next: string) => void
  runtimeType: 'docker'
  memory: string
  setMemory: (next: string) => void
  exit: CreateExit
  wantsExit: boolean
  create: UseMutationResult<CreateVmResult, Error, void>
  blocked: boolean
}

/** 新建与导入共用同一套本地 Docker 配置，旧的宿主机或 KVM 默认值只用于历史展示。 */
export function resolveCreateVmDefaults(input: {
  vmCfg: VmRoutingConfig
  kernelOverride: string | null
  regionOverride: string | null
  localeOverride: string | null
}) {
  const preferredKernel = input.kernelOverride ?? input.vmCfg.default_kernel
  const kernel = KERNELS.some((k) => k.id === preferredKernel)
    ? preferredKernel
    : 'debian-12'
  const region = input.regionOverride ?? input.vmCfg.default_region
  const locale = input.localeOverride ?? input.vmCfg.default_locale
  return { platform: 'openai', runtimeType: 'docker', kernel, region, locale } as const
}

/**
 * 创建槽位的全部草稿状态 + 提交。表单与规格单是同一份草稿的两种呈现，
 * 所以状态放在外层，导入流程把规格单放右栏，弹窗把它省掉。
 *
 * pinnedAfter：传入即固定「之后」档位（导入流程用 idle，出口在下一步手选）。
 */
export function useCreateVmDraft({
  pinnedAfter,
  onCreated,
  nodeId,
}: {
  pinnedAfter?: CreateVmAfter
  onCreated?: (id: string) => void
  /** 旧的远程入口不能静默在本机创建。 */
  nodeId?: string
} = {}): CreateVmDraft {
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [kernelOverride, setKernelOverride] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [after, setAfter] = useState<string>(pinnedAfter || 'start')
  const [regionOverride, setRegionOverride] = useState<string | null>(null)
  const [localeOverride, setLocaleOverride] = useState<string | null>(null)
  const [memoryOverride, setMemoryOverride] = useState<string | null>(null)

  const me = useQuery(meQueryOptions())
  const createOptions = useQuery(vmCreateOptionsQueryOptions())
  const vmCfg = normalizeVmConfig(createOptions.data?.vm)
  const memory = memoryOverride ?? vmCfg.memory
  const typedName = name.trim()
  const { platform, runtimeType, kernel: effectiveKernel, region, locale } = resolveCreateVmDefaults({
    vmCfg,
    kernelOverride,
    regionOverride,
    localeOverride,
  })
  const exit = useCreateExit('')
  const wantsExit = after !== 'idle'

  const create = useMutation({
    meta: { vmWrite: true },
    mutationFn: async () => {
      if (nodeId) throw new Error('请在本机创建独立的 Docker 账号容器。')
      const payload = {
            ...(typedName ? { name: typedName } : {}),
            kernel: effectiveKernel,
        locale,
            region: region === VM_REGION_AUTO ? undefined : region,
            // 并发、权重不在创建时定：后端按设置里的全局默认（Claude / OpenAI 各自）填。
            ...deriveAfter(after),
            platform,
        family: 'codex',
        runtime_type: runtimeType,
        machine: { memory },
            ...(wantsExit && exit.proxyId ? { proxy_id: exit.proxyId } : {}),
          }
      const data = await api<CreateVmResponse>('/api/panel/vms/create', {
        method: 'POST',
        body: JSON.stringify(payload),
      })
      return {
        id: data.id || data.vm_id || data.vm?.id || '',
        startError: data.start_error || '',
        proxyError: data.proxy_error || '',
      }
    },
    onSuccess: async (created) => {
      if (created.proxyError) {
        toast.warning(`出口未绑定：${created.proxyError}`)
      }
      // 建完不跳转：连着建好几台时不被打断。要去这台槽里配出口、导账号的，从提示上直接
      // 进详情；默认 4 秒太短，按钮还没看清就没了。
      const openCreated = created.id
        ? {
            duration: 8000,
            action: {
              label: '打开槽位详情',
              onClick: () =>
                void navigate({ to: '/vm/$id', params: { id: created.id } }),
            },
          }
        : undefined
      if (created.startError) {
        toast.warning(
          created.id
            ? `已创建 ${created.id}，开机失败：${created.startError}`
            : `已创建，开机失败：${created.startError}`,
          openCreated
        )
      } else {
        toast.success(
          created.id ? `已创建 ${created.id}` : '已创建',
          openCreated
        )
      }
      setName('')
      await Promise.all([
        qc.invalidateQueries({ queryKey: dashboardQueryOptions().queryKey }),
        qc.invalidateQueries({ queryKey: vmsListQueryOptions().queryKey }),
      ])
      // 拿不到 id 时不回调：导入流程会把空 id 当成取消选中。
      if (created.id) onCreated?.(created.id)
    },
    onError: (error: Error) => {
      toast.error(importErrorMessage(error))
    },
  })

  return {
    isAdmin: me.data?.role === 'admin',
    pinnedAfter,
    platform,
    kernel: effectiveKernel,
    setKernel: (next: string) => setKernelOverride(next),
    name,
    setName,
    typedName,
    after,
    setAfter,
    region,
    setRegion: (next: string) => setRegionOverride(next),
    locale,
    setLocale: (next: string) => setLocaleOverride(next),
    runtimeType,
    memory,
    setMemory: (next: string) => {
      if (isMemoryOption(next)) setMemoryOverride(next)
    },
    exit,
    wantsExit,
    create,
    blocked: !!nodeId,
  }
}

/** 同时用于导入页已有槽位的只读规格。 */
export function machineLine(
  runtime: RuntimeType,
  memory?: string,
  vcpus?: number,
  diskGb?: number
): string {
  if (runtime === 'host') return '宿主机进程（无需容器 / 虚拟机）'
  const mem = memory
    ? VM_MEMORY_LABELS[memory as VmMemoryOption] || memory
    : '默认内存'
  if (runtime !== 'kvm') return `${mem} 内存`
  return [mem, vcpus ? `${vcpus} vCPU` : null, diskGb ? `${diskGb} GB` : null]
    .filter(Boolean)
    .join(' · ')
}

export type SpecRow = { label: string; value: ReactNode }

/** 右栏规格单：标签左、值右，数值等宽对齐。 */
export function SpecSheet({
  rows,
  className,
}: {
  rows: SpecRow[]
  className?: string
}) {
  return (
    <dl
      className={cn('grid grid-cols-[4.5rem_minmax(0,1fr)] gap-y-2', className)}
    >
      {rows.map((r) => (
        <div key={r.label} className='contents'>
          <dt className='text-xs leading-5 text-muted-foreground'>{r.label}</dt>
          <dd className='min-w-0 text-sm leading-5 break-words tabular-nums'>
            {r.value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

export function draftSpecRows(d: CreateVmDraft): SpecRow[] {
  return [
    { label: '平台', value: <PlatformChip kind='codex' /> },
    { label: '服务', value: '官方 Codex App Server' },
    { label: '形态', value: '本机 Docker · 独立容器' },
    { label: '系统', value: kernelProfile(d.kernel)?.name || d.kernel },
    { label: '规格', value: machineLine(d.runtimeType, d.memory) },
    { label: '浏览器', value: '按需启动' },
    {
      label: '名称',
      value: d.typedName || (
        <span className='text-muted-foreground'>自动编号</span>
      ),
    },
  ]
}

function Section({
  id,
  title,
  hint,
  action,
  summary,
  summaryCaution = false,
  children,
}: {
  id?: string
  title: string
  hint?: ReactNode
  action?: ReactNode
  /** 传入后该节默认收起，标题旁显示这一行；点标题再展开配置。 */
  summary?: ReactNode
  summaryCaution?: boolean
  children: ReactNode
}) {
  const [open, setOpen] = useState(summary == null)
  const head = (
    <div className='flex items-baseline justify-between gap-3'>
      {summary == null ? (
        <h4 className='text-sm font-semibold'>{title}</h4>
      ) : (
        <CollapsibleTrigger className='flex min-w-0 flex-1 cursor-pointer items-baseline gap-1.5 rounded-sm text-left outline-none focus-visible:ring-[3px] focus-visible:ring-select-border/40 data-[state=open]:[&_svg]:rotate-90'>
          <ChevronRight className='size-3.5 shrink-0 translate-y-px text-muted-foreground transition-transform duration-150' />
          <span className='text-sm font-semibold'>{title}</span>
          <span
            className={cn(
              'min-w-0 truncate text-sm font-normal tabular-nums',
              open && 'sr-only',
              summaryCaution
                ? 'text-[color:var(--status-caution)]'
                : 'text-muted-foreground'
            )}
          >
            {summary}
          </span>
        </CollapsibleTrigger>
      )}
      {action}
    </div>
  )
  const body = (
    <>
      {hint ? (
        <p className='text-xs leading-relaxed text-muted-foreground'>{hint}</p>
      ) : null}
      {children}
    </>
  )
  if (summary == null) {
    return (
      <section
        id={id}
        className='space-y-3 border-t pt-5 first:border-t-0 first:pt-0'
      >
        <div className='space-y-0.5'>
          {head}
          {hint ? (
            <p className='text-xs leading-relaxed text-muted-foreground'>
              {hint}
            </p>
          ) : null}
        </div>
        {children}
      </section>
    )
  }
  return (
    <Collapsible
      id={id}
      open={open}
      onOpenChange={setOpen}
      className='space-y-3 border-t pt-5 first:border-t-0 first:pt-0'
    >
      {head}
      <CollapsibleContent className='space-y-3'>{body}</CollapsibleContent>
    </Collapsible>
  )
}

export function CreateVmForm({
  draft: d,
  variant,
  onCancel,
}: {
  draft: CreateVmDraft
  variant: 'flow' | 'dialog'
  onCancel?: () => void
}) {
  const formId = useId()

  return (
    <form
      autoComplete='off'
      className='space-y-5'
      onSubmit={(e) => {
        e.preventDefault()
        if (!d.create.isPending && !d.blocked) d.create.mutate()
      }}
    >
      <Section id='jump-slot-platform' title='Codex 账号' hint='每个账号使用独立的 Docker 容器、凭据目录和官方 App Server。浏览器按需启动。'>
        <div className='flex flex-wrap items-center gap-2 text-sm'>
          <PlatformChip kind='codex' />
          <span className='text-muted-foreground'>本机 Docker · 官方 Codex App Server</span>
        </div>
        {d.blocked ? (
          <p role='alert' className='text-xs text-[color:var(--status-bad)]'>
            当前选择了远端节点。请返回本机槽位页创建账号。
          </p>
        ) : null}
      </Section>
          <Section
            id='jump-slot-os'
            title='系统'
            hint='客体操作系统，决定槽里的发行版与包管理器。'
          >
            <ChoiceTiles
              label='客体系统'
              value={d.kernel}
              onChange={d.setKernel}
              className='grid-cols-2 lg:grid-cols-4'
            choices={KERNELS.map((k) => ({
              value: k.id,
              title: k.name,
              detail: k.feats.join(' · '),
            }))}
          />
        </Section>
          <Section
            id='jump-slot-size'
            title='规格'
            summary={machineLine(d.runtimeType, d.memory)}
            summaryCaution={d.memory === '256m' || d.memory === '512m'}
            hint='内存上限由容器执行。请给长任务和浏览器留出足够内存。'
            action={
              d.isAdmin ? (
                <Link
                  to='/specs'
                  className='m-tap text-xs text-muted-foreground underline-offset-4 hover:text-foreground hover:underline'
                >
                  修改默认值
                </Link>
              ) : null
            }
          >
            <div className='flex flex-wrap items-end gap-x-6 gap-y-3'>
              <div className='space-y-1.5'>
                <Label id='vm-memory-label'>内存</Label>
                <Segmented
                  label='槽位内存'
                  value={d.memory as VmMemoryOption}
                  onChange={d.setMemory}
                  options={VM_MEMORY_OPTIONS.map((id) => ({
                    value: id,
                    label: MEMORY_SHORT[id],
                  }))}
                />
              </div>
            </div>
            {d.memory === '256m' || d.memory === '512m' ? (
              <p className='text-xs text-[color:var(--status-caution)]'>
                低于 1 GB 时，浏览器和官方 App Server 同时运行可能耗尽内存。
              </p>
            ) : null}
          </Section>

      <Section
        id='jump-slot-env'
        title='环境'
        hint='写进槽位的地区标签与系统语言（LANG）。时区不在这里选：绑定出口并完成地理探测后自动写入。'
      >
        <div className='space-y-4'>
          <div className='space-y-1.5'>
            <Label>区域</Label>
            <Segmented
              label='区域'
              value={d.region}
              onChange={d.setRegion}
              options={VM_REGIONS.map(([value, label]) => ({ value, label }))}
            />
          </div>
          <div className='space-y-1.5'>
            <Label>语言</Label>
            <Segmented
              label='语言'
              value={d.locale}
              onChange={d.setLocale}
              options={VM_LOCALES.map(([value, label]) => ({
                value,
                label: (
                  <span className='inline-flex items-baseline gap-1.5'>
                    {label}
                    <span className='font-mono text-[11px] opacity-70'>
                      {value.replace('.UTF-8', '')}
                    </span>
                  </span>
                ),
              }))}
            />
          </div>
        </div>
      </Section>


      <Section id='jump-slot-name' title='名称'>
        <Input
          aria-label='槽位名称'
          aria-describedby='slot-name-help'
          value={d.name}
          onChange={(e) => d.setName(e.target.value)}
          placeholder='可选，例如个人开发'
          className='max-w-sm'
        />
        <p id='slot-name-help' className='text-xs text-muted-foreground'>
          名称只用于显示。系统自动分配固定账号编号，修改名称不会影响容器和历史会话。
        </p>
        <p className='text-xs text-muted-foreground'>
          并发跟随设置里的全局默认套餐参数，创建后可在槽位详情中自定义。
        </p>
      </Section>

      {variant === 'dialog' && !d.pinnedAfter ? (
        <Section title='创建后'>
          <Field label='接着做' htmlFor={`${formId}-after`}>
            <Select value={d.after} onValueChange={d.setAfter}>
              <SelectTrigger id={`${formId}-after`} aria-label='接着做'>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {VM_CREATE_AFTER.map(([v, l]) => (
                  <SelectItem key={v} value={v}>
                    {l}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>
          {d.wantsExit && d.exit.visible ? (
            <CreateExitField exit={d.exit} remote={false} />
          ) : null}
        </Section>
      ) : null}

      {variant === 'flow' ? (
        <SpecSheet
          rows={draftSpecRows(d)}
          className='rounded-lg border bg-muted/30 p-3 lg:hidden'
        />
      ) : null}

      <div className='flex flex-wrap items-center justify-end gap-2 border-t pt-4'>
        {d.create.error ? (
          <p className='me-auto text-xs text-[color:var(--status-bad)]'>
            {importErrorMessage(d.create.error)}
          </p>
        ) : variant === 'flow' ? (
          <p className='me-auto text-xs text-muted-foreground'>
            创建后在下面绑出口、导入账号。
          </p>
        ) : null}
        {onCancel ? (
          <Button type='button' variant='outline' onClick={onCancel}>
            取消
          </Button>
        ) : null}
        <Button
          type='submit'
          disabled={d.create.isPending || d.blocked}
          loading={d.create.isPending}
        >
          {variant === 'flow' ? '创建空槽' : '创建'}
        </Button>
      </div>
    </form>
  )
}

function Field({
  label,
  htmlFor,
  children,
}: {
  label: string
  htmlFor?: string
  children: ReactNode
}) {
  return (
    <div className='space-y-1.5'>
      <Label htmlFor={htmlFor}>{label}</Label>
      {children}
    </div>
  )
}
