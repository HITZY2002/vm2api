import { useEffect, useId, useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import type { RuntimeType } from '@/types/panel-vm'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Progress } from '@/components/ui/progress'
import { Textarea } from '@/components/ui/textarea'
import { dashboardQueryOptions } from '@/features/overview/queries'
import { readPackageFacts } from '@/features/vm/vm-package-view'
import { GEMINI_INVENTORY_KEY } from './gemini-operations'

type ImportResult = {
  platform?: string
  vm?: { id?: string; slot_code?: string | null; status?: string }
  environment?: { id?: string; slot_code?: string | null; name?: string }
  renamed_from?: string | null
  fingerprint_preserved?: boolean
  proxy_created?: boolean
  start_error?: string | null
  official_cc_bootstrap?: { scheduled?: boolean; reason?: string } | null
  probe?: { ok?: boolean; error?: string } | null
}

export function progressOf(
  result: ImportResult | null,
  busy: boolean,
  tick: number
) {
  if (busy) {
    return {
      value: Math.min(88, 12 + tick),
      label: '正在创建槽位',
      detail: '',
    }
  }
  if (result?.environment?.id) {
    const labelId = result.environment.slot_code || result.environment.id
    const detail = result.fingerprint_preserved ? '已保留原环境指纹' : ''
    return { value: 100, label: `${labelId} 已创建`, detail }
  }
  if (!result?.vm?.id) return null
  const started = !result.start_error
  const gptSlot = result.official_cc_bootstrap?.reason === 'gpt_slot'
  const installed = gptSlot || !!result.official_cc_bootstrap?.scheduled
  const probed = !!result.probe?.ok
  const value = probed ? 100 : installed ? 75 : started ? 50 : 25
  const label = !started
    ? `已创建 ${result.vm.id}，启动未完成`
    : !installed
      ? `${result.vm.id} 已启动，初装未排队`
      : !probed
        ? gptSlot
          ? `${result.vm.id} 已启动，探测未完成`
          : `${result.vm.id} 初装已排队，探测未完成`
        : `${result.vm.id} 已创建`
  const renamed = result.renamed_from
    ? `已为 ${result.renamed_from} 分配新编号 ${result.vm.id}`
    : ''
  const failure =
    result.start_error ||
    result.probe?.error ||
    (gptSlot ? '' : result.official_cc_bootstrap?.reason) ||
    ''
  const fpNote = result.fingerprint_preserved ? '已保留原环境指纹' : ''
  const detail = [renamed, fpNote, failure].filter(Boolean).join('；')
  return { value, label, detail }
}

function applyRuntimeToDoc(
  root: Record<string, unknown>,
  runtimeType: RuntimeType
): Record<string, unknown> {
  const isObject = (v: unknown): v is Record<string, unknown> =>
    !!v && typeof v === 'object' && !Array.isArray(v)
  const local = (value: Record<string, unknown>) => ({
    ...value,
    runtime_type: runtimeType,
    // A backup may include the former container name, ports or node address.
    ...('runtime' in value ? { runtime: { type: runtimeType } } : {}),
  })
  return {
    ...local(root),
    ...(isObject(root.vm) ? { vm: local(root.vm) } : {}),
    ...(isObject(root.environment) ? { environment: local(root.environment) } : {}),
  }
}

export function applyPackageRuntimeOverride(
  doc: unknown,
  runtimeType: RuntimeType
): unknown {
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return doc
  const root = doc as Record<string, unknown>
  if (
    root.package &&
    typeof root.package === 'object' &&
    !Array.isArray(root.package)
  ) {
    return {
      ...root,
      package: applyRuntimeToDoc(
        root.package as Record<string, unknown>,
        runtimeType
      ),
    }
  }
  return applyRuntimeToDoc(root, runtimeType)
}

export function packageAccountError(raw: string): string {
  try {
    const root = JSON.parse(raw)
    const doc = root?.package ?? root
    const accounts = doc?.credential?.accounts
    if (accounts !== undefined && (!Array.isArray(accounts) || accounts.length !== 1))
      return '每个容器限一个账号。请检查凭证，多个账号请拆分后分别导入。'
    if ([doc, doc?.vm, doc?.environment].some((value) => value?.node_id))
      return '账号包指向远端节点，请使用本机账号包。'
    if ([doc, doc?.vm, doc?.environment].some((value) => value?.dataplane || value?.crag_kernel_version))
      return '账号包包含已停用的推理组件，请重新导出仅含账号的包。'
    return ''
  } catch {
    return 'JSON 无效，请检查格式后重试'
  }
}
export function VmPackageImportCard() {
  const qc = useQueryClient()
  const fileRef = useRef<HTMLInputElement>(null)
  const packageFieldId = useId()
  const progressLabelId = useId()
  const [text, setText] = useState('')
  const [parseError, setParseError] = useState('')
  const [result, setResult] = useState<ImportResult | null>(null)
  const [tick, setTick] = useState(0)
  const importPackage = useMutation({
    mutationFn: (body: unknown) =>
      api<ImportResult>('/api/panel/vms/package', {
        method: 'POST',
        body: JSON.stringify(body),
      }),
    onSuccess: async (data) => {
      setResult(data)
      if (data?.platform === 'gemini' || data?.environment?.id) {
        const labelId =
          data.environment?.slot_code || data.environment?.id || 'Gemini 环境'
        toast.success(`已创建 ${labelId}`)
        await Promise.all([
          qc.invalidateQueries({ queryKey: GEMINI_INVENTORY_KEY }),
          qc.invalidateQueries({ queryKey: dashboardQueryOptions().queryKey }),
        ])
        return
      }
      const id = data?.vm?.id
      toast.success(
        data?.renamed_from
          ? `已为 ${data.renamed_from} 分配新编号 ${id}`
          : `已创建 ${id || '虚拟机'}`
      )
      await qc.invalidateQueries({ queryKey: dashboardQueryOptions().queryKey })
    },
    onError: (e: Error) => toast.error(e.message || '导入失败'),
  })

  const busy = importPackage.isPending
  useEffect(() => {
    if (!busy) return
    const timer = window.setInterval(() => setTick((n) => n + 4), 400)
    return () => window.clearInterval(timer)
  }, [busy])

  const facts = parseError ? null : readPackageFacts(text)
  const geminiPackage = !!(facts && facts.ok && facts.isGemini)
  const codexPackage = !!(facts && facts.ok && facts.isCodex)
  const accountError = codexPackage ? packageAccountError(text) : ''
  const codexRuntimeLabel = '本机 Docker · 官方 App Server'

  const submit = () => {
    if (busy || (!codexPackage && !geminiPackage) || accountError) return
    let parsed: unknown
    try {
      parsed = JSON.parse(text)
    } catch {
      setParseError('JSON 无效，请检查格式后重试')
      return
    }
    setParseError('')
    setTick(0)
    setResult(null)
    importPackage.mutate(codexPackage ? applyPackageRuntimeOverride(parsed, 'docker') : parsed)
  }

  const progress = progressOf(result, busy, tick)
  const summary =
    facts && facts.ok
      ? [
          facts.stateless ? `v${facts.version} 无状态` : facts.id,
          facts.platform,
          facts.email !== '—' ? facts.email : null,
          codexPackage ? codexRuntimeLabel : facts.runtime,
          facts.fingerprint,
          facts.proxy,
          facts.credential,
        ]
          .filter(Boolean)
          .join(' · ')
      : ''

  return (
    <div className='space-y-4'>
      <p className='max-w-[62ch] text-sm leading-relaxed text-muted-foreground'>
        使用 JSON 包导入 Codex 账号或 Gemini 环境。Codex 账号会分配新的独立 Docker 容器。
      </p>
      <div className='space-y-1.5'>
        <Label htmlFor={packageFieldId}>虚拟机包 JSON</Label>
        <Textarea
          id={packageFieldId}
          className='h-56 font-mono text-[13px] leading-relaxed'
          spellCheck={false}
          value={text}
          disabled={busy}
          placeholder='把 vm2api-vm-package 贴在这里'
          onChange={(e) => {
            setText(e.target.value)
            setResult(null)
            if (parseError) setParseError('')
          }}
        />
      </div>
      {parseError ? (
        <p className='text-xs text-destructive'>{parseError}</p>
      ) : facts && !facts.ok ? (
        <p className='text-xs text-destructive'>{facts.error}</p>
      ) : summary ? (
        <div className='space-y-3'>
          <p className='truncate font-mono text-xs text-muted-foreground'>
            {summary}
          </p>
            {accountError ? (
              <p role='alert' className='text-xs text-destructive'>{accountError}</p>
            ) : codexPackage ? (
              <p className='text-xs text-muted-foreground'>使用本机 Docker 和官方 Codex App Server。旧包的运行方式会统一改为 Docker，系统为 Debian 12。</p>
            ) : !geminiPackage ? (
              <p role='alert' className='text-xs text-destructive'>此版本不支持该平台的运行环境。</p>
            ) : null}
        </div>
      ) : null}
      {progress ? (
        <div className='space-y-2'>
          <div className='flex items-baseline justify-between gap-3'>
            <p id={progressLabelId} className='text-sm'>
              {progress.label}
            </p>
            <p className='text-xs text-muted-foreground tabular-nums'>
              {Math.round(progress.value)}%
            </p>
          </div>
          <Progress value={progress.value} aria-labelledby={progressLabelId} />
          {progress.detail ? (
            <p className='text-xs text-muted-foreground'>{progress.detail}</p>
          ) : null}
        </div>
      ) : null}
      <div className='flex flex-wrap gap-2'>
        <input
          ref={fileRef}
          type='file'
          accept='application/json,.json'
          className='hidden'
          onChange={(e) => {
            const file = e.target.files?.[0]
            e.target.value = ''
            if (!file) return
            file.text().then((raw) => {
              setText(raw)
              setParseError('')
              setResult(null)
            })
          }}
        />
        <Button
          size='sm'
          variant='outline'
          disabled={busy}
          onClick={() => fileRef.current?.click()}
        >
          选择文件
        </Button>
        <Button
          size='sm'
          loading={busy}
          disabled={busy || (!codexPackage && !geminiPackage) || !!accountError}
          onClick={submit}
        >
          {busy
            ? '创建中…'
            : geminiPackage
              ? '导入并创建 Gemini 环境'
              : '导入并创建 Docker 槽位'}
        </Button>
      </div>
    </div>
  )
}
