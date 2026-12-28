import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { VIEW_TITLES } from '@/config/nav'
import type {
  OpenAiDegradedConfig,
  PluginDetail,
  PluginRunRecord,
  PluginSlotState,
} from '@/types/panel-plugins'
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  ImageIcon,
  Play,
  Puzzle,
  RefreshCw,
  RotateCcw,
  Save,
  Server,
  ShieldAlert,
  Unlock,
} from 'lucide-react'
import { toast } from 'sonner'
import { fmtAgo, fmtExpiresAt } from '@/lib/format'
import { cn } from '@/lib/utils'
import { useNow } from '@/hooks/use-now'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { PageHeader } from '@/components/page-header'
import { CardGridSkeleton, SectionSkeleton } from '@/components/page-skeletons'
import { QueryGate } from '@/components/query-gate'
import {
  NATIVE_FILTERS,
  nativeSignalGroup,
  type NativeFilter,
} from '@/features/vm/native-route'
import {
  DEGRADATION_EN,
  DEGRADATION_TONE,
  historyVerdict,
} from '@/features/vm/openai-degradation-state'
import {
  evidenceNotes,
  legacyProbeNote,
} from '@/features/vm/openai-degradation-tooltip'
import {
  checkLabel,
  fingerprintInfo,
  reviewLabel,
  reviewCause,
  slotQualityBudget,
} from '@/features/vm/quality-review'
import { vmsListQueryOptions } from '@/features/vm/queries'
import { NativeObservationCell } from './native-observation'
import { isClaudeTranslation } from '@/types/panel-plugins'
import { ClaudeTranslationPanel } from './claude-translation'
import { DegradedProxyPool } from './degraded-proxy-pool'
import { DubiasFingerprintPanel } from './dubias-panel'
import { PelicanBicyclePanel } from './pelican-panel'
import {
  PLUGINS_REFETCH_MS,
  pluginDetailQueryOptions,
  pluginsListQueryOptions,
  recoverPluginSlot,
  runPlugin,
  updatePlugin,
} from './queries'
import { ReviewPanel, SignalProgress, SlotScheduleCell } from './review-panel'
import {
  SLOT_FILTERS,
  countSlotGroups,
  filterSlots,
  slotGroup,
  type SlotFilter,
} from './slot-view'

function PluginsPageSkeleton() {
  return (
    <div className='space-y-3'>
      <CardGridSkeleton cards={4} className='grid-cols-2 sm:grid-cols-4' />
      <SectionSkeleton rows={4} />
      <SectionSkeleton rows={6} showActions />
    </div>
  )
}

function DegradationStatusPill({ slot }: { slot: PluginSlotState }) {
  const { key, label } = historyVerdict(slot)
  return (
    <span
      data-slot-degradation={key}
      title={DEGRADATION_EN[key]}
      className={cn(
        'inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-semibold whitespace-nowrap',
        DEGRADATION_TONE[key]
      )}
    >
      {label}
    </span>
  )
}

function ImageKeyTag() {
  return (
    <span
      data-slot-image-key='true'
      title='受限期间常规密钥不调度，生图专属密钥仍可调用该账号'
      className='inline-flex items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-[11px] font-medium whitespace-nowrap text-sky-800 dark:text-sky-300'
    >
      <ImageIcon className='size-3' aria-hidden='true' />
      生图可用
    </span>
  )
}

function SlotStatusTags({ slot }: { slot: PluginSlotState }) {
  const fp = fingerprintInfo(
    (slot.last_signals?.quality as Record<string, unknown> | undefined)?.last,
    (slot.last_signals?.quality as Record<string, unknown> | undefined)?.model
  )
  return (
    <div className='flex flex-wrap items-center gap-1'>
      <DegradationStatusPill slot={slot} />
      {slot.restricted && slot.suspected_recovered === true ? (
        <span
          data-slot-suspected-recovered='true'
          title='后台或指纹检测已通过（疑似恢复），人工限制不会自动解限，确认后可手动恢复'
          className='inline-flex items-center gap-1 rounded-full border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-semibold whitespace-nowrap text-emerald-800 dark:text-emerald-300'
        >
          疑似恢复
        </span>
      ) : null}
      {fp?.ranked && fp.topDisplayName && fp.topPercent ? (
        <span
          data-slot-top-model={fp.topModel ?? undefined}
          className='inline-flex items-center rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] font-medium whitespace-nowrap text-foreground'
        >
          最高概率: {fp.topDisplayName} {fp.topPercent}
        </span>
      ) : null}
      {evidenceNotes(slot).map((note) => (
        <span
          key={note}
          className='text-xs whitespace-normal text-muted-foreground'
        >
          {note}
        </span>
      ))}
      {slot.restricted && slot.image_key_available === true ? (
        <ImageKeyTag />
      ) : null}
    </div>
  )
}

function detectionSourceLabel(source?: string | null): string | null {
  switch (source) {
    case 'passive':
      return '被动流量'
    case 'quality_review':
      return '按需复核'
    case 'audio_probe':
      return '音频探针'
    case 'manual_pelican':
      return '鹈鹕人工复核'
    case 'manual_recover':
      return '手动恢复'
    default:
      return source || null
  }
}

function formatSignalChips(slot: PluginSlotState): string[] {
  const sig = slot.last_signals
  if (!sig) return []
  const out: string[] = []
  if (sig.safety_buffering_enabled === true) {
    out.push('safety_buffering=true')
  } else if (sig.safety_buffering_enabled === false) {
    out.push('safety_buffering=false')
  } else if (
    slot.detection_source === 'passive' &&
    'safety_buffering_enabled' in sig
  ) {
    out.push('safety_buffering=缺失')
  }
  if (typeof sig.observed_top_p === 'number') {
    out.push(`top_p=${sig.observed_top_p}`)
  }
  if (sig.transport) {
    out.push(sig.transport)
  }
  return out
}

function triggerLabel(kind: string): string {
  switch (kind) {
    case 'scheduled':
      return '定时'
    case 'manual':
      return '手动全量'
    case 'single':
      return '单槽探测'
    default:
      return kind
  }
}

function formatProxyLabel(slot: PluginSlotState): string {
  if (!slot.proxy_host) return slot.proxy_id || '未绑定'
  const base = slot.proxy_port
    ? `${slot.proxy_host}:${slot.proxy_port}`
    : slot.proxy_host
  return slot.proxy_label ? `${base} (${slot.proxy_label})` : base
}

type ConfigDraft = {
  model: string
  degraded_threshold: string
  passive_detect_enabled: boolean
  restrict_on_degraded: boolean
}

function configToDraft(cfg: OpenAiDegradedConfig): ConfigDraft {
  return {
    model: cfg.model,
    degraded_threshold: String(cfg.degraded_threshold),
    passive_detect_enabled: cfg.passive_detect_enabled ?? true,
    restrict_on_degraded: cfg.restrict_on_degraded ?? true,
  }
}

function slotWeightLabel(slot: PluginSlotState): string {
  return slot.schedule_level != null ? `L${slot.schedule_level}` : 'auto'
}

function SlotIdentity({ slot }: { slot: PluginSlotState }) {
  const alias = slot.vm_name?.trim()
  const status = slot.vm_status === 'running' ? '运行' : slot.vm_status
  return (
    <div
      data-slot-identity={slot.vm_id}
      className='grid max-w-full min-w-0 flex-[1_1_10rem] grid-cols-1 gap-0.5 leading-4'
    >
      <div className='flex min-w-0 items-center gap-2'>
        <Link
          to='/vm/$id'
          params={{ id: slot.vm_id }}
          title={slot.vm_id}
          className='min-w-0 truncate rounded-xs font-mono text-xs font-medium text-primary outline-none hover:underline focus-visible:ring-2 focus-visible:ring-ring'
        >
          {slot.vm_id}
        </Link>
        <span
          data-slot-runtime=''
          title={status}
          className='max-w-20 shrink-0 truncate rounded bg-muted px-1.5 text-[10px] text-muted-foreground'
        >
          {status}
        </span>
      </div>
      {alias && alias !== slot.vm_id && alias !== slot.email && (
        <span data-slot-alias='' className='truncate text-xs' title={alias}>
          {alias}
        </span>
      )}
      {slot.email && (
        <span
          data-slot-email=''
          className='truncate text-[11px] text-muted-foreground'
          title={slot.email}
        >
          {slot.email}
        </span>
      )}
    </div>
  )
}

function LegacyProbeNote({ slot }: { slot: PluginSlotState }) {
  const note = legacyProbeNote(slot.detection_source, slot.last_probe_detail)
  return note ? (
    <div className='text-[11px] whitespace-normal text-[var(--status-warn)]'>
      {note}
    </div>
  ) : null
}

function SlotProbeDetail({ slot }: { slot: PluginSlotState }) {
  return (
    <div className='space-y-1 text-xs'>
      <div className='flex flex-wrap items-center gap-1'>
        {detectionSourceLabel(slot.detection_source) ? (
          <Badge variant='outline' className='h-4 px-1.5 text-[10px]'>
            {detectionSourceLabel(slot.detection_source)}
          </Badge>
        ) : null}
        {formatSignalChips(slot).map((chip) => (
          <span
            key={chip}
            className='rounded bg-muted px-1 py-0.5 font-mono text-[10px] text-muted-foreground'
          >
            {chip}
          </span>
        ))}
      </div>
      <div
        className='truncate font-mono'
        title={slot.last_probe_detail || undefined}
      >
        {slot.last_probe_detail || '-'}
      </div>
      <LegacyProbeNote slot={slot} />
      {slot.last_error ? (
        <div
          className='truncate font-mono text-[11px] text-[color:var(--status-warn)]'
          title={slot.last_error}
        >
          错误: {slot.last_error}
        </div>
      ) : null}
    </div>
  )
}

/** 行内操作：表格（xl+）紧凑 32px；窄屏卡片 44px 触控高度。 */
function SlotActions({
  slot,
  size,
  isBusy,
  probingVmId,
  recoveringVmId,
  onProbe,
  onRecover,
}: {
  slot: PluginSlotState
  size: 'compact' | 'touch'
  isBusy: boolean
  probingVmId: string | null
  recoveringVmId: string | null
  onProbe: (vmId: string) => void
  onRecover: (vmId: string) => void
}) {
  const btn = size === 'touch' ? 'h-11 px-3 text-sm' : 'h-8 px-2 text-xs'
  const canRecover =
    slot.restricted ||
    slot.status === 'degraded' ||
    slot.consecutive_degraded > 0
  return (
    <div
      className={cn(
        'flex flex-wrap gap-1.5',
        size === 'touch' && '[&>button]:flex-1'
      )}
      data-slot='slot-actions'
    >
      <Button
        size='sm'
        variant='outline'
        className={btn}
        title='音频规则 + Dubias 指纹联合复核（最多 6 条请求）'
        data-slot-action='probe'
        disabled={isBusy}
        loading={probingVmId === slot.vm_id}
        onClick={() => onProbe(slot.vm_id)}
      >
        <Play className='size-3' />
        {slotGroup(slot) === 'normal' ? '手动测试' : '立即测试'}
      </Button>
      {canRecover ? (
        <Button
          size='sm'
          variant='secondary'
          className={btn}
          data-slot-action='recover'
          disabled={recoveringVmId === slot.vm_id}
          loading={recoveringVmId === slot.vm_id}
          onClick={() => onRecover(slot.vm_id)}
        >
          <Unlock className='size-3' />
          手动恢复
        </Button>
      ) : null}
    </div>
  )
}

function OpenAiDegradedPanel({ plugin }: { plugin: PluginDetail }) {
  const qc = useQueryClient()
  const now = useNow(30_000)
  const nativeList = useQuery({
    ...vmsListQueryOptions(PLUGINS_REFETCH_MS),
    retry: false,
  })
  // Never present a previously cached observation as live after a refresh error.
  const bySlot = new Map(
    (nativeList.isSuccess ? nativeList.data.items : []).map(
      (vm) => [vm.id, vm.openai_degradation] as const
    )
  )
  const sampled = plugin.slots.filter(
    ({ vm_id }) => nativeSignalGroup(bySlot.get(vm_id), now) !== 'missing'
  ).length
  const [draft, setDraft] = useState<ConfigDraft>(() =>
    configToDraft(plugin.config)
  )
  const [slotFilter, setSlotFilter] = useState<SlotFilter>('all')
  const [nativeFilter, setNativeFilter] = useState<NativeFilter>('all')
  const [probingVmId, setProbingVmId] = useState<string | null>(null)
  const [recoveringVmId, setRecoveringVmId] = useState<string | null>(null)

  useEffect(() => {
    setDraft(configToDraft(plugin.config))
  }, [plugin.config])

  const invalidateAll = () => {
    void qc.invalidateQueries({ queryKey: ['panel', 'plugins'] })
    void qc.invalidateQueries({ queryKey: ['panel', 'vms'] })
    void qc.invalidateQueries({ queryKey: ['panel', 'vm'] })
  }

  const toggleMutation = useMutation({
    mutationFn: (enabled: boolean) => updatePlugin(plugin.id, { enabled }),
    onSuccess: (updated) => {
      qc.setQueryData(['panel', 'plugins', plugin.id, 50], updated)
      invalidateAll()
      toast.success(updated.enabled ? '自动复核已启用' : '自动复核已暂停')
    },
    onError: (err: Error) => {
      toast.error(err.message || '切换插件状态失败')
    },
  })

  const saveConfigMutation = useMutation({
    mutationFn: (config: Partial<OpenAiDegradedConfig>) =>
      updatePlugin(plugin.id, { config }),
    onSuccess: (updated) => {
      qc.setQueryData(['panel', 'plugins', plugin.id, 50], updated)
      invalidateAll()
      toast.success('插件配置已保存')
    },
    onError: (err: Error) => {
      toast.error(err.message || '保存配置失败')
    },
  })

  const runMutation = useMutation({
    mutationFn: (vmId: string) => runPlugin(plugin.id, vmId),
    onMutate: (vmId) => setProbingVmId(vmId),
    onSuccess: (res) => {
      invalidateAll()
      const summary = res.run.summary
      const msg =
        (summary?.detail || reviewLabel(summary?.verdict)) +
        (typeof summary?.requests === 'number'
          ? ' · ' + summary.requests + ' 条请求'
          : '')
      if (summary?.verdict === 'pass') toast.success(msg)
      else toast.info(msg)
    },
    onError: (err: Error) => {
      invalidateAll()
      toast.error(err.message || '触发复核失败')
    },
    onSettled: () => {
      setProbingVmId(null)
    },
  })

  const recoverMutation = useMutation({
    mutationFn: (vmId: string) => recoverPluginSlot(plugin.id, vmId),
    onMutate: (vmId) => {
      setRecoveringVmId(vmId)
    },
    onSuccess: (res) => {
      invalidateAll()
      toast.success(
        '已清除 ' + res.vm_id + ' 的检测限制，调度仍受额度和运行状态约束'
      )
    },
    onError: (err: Error) => {
      toast.error(err.message || '恢复槽位失败')
    },
    onSettled: () => {
      setRecoveringVmId(null)
    },
  })

  const handleSaveConfig = () => {
    const degraded_threshold = Number(draft.degraded_threshold)
    if (!draft.model.trim()) {
      toast.error('探测模型不能为空')
      return
    }
    if (
      !Number.isInteger(degraded_threshold) ||
      degraded_threshold < 3 ||
      degraded_threshold > 20
    ) {
      toast.error('连续异常阈值必须为 3 到 20 之间的整数')
      return
    }
    saveConfigMutation.mutate({
      model: draft.model.trim(),
      degraded_threshold,
      passive_detect_enabled: draft.passive_detect_enabled,
      restrict_on_degraded: draft.restrict_on_degraded,
    })
  }

  const handleResetDefaults = () => {
    const def = configToDraft(plugin.default_config)
    setDraft(def)
  }

  const isBusy =
    plugin.running ||
    runMutation.isPending ||
    plugin.review_mode !== 'on_demand' ||
    !plugin.review_budget
  const slotDisabled = (vmId: string) =>
    isBusy || slotQualityBudget(plugin.review_budget, vmId).remaining <= 0
  const threshold = plugin.config.degraded_threshold
  const groupCounts = countSlotGroups(plugin.slots)
  const grouped = filterSlots(plugin.slots, slotFilter)
  const signalOf = (s: PluginSlotState) =>
    nativeSignalGroup(bySlot.get(s.vm_id), now)
  const showSignals =
    nativeList.isSuccess && plugin.config.passive_detect_enabled
  const selected = showSignals ? nativeFilter : 'all'
  const visibleSlots =
    selected === 'all'
      ? grouped
      : grouped.filter((s) => signalOf(s) === selected)
  const nativeCounts = {
    all: grouped.length,
    check: 0,
    typical: 0,
    limited: 0,
    missing: 0,
  }
  for (const slot of grouped) nativeCounts[signalOf(slot)] += 1

  return (
    <div className='space-y-4'>
      <Card>
        <CardHeader className='flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between'>
          <div className='space-y-1'>
            <div className='flex flex-wrap items-center gap-2'>
              <Puzzle className='size-4 text-primary' />
              <CardTitle className='text-base'>{plugin.name}</CardTitle>
              <Badge variant='outline' className='font-mono text-[11px]'>
                {plugin.id}
              </Badge>
              <Badge variant='secondary' className='font-mono text-[11px]'>
                v{plugin.version}
              </Badge>
              {plugin.config.passive_detect_enabled ? (
                <Badge className='bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'>
                  实时被动检测已开
                </Badge>
              ) : null}
              {plugin.running ? (
                <Badge className='bg-amber-500/15 text-amber-700 dark:text-amber-300'>
                  运行中
                </Badge>
              ) : null}
            </div>
            <CardDescription>{plugin.description}</CardDescription>
          </div>

          <div className='flex flex-wrap items-center gap-2'>
            <div className='flex items-center gap-2 rounded-md border px-3 py-1.5'>
              <Label
                htmlFor='plugin-enabled-switch'
                className='cursor-pointer text-xs text-muted-foreground'
              >
                {plugin.enabled ? '自动复核已启用' : '自动复核已暂停'}
              </Label>
              <Switch
                id='plugin-enabled-switch'
                checked={plugin.enabled}
                disabled={
                  toggleMutation.isPending || plugin.review_mode !== 'on_demand'
                }
                onCheckedChange={(checked) => toggleMutation.mutate(checked)}
              />
            </div>
            <Button size='sm' variant='outline' onClick={invalidateAll}>
              <RefreshCw className='size-3.5' />
              刷新
            </Button>
          </div>
        </CardHeader>

        <CardContent className='space-y-4'>
          <ReviewPanel plugin={plugin} now={now} />

          <div className='grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6'>
            <div className='rounded-lg border px-3 py-2'>
              <div className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                <Server className='size-3.5' />
                OpenAI 槽位
              </div>
              <div className='mt-1 font-mono text-lg font-semibold tabular-nums'>
                {plugin.stats.running_slots}
                <span className='text-xs font-normal text-muted-foreground'>
                  /{plugin.stats.total_slots} 运行中
                </span>
              </div>
            </div>

            <div className='rounded-lg border px-3 py-2'>
              <div className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                <CheckCircle2 className='size-3.5 text-[color:var(--status-ok)]' />
                近期通过
              </div>
              <div
                className='mt-1 font-mono text-lg font-semibold text-[color:var(--status-ok)] tabular-nums'
                data-stat='normal'
              >
                {groupCounts.normal}
              </div>
            </div>

            <div className='rounded-lg border px-3 py-2'>
              <div className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                <AlertTriangle className='size-3.5 text-[color:var(--status-bad)]' />
                复核异常
              </div>
              <div
                className='mt-1 font-mono text-lg font-semibold text-[color:var(--status-bad)] tabular-nums'
                data-stat='degraded'
                title='不含受限账号；受限账号单独计入「受限」'
              >
                {groupCounts.degraded}
              </div>
            </div>

            <div className='rounded-lg border px-3 py-2'>
              <div className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                <ShieldAlert className='size-3.5 text-[color:var(--status-warn)]' />
                受限
              </div>
              <div
                className='mt-1 font-mono text-lg font-semibold text-[color:var(--status-warn)] tabular-nums'
                data-stat='restricted'
              >
                {groupCounts.restricted}
              </div>
            </div>

            <div className='rounded-lg border px-3 py-2'>
              <div className='text-xs text-muted-foreground'>待确认</div>
              <div
                className='mt-1 font-mono text-lg font-semibold tabular-nums'
                data-stat='unknown'
              >
                {groupCounts.unknown}
                {plugin.stats.with_error > 0 ? (
                  <span className='ml-1.5 text-xs font-normal text-[color:var(--status-warn)]'>
                    ({plugin.stats.with_error} 错)
                  </span>
                ) : null}
              </div>
            </div>

            <div className='rounded-lg border px-3 py-2'>
              <div className='flex items-center gap-1.5 text-xs text-muted-foreground'>
                <Clock className='size-3.5' />
                最近复核
              </div>
              <div
                className='mt-1 truncate text-sm font-medium'
                title={
                  plugin.last_run_at
                    ? fmtExpiresAt(plugin.last_run_at)
                    : undefined
                }
              >
                {plugin.last_run_at ? fmtAgo(plugin.last_run_at) : '尚未运行'}
              </div>
            </div>
          </div>
        </CardContent>
      </Card>

      <Tabs defaultValue='slots' className='space-y-3'>
        <TabsList>
          <TabsTrigger value='slots'>
            槽位探测状态 ({plugin.slots.length})
          </TabsTrigger>
          <TabsTrigger value='config'>插件配置</TabsTrigger>
          <TabsTrigger value='runs'>
            运行历史 ({plugin.runs.length})
          </TabsTrigger>
        </TabsList>

        <TabsContent value='slots'>
          <Card>
            <CardHeader className='gap-3 pb-3'>
              <div className='space-y-1'>
                <CardTitle className='text-sm' data-native-title=''>
                  OpenAI / Codex 槽位状态
                </CardTitle>
                <CardDescription>
                  {!plugin.config.passive_detect_enabled
                    ? '被动检测已关闭。'
                    : nativeList.isError
                      ? '当前进程观测暂不可用。'
                      : nativeList.isPending
                        ? '正在读取当前进程观测。'
                        : '近 30 分钟有样本的槽位 ' +
                          sampled +
                          ' / ' +
                          plugin.slots.length +
                          '。'}
                  每个进程按请求模型记录最近 20 条样本。改派、模型名变化和 Astra
                  采样参数异常会提示关注。只有连续的明确改派或匹配的异常采样才计入复核进度，单次信号无法确认模型身份或推理质量。
                </CardDescription>
              </div>
              {plugin.slots.length > 0 ? (
                <div
                  role='group'
                  aria-label='按状态筛选槽位'
                  className='-mx-1 flex flex-wrap items-center gap-1'
                >
                  <span className='px-1 text-xs text-muted-foreground'>
                    历史与调度
                  </span>
                  {SLOT_FILTERS.map((f) => {
                    const on = slotFilter === f.value
                    return (
                      <button
                        key={f.value}
                        type='button'
                        aria-pressed={on}
                        data-slot-filter={f.value}
                        onClick={() => setSlotFilter(f.value)}
                        className={cn(
                          'inline-flex h-11 min-w-11 items-center justify-center gap-1.5 rounded-md border px-2.5 text-xs transition-colors outline-none xl:h-8',
                          'hover:bg-accent/60 focus-visible:ring-2 focus-visible:ring-ring active:bg-accent',
                          on
                            ? 'border-select-border bg-select-surface font-medium text-select-fg'
                            : 'border-transparent text-muted-foreground'
                        )}
                      >
                        {f.label}
                        <span className='tabular-nums'>
                          {groupCounts[f.value]}
                        </span>
                      </button>
                    )
                  })}
                </div>
              ) : null}
              {showSignals && plugin.slots.length > 0 && (
                <div
                  role='group'
                  aria-label='按当前路由信号筛选'
                  className='-mx-1 flex flex-wrap items-center gap-1'
                >
                  <span className='px-1 text-xs text-muted-foreground'>
                    当前信号
                  </span>
                  {NATIVE_FILTERS.map(([id, label]) => (
                    <button
                      key={id}
                      type='button'
                      data-native-filter={id}
                      aria-pressed={selected === id}
                      onClick={() => setNativeFilter(id)}
                      className={cn(
                        'inline-flex h-11 min-w-11 items-center gap-1.5 rounded-md border px-2.5 text-xs transition-colors outline-none hover:bg-accent/60 focus-visible:ring-2 focus-visible:ring-ring xl:h-8',
                        selected === id
                          ? 'border-select-border bg-select-surface font-medium text-select-fg'
                          : 'border-transparent text-muted-foreground',
                        id === 'check' &&
                          nativeCounts.check > 0 &&
                          'font-semibold text-amber-700 dark:text-amber-400'
                      )}
                    >
                      {label}
                      <span className='tabular-nums'>{nativeCounts[id]}</span>
                    </button>
                  ))}
                </div>
              )}
            </CardHeader>
            <CardContent className='p-0'>
              {plugin.slots.length === 0 ? (
                <div className='px-6 py-8 text-center text-sm text-muted-foreground'>
                  当前没有 OpenAI / Codex 槽位
                </div>
              ) : visibleSlots.length === 0 ? (
                <div
                  className='px-6 py-8 text-center text-sm text-muted-foreground'
                  data-slot='slots-filter-empty'
                >
                  没有符合当前筛选条件的槽位
                  <Button
                    size='sm'
                    variant='link'
                    className='ml-1 h-auto px-1'
                    onClick={() => {
                      setSlotFilter('all')
                      setNativeFilter('all')
                    }}
                  >
                    查看全部
                  </Button>
                </div>
              ) : (
                <>
                  <ul
                    className='divide-y xl:hidden'
                    data-slot='slot-cards'
                    aria-label='槽位列表'
                  >
                    {visibleSlots.map((slot) => (
                      <li
                        key={slot.vm_id}
                        data-slot-card={slotGroup(slot)}
                        className='space-y-2.5 px-4 py-3'
                      >
                        <div className='flex flex-wrap items-start justify-between gap-2'>
                          <SlotIdentity slot={slot} />
                          <div className='flex max-w-full min-w-0 flex-col gap-1'>
                            <span className='text-xs text-muted-foreground'>
                              历史探测 / 调度限制
                            </span>
                            <SlotStatusTags slot={slot} />
                          </div>
                        </div>
                        <div className='grid min-w-0 gap-1 text-xs'>
                          <span className='text-muted-foreground'>
                            App Server 当前进程
                          </span>
                          <NativeObservationCell
                            state={bySlot.get(slot.vm_id)}
                            status={nativeList.status}
                          />
                        </div>
                        <div className='grid grid-cols-2 gap-3'>
                          <SignalProgress
                            slot={slot}
                            threshold={slot.degraded_threshold ?? threshold}
                            now={now}
                            model={plugin.config.model}
                            progress={
                              bySlot.get(slot.vm_id)?.native_observation
                                ?.review_progress
                            }
                          />
                          <div className='flex flex-col gap-1'>
                            <SlotScheduleCell
                              slot={slot}
                              enabled={plugin.enabled}
                              now={now}
                            />
                            <span className='text-[11px] text-muted-foreground'>
                              权重 {slotWeightLabel(slot)} · 探测{' '}
                              {slot.last_probe_at
                                ? fmtAgo(slot.last_probe_at)
                                : '—'}
                            </span>
                          </div>
                        </div>
                        {slot.last_probe_detail || slot.last_error ? (
                          <div className='space-y-0.5 text-xs'>
                            {slot.last_probe_detail ? (
                              <div
                                className='truncate font-mono text-muted-foreground'
                                title={slot.last_probe_detail}
                              >
                                {slot.last_probe_detail}
                              </div>
                            ) : null}
                            <LegacyProbeNote slot={slot} />
                            {slot.last_error ? (
                              <div
                                className='truncate font-mono text-[11px] text-[color:var(--status-warn)]'
                                title={slot.last_error}
                              >
                                错误: {slot.last_error}
                              </div>
                            ) : null}
                          </div>
                        ) : null}
                        <SlotActions
                          slot={slot}
                          size='touch'
                          isBusy={slotDisabled(slot.vm_id)}
                          probingVmId={probingVmId}
                          recoveringVmId={recoveringVmId}
                          onProbe={(id) => runMutation.mutate(id)}
                          onRecover={(id) => recoverMutation.mutate(id)}
                        />
                      </li>
                    ))}
                  </ul>
                  <div className='hidden overflow-x-auto xl:block'>
                    <Table aria-label='槽位路由与历史探测'>
                      <TableHeader>
                        <TableRow>
                          <TableHead>槽位</TableHead>
                          <TableHead>App Server 当前进程</TableHead>
                          <TableHead>历史探测 / 调度限制</TableHead>
                          <TableHead>复核进度</TableHead>
                          <TableHead>复核安排</TableHead>
                          <TableHead>操作</TableHead>
                          <TableHead>探测记录</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {visibleSlots.map((slot) => (
                          <TableRow
                            key={slot.vm_id}
                            data-slot-row={slotGroup(slot)}
                          >
                            <TableCell className='w-48 max-w-52 min-w-40 whitespace-normal'>
                              <SlotIdentity slot={slot} />
                            </TableCell>
                            <TableCell className='max-w-xs min-w-52 whitespace-normal'>
                              <NativeObservationCell
                                state={bySlot.get(slot.vm_id)}
                                status={nativeList.status}
                              />
                            </TableCell>
                            <TableCell>
                              <SlotStatusTags slot={slot} />
                            </TableCell>
                            <TableCell className='max-w-56 min-w-32 [overflow-wrap:anywhere] whitespace-normal'>
                              <SignalProgress
                                slot={slot}
                                threshold={slot.degraded_threshold ?? threshold}
                                now={now}
                                model={plugin.config.model}
                                progress={
                                  bySlot.get(slot.vm_id)?.native_observation
                                    ?.review_progress
                                }
                              />
                            </TableCell>
                            <TableCell>
                              <SlotScheduleCell
                                slot={slot}
                                enabled={plugin.enabled}
                                now={now}
                              />
                            </TableCell>
                            <TableCell>
                              <SlotActions
                                slot={slot}
                                size='compact'
                                isBusy={slotDisabled(slot.vm_id)}
                                probingVmId={probingVmId}
                                recoveringVmId={recoveringVmId}
                                onProbe={(id) => runMutation.mutate(id)}
                                onRecover={(id) => recoverMutation.mutate(id)}
                              />
                            </TableCell>
                            <TableCell className='max-w-[210px] text-xs'>
                              <details data-probe-history=''>
                                <summary
                                  className='cursor-pointer rounded-sm py-1 text-primary focus-visible:ring-2 focus-visible:ring-ring'
                                  title={
                                    slot.last_probe_at
                                      ? fmtExpiresAt(slot.last_probe_at)
                                      : undefined
                                  }
                                >
                                  {slot.last_probe_at
                                    ? fmtAgo(slot.last_probe_at)
                                    : '详情'}
                                  {slot.last_error && (
                                    <span className='ms-1 text-[color:var(--status-warn)]'>
                                      有错误
                                    </span>
                                  )}
                                </summary>
                                <div className='grid gap-1 py-1 [overflow-wrap:anywhere] whitespace-normal text-muted-foreground'>
                                  <SlotProbeDetail slot={slot} />
                                  <span
                                    data-slot-weight={
                                      slot.schedule_level ?? 'auto'
                                    }
                                  >
                                    当前权重 {slotWeightLabel(slot)}
                                  </span>
                                  <span>代理 {formatProxyLabel(slot)}</span>
                                  <span>
                                    最近动作 {slot.last_action || '—'}
                                  </span>
                                  <span>
                                    探测时间{' '}
                                    {slot.last_probe_at
                                      ? fmtExpiresAt(slot.last_probe_at)
                                      : '—'}
                                  </span>
                                </div>
                              </details>
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                </>
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value='config'>
          <Card>
            <CardHeader>
              <CardTitle className='text-sm'>检测与处置参数</CardTitle>
              <CardDescription>
                保存配置后生效。自动复核开关独立控制，手动测试同样消耗全池预算。
              </CardDescription>
            </CardHeader>
            <CardContent className='space-y-5'>
              <div className='grid gap-4 sm:grid-cols-2'>
                <div className='grid gap-2'>
                  <Label htmlFor='cfg-model'>复核模型</Label>
                  <Input
                    id='cfg-model'
                    value={draft.model}
                    onChange={(e) =>
                      setDraft((d) => ({ ...d, model: e.target.value }))
                    }
                  />
                  <p className='text-xs text-muted-foreground'>
                    只累计该模型的有效样本。更换模型后，原模型的静置记录需人工复核。
                  </p>
                </div>
                <div className='grid gap-2'>
                  <Label htmlFor='cfg-threshold'>连续异常阈值</Label>
                  <Input
                    type='number'
                    id='cfg-threshold'
                    min={3}
                    max={20}
                    step={1}
                    value={draft.degraded_threshold}
                    onChange={(e) =>
                      setDraft((d) => ({
                        ...d,
                        degraded_threshold: e.target.value,
                      }))
                    }
                  />
                  <p className='text-xs text-muted-foreground'>
                    取值 3 到 20。复核过的样本不会反复触发。
                  </p>
                </div>
              </div>
              <div className='flex items-start justify-between gap-4 rounded-lg border p-4'>
                <div className='grid gap-2'>
                  <Label htmlFor='cfg-passive-detect'>被动检测</Label>
                  <p className='text-xs leading-relaxed text-muted-foreground'>
                    读取 App Server
                    提供的改派通知和匹配响应。关闭后，自动静置到期仍可复核。
                  </p>
                </div>
                <Switch
                  id='cfg-passive-detect'
                  checked={draft.passive_detect_enabled}
                  onCheckedChange={(checked) =>
                    setDraft((d) => ({ ...d, passive_detect_enabled: checked }))
                  }
                />
              </div>
              <div className='flex items-start justify-between gap-4 rounded-lg border p-4'>
                <div className='grid gap-2'>
                  <Label htmlFor='cfg-restrict-degraded'>
                    复核确认异常时自动静置
                  </Label>
                  <p className='text-xs leading-relaxed text-muted-foreground'>
                    {plugin.review_budget?.auto_method === 'audio-rule+dubias-v1'
                      ? '自动与手动复核均联合执行音频转写、规则题与 3 组 Dubias 模型指纹采样（参考库置信度 ≥95%）。'
                      : plugin.review_budget?.auto_method === 'dubias-v1'
                        ? '自动复核需三组有效 Dubias 样本，另一 GPT 型号在参考库内置信度至少 95% 才会静置。'
                        : '手动测试需音频转写和规则题都异常。'}
                    证据不足、限流、超时或断流时保留原调度状态。关闭开关会保留已有的限制。
                  </p>
                </div>
                <Switch
                  id='cfg-restrict-degraded'
                  checked={draft.restrict_on_degraded}
                  onCheckedChange={(checked) =>
                    setDraft((d) => ({ ...d, restrict_on_degraded: checked }))
                  }
                />
              </div>
              <DegradedProxyPool />

              <div className='flex flex-wrap items-center gap-2 pt-2'>
                <Button
                  size='sm'
                  onClick={handleSaveConfig}
                  loading={saveConfigMutation.isPending}
                >
                  <Save className='size-3.5' />
                  保存配置
                </Button>
                <Button
                  size='sm'
                  variant='outline'
                  onClick={handleResetDefaults}
                >
                  <RotateCcw className='size-3.5' />
                  恢复默认值
                </Button>
              </div>
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value='runs'>
          <Card>
            <CardHeader className='pb-3'>
              <CardTitle className='text-sm'>最近运行记录</CardTitle>
              <CardDescription>
                按发起时间倒序展示。已预留的轮次计入预算，取消后仍保留记录。旧记录保留原统计。
              </CardDescription>
            </CardHeader>
            <CardContent className='min-w-0'>
              {!plugin.runs.length ? (
                <div className='py-6 text-center text-sm text-muted-foreground'>
                  暂无运行记录
                </div>
              ) : (
                <div className='overflow-x-auto'>
                  <Table>
                    <TableHeader>
                      <TableRow>
                        {[
                          '时间',
                          '触发原因',
                          '槽位',
                          '复核方式',
                          '检测结果',
                          '请求数',
                          '结果',
                        ].map((h) => (
                          <TableHead key={h}>{h}</TableHead>
                        ))}
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {plugin.runs.map((run: PluginRunRecord) => {
                        const s = run.summary
                        const fp = fingerprintInfo(s)
                        const review =
                          run.id.startsWith('qrev_') ||
                          !!s?.verdict ||
                          s?.pending === true
                        return (
                          <TableRow key={run.id}>
                            <TableCell title={fmtExpiresAt(run.started_at)}>
                              {fmtAgo(run.started_at)}
                            </TableCell>
                            <TableCell>
                              {review
                                ? reviewCause(s?.reason)
                                : triggerLabel(run.trigger_kind)}
                            </TableCell>
                            <TableCell className='font-mono text-xs'>
                              {run.vm_id ?? '多个槽位'}
                            </TableCell>
                            <TableCell>
                              {fp
                                ? 'Dubias'
                                : review
                                  ? '音频 + 规则'
                                  : '历史探测'}
                              {s?.model && (
                                <div className='max-w-40 text-xs [overflow-wrap:anywhere] whitespace-normal text-muted-foreground'>
                                  {s.model}
                                </div>
                              )}
                            </TableCell>
                            <TableCell className='max-w-64 min-w-36 text-xs [overflow-wrap:anywhere] whitespace-normal'>
                              {s?.pending
                                ? '—'
                                : fp
                                  ? fp.summary
                                  : review
                                    ? '音频' +
                                      checkLabel(s?.audio) +
                                      ' · 规则' +
                                      checkLabel(s?.behavior)
                                    : '—'}
                            </TableCell>
                            <TableCell>{s?.requests ?? '—'}</TableCell>
                            <TableCell title={s?.detail}>
                              {review
                                ? s?.pending
                                  ? '已预留，尚无结果'
                                  : (fp?.title ?? reviewLabel(s?.verdict))
                                : '历史记录 · 通过 ' +
                                  run.normal_count +
                                  ' / 异常 ' +
                                  run.degraded_count +
                                  ' / 错误 ' +
                                  run.error_count}
                            </TableCell>
                          </TableRow>
                        )
                      })}
                    </TableBody>
                  </Table>
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>
    </div>
  )
}

export function PluginsPage() {
  const list = useQuery(pluginsListQueryOptions())
  const [selectedId, setSelectedId] = useState<string>('openai-degraded')
  const activeId =
    list.data?.plugins.find((p) => p.id === selectedId)?.id ??
    list.data?.plugins[0]?.id ??
    'openai-degraded'
  const detail = useQuery(pluginDetailQueryOptions(activeId))

  return (
    <PageHeader title={VIEW_TITLES.plugins}>
      <QueryGate
        loading={list.isLoading || (detail.isLoading && !detail.data)}
        error={list.error ?? detail.error}
        onRetry={() => {
          void list.refetch()
          void detail.refetch()
        }}
        skeleton={<PluginsPageSkeleton />}
      >
        <div className='space-y-4'>
          {list.data && list.data.plugins.length > 1 ? (
            <div className='flex flex-wrap gap-2'>
              {list.data.plugins.map((p) => (
                <Button
                  key={p.id}
                  size='sm'
                  variant={p.id === activeId ? 'default' : 'outline'}
                  onClick={() => setSelectedId(p.id)}
                >
                  <Puzzle className='size-3.5' />
                  {p.name}
                </Button>
              ))}
            </div>
          ) : null}

          {detail.data ? (
            isClaudeTranslation(detail.data) ? (
              <ClaudeTranslationPanel plugin={detail.data} />
            ) : detail.data.id === 'pelican-bicycle' ? (
              <PelicanBicyclePanel plugin={detail.data} />
            ) : detail.data.id === 'dubias-fingerprint' ? (
              <DubiasFingerprintPanel plugin={detail.data} />
            ) : (
              <OpenAiDegradedPanel plugin={detail.data} />
            )
          ) : null}
        </div>
      </QueryGate>
    </PageHeader>
  )
}
