import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { VIEW_TITLES } from '@/config/nav'
import type { VmRoutingConfig } from '@/types/panel-routing'
import { ChevronRight } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { cn } from '@/lib/utils'
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible'
import { ChoiceTiles, Segmented } from '@/components/choice-tiles'
import { PageHeader } from '@/components/page-header'
import { SectionSkeleton } from '@/components/page-skeletons'
import { QueryGate } from '@/components/query-gate'
import { SettingRow } from '@/components/setting-row'
import { meQueryOptions } from '@/features/auth/queries'
import { routingQueryOptions } from '@/features/settings/queries'
import { SaveBar } from '@/features/settings/save-bar'
import {
  KERNELS,
  VM_LOCALES,
  VM_REGIONS,
  kernelProfile,
} from '@/features/vm/create-options'
import {
  VM_MEMORY_LABELS,
  VM_MEMORY_OPTIONS,
  isMemoryOption,
  normalizeVmConfig,
  vmConfigFieldErrors,
  type VmMemoryOption,
} from '@/features/vm/machine-spec'
import { vmCreateOptionsQueryOptions } from '@/features/vm/queries'
type Draft = Record<string, unknown>

function regionLabel(id: string): string {
  return VM_REGIONS.find(([v]) => v === id)?.[1] || id
}

function localeLabel(id: string): string {
  const row = VM_LOCALES.find(([v]) => v === id)
  return row ? `${row[1]} (${row[0].replace('.UTF-8', '')})` : id
}

function SubLabel({ children }: { children: string }) {
  return (
    <span className='block text-sm leading-none font-medium'>{children}</span>
  )
}

function Group({
  title,
  desc,
  summary,
  forceOpen = false,
  children,
}: {
  title: string
  desc?: ReactNode
  summary: ReactNode
  /** 这一组有校验错误时展开，避免错误藏在收起的配置里。 */
  forceOpen?: boolean
  children: ReactNode
}) {
  const [open, setOpen] = useState(false)
  useEffect(() => {
    if (forceOpen) setOpen(true)
  }, [forceOpen])
  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className='border-t first:border-t-0'
    >
      <h3 className='text-sm font-semibold'>
        <CollapsibleTrigger className='flex w-full cursor-pointer items-baseline gap-1.5 rounded-sm py-3 text-left outline-none focus-visible:ring-[3px] focus-visible:ring-select-border/40 data-[state=open]:[&_svg]:rotate-90'>
          <ChevronRight className='size-3.5 shrink-0 translate-y-px text-muted-foreground transition-transform duration-150' />
          <span className='text-sm font-semibold'>{title}</span>
          <span
            className={cn(
              'min-w-0 truncate text-sm font-normal text-muted-foreground tabular-nums',
              open && 'sr-only'
            )}
          >
            {summary}
          </span>
        </CollapsibleTrigger>
      </h3>
      <CollapsibleContent className='space-y-4 pb-6'>
        {desc ? (
          <p className='max-w-[60ch] text-xs leading-relaxed text-muted-foreground'>
            {desc}
          </p>
        ) : null}
        {children}
      </CollapsibleContent>
    </Collapsible>
  )
}

function FieldError({ id, text }: { id?: string; text?: string }) {
  if (!text) return null
  return (
    <p id={id} role='alert' className='text-xs text-[color:var(--status-bad)]'>
      {text}
    </p>
  )
}

/** 新建与导入页打开时默认预选的槽位项预览。 */
function SlotDefaultsReadout({ cfg }: { cfg: VmRoutingConfig }) {
  const rows: [string, string][] = [
    ['平台', '官方 Codex App Server'],
    ['运行方式', '本机 Docker · 一账号一容器'],
    ['系统', kernelProfile(cfg.default_kernel)?.name || cfg.default_kernel],
    ['内存上限', VM_MEMORY_LABELS[cfg.memory as VmMemoryOption] || cfg.memory],
    ['区域', regionLabel(cfg.default_region)],
    ['语言', localeLabel(cfg.default_locale)],
  ]
  return (
    <dl className='grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-2 gap-y-1.5 text-xs leading-5'>
      {rows.map(([k, v]) => (
        <div key={k} className='contents'>
          <dt className='text-muted-foreground'>{k}</dt>
          <dd className='min-w-0 font-medium break-words'>{v}</dd>
        </div>
      ))}
    </dl>
  )
}

function AdminDefaults() {
  const routing = useQuery(routingQueryOptions())
  const qc = useQueryClient()
  const server = (routing.data?.vm as Draft | undefined) ?? null
  const [draft, setDraft] = useState<Draft | null>(null)
  const hydrated = useRef(false)

  // 首次拿到服务端值时落草稿；之后只在保存成功后重新对齐。
  useEffect(() => {
    if (hydrated.current || !routing.data) return
    hydrated.current = true
    setDraft(server ? { ...server } : {})
  }, [routing.data, server])

  const value = draft ?? server ?? {}
  const cfg = normalizeVmConfig(value)
  const errors = vmConfigFieldErrors(cfg)
  const firstError = Object.values(errors)[0]
  const serverCfg = normalizeVmConfig(server)
  const dirty = draft !== null && JSON.stringify(cfg) !== JSON.stringify(serverCfg)

  function set(patch: Draft) {
    setDraft((current) => ({ ...(current ?? server ?? {}), ...patch }))
  }

  const save = useMutation({
    mutationFn: () =>
      api('/api/panel/routing', {
        method: 'PUT',
        body: JSON.stringify({ vm: {
          default_platform: 'openai',
          default_runtime: 'docker',
          memory: cfg.memory,
          default_kernel: cfg.default_kernel,
          default_region: cfg.default_region,
          default_locale: cfg.default_locale,
        } }),
      }),
    onSuccess: async () => {
      toast.success('规格已保存，之后创建的槽按此生成')
      hydrated.current = false
      setDraft(null)
      await Promise.all([
        qc.invalidateQueries({ queryKey: routingQueryOptions().queryKey }),
        qc.invalidateQueries({
          queryKey: vmCreateOptionsQueryOptions().queryKey,
        }),
      ])
    },
    onError: (error: Error) => toast.error(error.message),
  })

  const systemEnvSummary = `${kernelProfile(cfg.default_kernel)?.name || cfg.default_kernel} · ${regionLabel(cfg.default_region)} · ${cfg.default_locale.replace('.UTF-8', '')}`

  return (
    <>
      <QueryGate
        loading={routing.isLoading}
        error={routing.error}
        onRetry={() => void routing.refetch()}
        skeleton={<SectionSkeleton titleWidth='w-24' rows={10} />}
      >
        <div className='grid max-w-6xl items-start gap-x-12 gap-y-8 lg:grid-cols-[minmax(0,1fr)_20rem]'>
          <div className='min-w-0 space-y-0'>
            <h2 className='sr-only'>默认规格配置</h2>
            <div className='space-y-2 pb-5'>
              <h3 className='text-sm font-semibold'>官方 Codex App Server</h3>
              <p className='text-sm text-muted-foreground'>每个账号使用本机独立 Docker 容器，浏览器按需启动。默认设置只影响之后新建的槽位。</p>
            </div>

            <Group
              title='默认系统与环境'
              summary={systemEnvSummary}
              forceOpen={
                !!(
                  errors.default_kernel ||
                  errors.default_region ||
                  errors.default_locale
                )
              }
              desc='新建和导入时可单独调整系统、区域和语言。'
            >
              <div className='space-y-4'>
                <div className='space-y-2'>
                  <SubLabel>客体系统</SubLabel>
                  <ChoiceTiles
                    label='默认客体系统'
                    value={cfg.default_kernel}
                    onChange={(next) => set({ default_kernel: next })}
                    choices={KERNELS.map((k) => ({
                      value: k.id,
                      title: k.name,
                      detail: k.feats.join(' · '),
                    }))}
                  />
                  <FieldError text={errors.default_kernel} />
                </div>
                <div className='divide-y border-t pt-1'>
                  <SettingRow
                    label='区域'
                    desc='写进槽位的地区标签，不影响出口选择。'
                  >
                    <div className='space-y-1'>
                      <Segmented
                        label='默认区域'
                        value={cfg.default_region}
                        onChange={(next) => set({ default_region: next })}
                        options={VM_REGIONS.map(([id, label]) => ({
                          value: id,
                          label,
                        }))}
                      />
                      <FieldError text={errors.default_region} />
                    </div>
                  </SettingRow>
                  <SettingRow label='语言' desc='槽内系统语言（LANG）。'>
                    <div className='space-y-1'>
                      <Segmented
                        label='默认语言'
                        value={cfg.default_locale}
                        onChange={(next) => set({ default_locale: next })}
                        options={VM_LOCALES.map(([id, label]) => ({
                          value: id,
                          label: (
                            <span className='inline-flex items-baseline gap-1.5'>
                              {label}
                              <span className='font-mono text-[11px] opacity-70'>
                                {id.replace('.UTF-8', '')}
                              </span>
                            </span>
                          ),
                        }))}
                      />
                      <FieldError text={errors.default_locale} />
                    </div>
                  </SettingRow>
                </div>
              </div>
            </Group>

            <Group
              title='资源'
              summary={VM_MEMORY_LABELS[cfg.memory as VmMemoryOption] || cfg.memory}
              forceOpen={!!errors.memory}
              desc='设置单个容器的内存上限。'
            >
              <div className='divide-y'>
                <SettingRow
                  label='内存'
                  desc={
                    cfg.memory === '256m' || cfg.memory === '512m' ? (
                      <span className='text-[color:var(--status-caution)]'>
                      浏览器和 App Server 同时运行时，低于 1 GB 可能耗尽内存。
                      </span>
                    ) : (
                    '请给长任务和浏览器留出内存。'
                    )
                  }
                >
                  <Segmented
                    label='默认内存'
                    value={cfg.memory as VmMemoryOption}
                    onChange={(next) => {
                      if (isMemoryOption(next)) set({ memory: next })
                    }}
                    options={VM_MEMORY_OPTIONS.map((id) => ({
                      value: id,
                      label: VM_MEMORY_LABELS[id].replace(/ ?([MG])B$/, '$1'),
                    }))}
                  />
                </SettingRow>
              </div>
            </Group>
          </div>

          <aside className='space-y-6 lg:sticky lg:top-20'>
            <section className='space-y-3 border-t pt-5'>
              <div className='space-y-0.5'>
                <h3 className='text-xs font-medium text-muted-foreground'>
                  新建 / 导入默认预选
                </h3>
                <p className='text-xs text-muted-foreground'>
                  打开新建弹窗或导入流程时自动填入。
                </p>
              </div>
              <SlotDefaultsReadout cfg={cfg} />
            </section>
          </aside>
        </div>
      </QueryGate>
      {dirty ? (
        <SaveBar
          blockedReason={firstError}
          saving={save.isPending}
          onSave={() => save.mutate()}
          onDiscard={() => setDraft(server ? { ...server } : {})}
        />
      ) : null}
    </>
  )
}

export function SpecsPage() {
  const me = useQuery(meQueryOptions())
  const isAdmin = me.data?.role === 'admin'
  return (
    <PageHeader
      title={VIEW_TITLES.specs}
      description='新建或导入 Codex 账号时使用的容器默认值。'
    >
      <QueryGate
        loading={me.isLoading}
        error={me.error}
        onRetry={() => void me.refetch()}
        skeleton={<SectionSkeleton titleWidth='w-24' rows={6} />}
      >
        <div className='space-y-8'>
          {isAdmin ? <AdminDefaults /> : (
            <p className='text-sm text-muted-foreground'>每个账号使用独立 Docker 容器。默认规格由管理员设置，可在创建时调整内存、语言和区域。</p>
          )}
        </div>
      </QueryGate>
    </PageHeader>
  )
}
