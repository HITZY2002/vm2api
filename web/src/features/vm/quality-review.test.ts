import { describe, expect, it } from 'vitest'
import { historyVerdict } from './openai-degradation-state'
import { degradationTooltip } from './openai-degradation-tooltip'
import {
  checkLabel,
  reviewCause,
  reviewLabel,
  streakLabel,
} from './quality-review'

const now = Date.parse('2026-12-22T04:15:02.014Z')
const at = new Date(now).toISOString()
const model = 'gpt-6.3-astra'
function evidence(audio = 'pass', behavior = 'pass', verdict = 'pass') {
  return {
    quality: {
      model,
      last_review_ms: now,
      last: { at, audio, behavior, verdict },
    },
  }
}
const base = {
  status: 'normal' as const,
  detection_source: 'quality_review',
  consecutive_degraded: 0,
  last_probe_at: at,
  last_model: model,
  last_probe_result: 'normal' as const,
  last_signals: evidence(),
}

describe('on-demand quality evidence', () => {
  it('requires three calibrated and consistent Dubias samples', () => {
    const fp = {
      code: 'match',
      valid: 3,
      bank: '567fb2bf',
      candidates: 89,
      prediction: model,
      confidence: 0.986,
      target_rank: 1,
      target_probability: 0.986,
    }
    const data = (
      fingerprint: Record<string, unknown>,
      verdict = 'pass',
      requests = 3
    ) => ({
      quality: {
        model,
        last_review_ms: now,
        last: { at, verdict, requests, method: 'dubias-v1', fingerprint },
      },
    })
    const good = { ...base, last_signals: data(fp) }
    expect(historyVerdict(good, now)).toEqual({
      key: 'normal',
      label: '指纹匹配',
    })
    const tip = degradationTooltip(good, now)
    for (const word of ['指纹匹配', 'Dubias', '3/3', '98.6%', '第 1/89', model])
      expect(tip).toContain(word)
    expect(tip).not.toContain('两项通过')
    const miss = {
      ...fp,
      prediction: 'gpt-6.2-sol',
      code: 'mismatch',
      target_rank: 6,
      target_probability: 0.001,
    }
    const bad = {
      ...base,
      status: 'degraded' as const,
      last_probe_result: 'degraded' as const,
      last_signals: data(miss, 'failed'),
    }
    expect(historyVerdict(bad, now)).toEqual({
      key: 'degraded',
      label: '指纹偏离',
    })
    for (const mutation of [
      { valid: 2 },
      { target_rank: 0 },
      { confidence: 0.94 },
      { bank: 'other' },
      { code: 'low_confidence' },
      { candidates: 80 },
      { target_probability: 1.2 },
      { target_rank: 2 },
      { prediction: 'gpt-6.2-sol' },
    ]) {
      expect(
        historyVerdict(
          { ...good, last_signals: data({ ...fp, ...mutation }) },
          now
        ).key
      ).toBe('unknown')
    }
    expect(
      historyVerdict({ ...good, last_signals: data(fp, 'pass', 2) }, now).key
    ).toBe('unknown')
    expect(
      historyVerdict(
        {
          ...bad,
          last_signals: data(
            { ...miss, prediction: 'claude-haiku-4.5' },
            'failed'
          ),
        },
        now
      ).key
    ).toBe('unknown')
    expect(historyVerdict({ ...good, restricted: true }, now).key).toBe(
      'restricted'
    )
    expect(historyVerdict(good, now + 86400001).key).toBe('unknown')
    const partial = {
      ...base,
      last_probe_result: 'inconclusive' as const,
      status: 'unknown' as const,
      last_signals: data({ code: 'duplicate', valid: 2 }, 'inconclusive'),
    }
    expect(historyVerdict(partial, now).label).toBe('复核无结论')
    expect(degradationTooltip(partial, now)).toContain('回答重复')
  })

  it('requires matching audio, rule, timestamp and model for a pass', () => {
    expect(historyVerdict(base, now)).toEqual({
      key: 'normal',
      label: '两项通过',
    })
    for (const delta of [
      { last_signals: evidence('unknown') },
      { last_signals: evidence('pass', 'wrong') },
      { last_model: 'another' },
      { last_probe_at: new Date(now - 1).toISOString() },
      {
        last_signals: {
          quality: { ...base.last_signals.quality, last_review_ms: now - 1 },
        },
      },
      { last_signals: null },
      { last_probe_result: 'degraded' },
      { status: 'unknown' },
    ]) {
      expect(historyVerdict({ ...base, ...delta }, now).key).toBe('unknown')
    }
    expect(historyVerdict(base, now + 86_400_001).key).toBe('unknown')
    expect(historyVerdict(base, now - 5_001).key).toBe('unknown')
  })
  it('separates mixed and inconclusive pairs from confirmed failures', () => {
    const undecided = {
      ...base,
      status: 'unknown',
      last_probe_result: 'inconclusive',
    }
    expect(
      historyVerdict(
        {
          ...undecided,
          last_signals: evidence('unsupported', 'pass', 'mixed'),
        },
        now
      ).label
    ).toBe('两项结果不一致')
    expect(
      historyVerdict(
        {
          ...undecided,
          last_signals: evidence('unknown', 'skipped', 'inconclusive'),
        },
        now
      ).label
    ).toBe('复核无结论')
    for (const a of ['unsupported', 'wrong'])
      expect(
        historyVerdict(
          {
            ...base,
            status: 'degraded',
            last_probe_result: 'degraded',
            last_signals: evidence(a, 'wrong', 'failed'),
          },
          now
        ).key
      ).toBe('degraded')
  })
  it('prioritizes manual holds and does not unlock automatic rest after one pass', () => {
    const held = {
      ...base,
      restricted: true,
      restricted_reason: 'manual_pelican_degraded',
    }
    expect(historyVerdict(held, now).key).toBe('restricted')
    const tip = degradationTooltip(held, now)
    expect(tip).toContain('仅手动恢复')
    expect(tip).not.toContain('自动恢复')
    expect(tip).toContain('音频通过 · 规则通过')
    const suspected = { ...held, suspected_recovered: true }
    expect(degradationTooltip(suspected, now)).toContain('疑似恢复')
    expect(degradationTooltip(suspected, now)).toContain('仅手动恢复')
    const auto = {
      ...held,
      restricted_reason: 'openai_quality_rest',
      last_signals: {
        quality: { ...held.last_signals.quality, confirmations: 1 },
      },
      next_scheduled_probe_at: at,
    }
    expect(degradationTooltip(auto, now)).toContain('恢复确认 1/2')
    expect(degradationTooltip(auto, now)).toContain('静置到期')
  })
  it('shows only the current model streak and expires the earliest contributing sample', () => {
    const p = { model, consecutive: 3, valid_until_ms: now + 1 }
    expect(streakLabel(p, 3, now, model)).toBe('连续异常 3/3')
    expect(streakLabel(p, 3, now + 1, model)).toBe('样本待刷新')
    expect(streakLabel(p, 3, now, 'other')).toBe('等待有效样本')
    expect(streakLabel(undefined, 3, now, model)).toBe('等待有效样本')
    expect(
      streakLabel({ ...p, consecutive: 0, valid_until_ms: null }, 3, now, model)
    ).toBe('连续异常 0/3')
    expect(checkLabel('constructor')).toBe('—')
    expect(reviewCause('rest_due')).toBe('静置到期')
    expect(reviewLabel('stale')).toBe('已作废')
  })

  it('supports combined audio-rule+dubias-v1 evidence', () => {
    const combined = {
      ...base,
      last_signals: {
        quality: {
          model,
          last_review_ms: now,
          last: {
            at,
            method: 'audio-rule+dubias-v1',
            audio: 'pass',
            behavior: 'pass',
            verdict: 'pass',
            requests: 5,
            fingerprint: {
              code: 'match',
              valid: 3,
              bank: '567fb2bf',
              candidates: 89,
              prediction: model,
              confidence: 0.991,
              target_rank: 1,
              target_probability: 0.991,
            },
          },
        },
      },
    }
    expect(historyVerdict(combined, now).key).toBe('normal')
    const tip = degradationTooltip(combined, now)
    expect(tip).toContain('音频通过')
    expect(tip).toContain('规则通过')
    expect(tip).toContain('99.1%')
  })
})
