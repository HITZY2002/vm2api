import type { PluginDetail, PluginSlotState } from '@/types/panel-plugins'
import { fmtAgo, fmtExpiresAt, fmtIn } from '@/lib/format'
import { Progress } from '@/components/ui/progress'
import {
  qualityInfo,
  streakLabel,
  type ReviewProgress,
} from '@/features/vm/quality-review'

export function ReviewPanel({
  plugin,
  now,
}: {
  plugin: PluginDetail
  now: number
}) {
  const budget = plugin.review_budget
  if (!budget || plugin.review_mode !== 'on_demand')
    return (
      <div role='status' className='rounded-md border p-3 text-sm'>
        复核预算暂不可用，已暂停发起测试。刷新后再试。
      </div>
    )
  const next = budget.next_release_at
  const th = plugin.config.degraded_threshold
  const combined =
    budget.auto_method === 'audio-rule+dubias-v1' ||
    budget.manual_method === 'audio-rule+dubias-v1'
  const dubias = combined || budget.auto_method === 'dubias-v1'
  const perSlot = budget.scope === 'per_slot'
  const perSlotLimit = budget.per_slot_limit ?? 6
  return (
    <section
      aria-labelledby='review-heading'
      className='grid gap-4 rounded-lg border bg-muted/20 p-4 text-xs leading-relaxed sm:grid-cols-[minmax(10rem,0.8fr)_2fr]'
    >
      <div className='flex min-w-0 flex-col gap-2'>
        <h3 id='review-heading' className='font-medium text-muted-foreground'>
          {perSlot ? '每槽位复核预算' : '全池复核预算'} · 滚动{' '}
          {budget.window_hours} 小时
        </h3>
        <div
          className='flex items-baseline gap-2 tabular-nums'
          data-review-budget={budget.remaining}
        >
          <span className='text-2xl font-semibold'>{budget.remaining}</span>
          <span>
            {perSlot
              ? `轮可用（每槽 ${perSlotLimit} 轮，全池共 ${budget.limit} 轮）`
              : `轮可用，共 ${budget.limit} 轮`}
          </span>
        </div>
        <Progress
          aria-label='复核预算已用比例'
          value={
            budget.limit > 0
              ? Math.min(100, (100 * budget.used) / budget.limit)
              : 0
          }
          className='h-1.5'
        />
        <span
          className='text-muted-foreground'
          title={next ? fmtExpiresAt(next) : undefined}
        >
          已用 {budget.used} 轮
          {next
            ? ' · ' +
              (Date.parse(next) > now
                ? fmtIn(next, now) + '释放一轮'
                : '等待预算刷新')
            : ''}
        </span>
      </div>
      <div className='space-y-1.5 text-muted-foreground'>
        <p>
          <span className='mr-2 font-medium text-foreground'>触发条件</span>
          {plugin.enabled
            ? plugin.config.passive_detect_enabled
              ? '同一模型 ' +
                budget.sample_minutes +
                ' 分钟内连续异常 ' +
                th +
                ' 次，或自动静置到期。'
              : '被动检测已关，仅复核到期的自动静置。'
            : '自动复核已暂停。'}
          忙碌、冷却或等待工具时跳过。
        </p>
        <p>
          <span className='mr-2 font-medium text-foreground'>额度消耗</span>
          {combined ? (
            <>
              自动与手动均执行音频规则 + Dubias 指纹联合复核（每轮最多{' '}
              {budget.max_requests} 条请求）。
            </>
          ) : dubias ? (
            <>
              自动每轮最多 {budget.max_requests} 条 Dubias 长回答，手动测试最多{' '}
              {budget.manual_max_requests ?? 2} 条短请求。
            </>
          ) : (
            <>每轮最多 {budget.max_requests} 条短请求。</>
          )}
          {perSlot
            ? `每槽位 24h 上限 ${perSlotLimit} 轮（自动与手动共用该槽位预算）。`
            : `共用全池预算，每槽最多自动复核 ${budget.auto_slot_limit} 轮。`}
          被动检测不耗额度。
        </p>
        <p>
          <span className='mr-2 font-medium text-foreground'>调度规则</span>
          {plugin.config.restrict_on_degraded
            ? dubias
              ? '自动复核要求三组有效，另一 GPT 型号以至少 ' +
                Math.round((budget.min_confidence ?? 0.95) * 100) +
                '% 置信度居首才静置。静置 6 小时至 7 天。'
              : '两项均异常才新增自动静置，时长从 6 小时递增至 7 天。'
            : '不新增自动静置。'}
          到期后需间隔至少 30 分钟连续 {budget.min_passes}{' '}
          轮通过才恢复。人工限制仅手动恢复。
        </p>
        <p>
          <span className='mr-2 font-medium text-foreground'>模型指纹</span>
          {dubias && '置信度表示参考库内的匹配概率。'}
          本页手动测试用音频和规则题。槽位测试面板的 Dubias
          可粘贴数字离线评分，手动采样另计额度。
        </p>
      </div>
    </section>
  )
}

export function SignalProgress({
  slot,
  threshold,
  now,
  progress,
  model,
}: {
  slot: PluginSlotState
  threshold: number
  now: number
  progress: ReviewProgress
  model: string
}) {
  const q = qualityInfo(slot.last_signals)
  const auto =
    slot.automatic_rest || slot.restricted_reason === 'openai_quality_rest'
  const caption = auto
    ? '恢复确认 ' + q.count + '/2'
    : slot.restricted
      ? slot.suspected_recovered
        ? '疑似恢复 · 仅手动恢复'
        : '仅手动恢复'
      : streakLabel(progress, threshold, now, model)
  return (
    <div
      className='grid min-w-0 gap-1 text-xs whitespace-normal'
      data-review-progress
    >
      <span className='font-medium tabular-nums'>{caption}</span>
      {q.last && (
        <span
          className='max-w-full text-[11px] [overflow-wrap:anywhere] text-muted-foreground sm:max-w-48'
          title={
            q.fingerprint && typeof q.model === 'string'
              ? '请求型号 ' + q.model + ' · ' + q.summary
              : undefined
          }
        >
          {q.summary}
          {Number.isFinite(q.at)
            ? ' · ' + fmtAgo(new Date(q.at).toISOString())
            : ''}
        </span>
      )}
    </div>
  )
}

export function SlotScheduleCell({
  slot,
  enabled,
  now,
}: {
  slot: PluginSlotState
  enabled: boolean
  now: number
}) {
  const next = slot.next_scheduled_probe_at
  const manual =
    slot.manual_hold ||
    (slot.restricted &&
      !slot.automatic_rest &&
      slot.restricted_reason !== 'openai_quality_rest')
  const state = manual
    ? slot.suspected_recovered
      ? 'suspected'
      : enabled && slot.scheduled_eligible && next
        ? 'manual-review'
        : 'manual'
    : !enabled
      ? 'paused'
      : !slot.scheduled_eligible || !slot.schedulable
        ? 'ineligible'
        : next
          ? 'next'
          : 'on-demand'
  const text =
    state === 'suspected'
      ? '疑似恢复'
      : state === 'manual-review' && next
        ? Date.parse(next) <= now
          ? '到期待复核'
          : fmtIn(next, now) + '后台复核'
        : state === 'manual'
          ? '仅手动'
          : state === 'paused'
            ? '自动已暂停'
            : state === 'ineligible'
              ? '暂不参与'
              : state === 'next' && next
                ? Date.parse(next) <= now
                  ? '到期待复核'
                  : fmtIn(next, now) + '可复核'
                : '按需复核'
  return (
    <span
      className='text-xs whitespace-normal text-muted-foreground'
      data-slot-schedule={state}
      title={next ? fmtExpiresAt(next) : undefined}
    >
      {text}
    </span>
  )
}
