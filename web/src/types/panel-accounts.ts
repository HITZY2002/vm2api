import type {
  AutoStopSummary,
  CredentialHealthMode,
  CredentialLifecycleAggregate,
  CredentialLifecycleSummary,
  HealthVerdict,
  LiveModelCooldown,
  VmCircuit,
  VmProxySnap,
} from '@/types/panel-vm'
import type {
  GeminiPanelEvidence,
  GeminiModelCatalogEntry,
} from '@/lib/gemini-account-status'

export type SupplierTag = {
  supplier_id: string
  supplier_name?: string | null
  supplier_email?: string | null
  supplier_tier?: string | null
  external_source?: string | null
  updated_at?: string | null
}

export type GeminiOnboardingStepName =
  'token_exchange' | 'init' | 'probe_models' | 'smoke_chat'
export type GeminiOnboardingStatus =
  'pending' | 'running' | 'completed' | 'failed'
export type GeminiOnboardingGate =
  'onboarding_in_progress' | 'onboarding_failed'

export type GeminiOnboardingStep = {
  status: GeminiOnboardingStatus
  started_at?: string | null
  finished_at?: string | null
  error_code?: string | null
  error_message?: string | null
  upstream_reason?: string | null
  validation_url?: string | null
  appeal_url?: string | null
  email?: string | null
  plan?: string | null
  plan_id?: string | null
  project_id?: string | null
  seat_bound?: boolean | null
  models_count?: number | null
  models_sample?: string[]
  model?: string | null
  reply_preview?: string | null
  usage?: {
    input_tokens?: number
    output_tokens?: number
    total_tokens?: number
  } | null
  latency_ms?: number | null
}

export type GeminiOnboarding = {
  run_id?: string
  status: GeminiOnboardingStatus
  current_step: GeminiOnboardingStepName | null
  started_at?: string | null
  updated_at?: string | null
  completed_at?: string | null
  steps: Record<GeminiOnboardingStepName, GeminiOnboardingStep>
}

export type QuotaReading = {
  remaining_fraction: number | null
  reset_at: string | null
}

export type GeminiInferenceStatus = {
  state: 'running' | 'completed' | 'failed' | 'cancelled'
  model: string
  started_at: string
  finished_at: string | null
  error_code: string | null
  error_detail?: string | null
  upstream_reason?: string | null
  validation_url?: string | null
  appeal_url?: string | null
}

export type GeminiEnvironmentUsage = {
  today_cost: number
  today_requests: number
  today_tokens: number
  today_input_tokens: number
  today_output_tokens: number
  today_cache_read_tokens: number
  today_cache_creation_tokens: number
  cache_hit_rate: number | null
  window_5h_cost: number
  window_5h_requests: number
  window_5h_tokens: number
  window_7d_cost: number
  window_7d_requests: number
  window_7d_success: number
  window_7d_errors: number
  window_7d_tokens: number
  requests?: number
  total_cost: number
  total_tokens: number
  health_24h: Array<[number, number]> | null
}

export type GeminiEnvironmentRestriction = {
  reason: string
  text: string
  until: number | null
}

export type GeminiEnvironmentUnschedulable = {
  reason: string
  detail?: string
  at?: string
  upstream_status?: number
  error_code?: string
  upstream_reason?: string | null
  validation_url?: string | null
  appeal_url?: string | null
  permanent?: boolean
}

export type GeminiComputerGeo = {
  country?: string | null
  iso3166?: string | null
  region?: string | null
  region_code?: string | null
  city?: string | null
  timezone?: string | null
  locale?: string | null
  source?: string | null
}

export type GeminiComputerProfile = {
  schema_version?: number | null
  platform?: string | null
  fingerprint_rev?: number | null
  created_at?: string | null
  updated_at?: string | null
  egress?: {
    bound_ip?: string | null
    request_ip_address?: string | null
    use_client_ip_as_quota_user?: boolean | null
    block_in_embargoed_countries?: boolean | null
    geo?: GeminiComputerGeo | null
  } | null
  device?: {
    hostname?: string | null
    mac_address?: string | null
    machine_id?: string | null
    hardware_uuid?: string | null
    hardware_identifier?: string | null
    device_fingerprint?: string | null
    installation_id?: string | null
    clearcut_device_id?: string | null
    source_profile?: string | null
    os_name?: string | null
    os_version?: string | null
    timezone?: string | null
    locale?: string | null
  } | null
  account?: {
    principal_email?: string | null
    oauth_client_id?: string | null
    tos_accepted?: boolean | null
    is_gcp_tos?: boolean | null
    has_firebase_id_token?: boolean | null
  } | null
  telemetry?: {
    enabled?: boolean | null
    mode?: string | null
    clearcut_per_device_sampling?: boolean | null
  } | null
}

export type GeminiEnvironment = GeminiPanelEvidence & {
  /** 服务端隐藏了订阅类型（受限视图）。 */
  plan_hidden?: boolean
  /** 服务端附带的代理快照（受限视图没有代理池可查时用）。 */
  proxy_view?: VmProxySnap | null
  // A historical paid runtime marker blocks inference, even after its panel was removed.
  crag_license?: {
    valid: boolean
    seat_required?: boolean
    [key: string]: unknown
  } | null
  id: string
  slot_code?: string | null
  slot_seq?: number | null
  email?: string | null
  name: string
  proxy_id: string | null
  telemetry_enabled?: boolean | null
  effective_telemetry_enabled?: boolean
  computer_profile?: GeminiComputerProfile | null
  owner_user_id?: string | null
  supplier?: SupplierTag | null
  supplier_id?: string | null
  supplier_name?: string | null
  subscription_expires_at?: string | null
  subscription_expires_source?: 'manual' | 'oauth' | null
  mock?: boolean
  experimental?: boolean
  status?: string | null
  google_account_status?: string | null
  account_health?:
    import('@/lib/gemini-account-status').GeminiAccountHealth | null
  operator_disabled?: boolean
  schedule_state?: 'on' | 'off' | 'unschedulable'
  validation_url?: string | null
  appeal_url?: string | null
  disabled_reason?: string | null
  schedule_disabled_reason?: string | null
  last_error?: string | null
  schedulable?: boolean
  availability_state?: 'available' | 'unavailable'
  restricted?: boolean
  restrict_reasons?: string[]
  unavailable_reasons?: string[]
  health_mode?: CredentialHealthMode | null
  health_verdict?: HealthVerdict | null
  model_cooldowns?: LiveModelCooldown[]
  schedule_level?: number
  schedule_level_mode?: 'auto' | 'manual'
  weight?: number
  unschedulable?: GeminiEnvironmentUnschedulable | null
  unschedulable_reason?: string | null
  unschedulable_detail?: string | null
  unschedulable_at?: string | null
  restriction?: GeminiEnvironmentRestriction | null
  circuit?: VmCircuit | null
  auth_state:
    'unverified' | 'authorizing' | 'authorized' | 'reauth_required' | 'disabled'
  runtime_ready: boolean
  billing_ready: boolean
  proxy_ready?: boolean
  auth_method: 'oauth' | 'api_key'
  oauth_imported?: boolean
  kernel_version: string | null
  max_concurrency?: number
  concurrency_override?: boolean
  max_sessions?: number
  max_sessions_override?: boolean
  effective_max_concurrency?: number
  sticky_overflow?: number
  sticky_overflow_usable?: number
  sticky_overflow_limit?: 'kernel_capacity' | 'kernel_not_reloaded' | 'kernel_pressure' | null
  active_slots?: number
  active_sessions?: number
  inflight?: number
  queue_depth?: number
  rpm?: number
  usage?: GeminiEnvironmentUsage | null
  lifetime_usage?: { cost: number; tokens: number; requests?: number } | null
  credential_lifecycle?: CredentialLifecycleSummary | null
  credential_aggregate?: CredentialLifecycleAggregate | null
  credential_history?: CredentialLifecycleSummary[]
  auto_stop?: AutoStopSummary | null
  created_at: string | null
  updated_at: string | null
  models: string[]
  models_discovered?: boolean
  model_efforts?: Record<
    string,
    { supported_efforts: string[]; default_effort: string }
  >
  last_inference?: GeminiInferenceStatus | null
  /** Post-login onboarding (absent on environments authorized before it existed). */
  onboarding?: GeminiOnboarding | null
  onboarding_gate?: GeminiOnboardingGate | null
  account: {
    state: 'ok' | 'partial' | 'error' | 'reauth_required'
    checked_at: string | null
    data_at?: string | null
    usage_source?: string | null
    email: string | null
    principal_email?: string | null
    project_id: string | null
    region: string | null
    plan: string | null
    plan_id?: string | null
    expires_at: string | null
    eligibility?:
      | 'verification_required'
      | 'location_unsupported'
      | 'client_unsupported'
      | 'ineligible'
      | null
    upstream_reason?: string | null
    validation_url?: string | null
    appeal_url?: string | null
    error_code?: string | null
    error_message?: string | null
    http_status?: number | null
    model_catalog?: GeminiModelCatalogEntry[]
    quotas: (QuotaReading & { model: string })[]
    quota_groups?: {
      name: string
      windows: (QuotaReading & { id: string; period: '5h' | 'weekly' })[]
    }[]
    usage_groups?: {
      name: string
      description?: string | null
      buckets: unknown[]
    }[]
    credits: { type: string; amount: string }[]
  } | null
}
