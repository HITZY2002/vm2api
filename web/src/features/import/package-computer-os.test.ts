import { describe, expect, it } from 'vitest'
import { applyPackageRuntimeOverride, packageAccountError } from './vm-package-card'

describe('账号包格式校验', () => {
  it('只改副本，保留外层分配选项和独立凭据', () => {
    const original = {
      proxy_id: 'local',
      package: {
        vm: { platform: 'openai', runtime: { type: 'host', container: 'old' } },
        environment: { runtime_type: 'kvm', timezone: 'Asia/Shanghai' },
        credential: { accounts: [{ access_token: 'synthetic' }] },
      },
    }
    const before = JSON.stringify(original)
    const result = applyPackageRuntimeOverride(original, 'docker')
    expect(JSON.stringify(original)).toBe(before)
    expect(result).toEqual({
      proxy_id: 'local',
      package: {
        runtime_type: 'docker',
        vm: { platform: 'openai', runtime_type: 'docker', runtime: { type: 'docker' } },
        environment: { runtime_type: 'docker', timezone: 'Asia/Shanghai' },
        credential: original.package.credential,
      },
    })
  })

  it.each([[], [{}, {}], null, 'wrong'])('拒绝非单账号凭据 %j', (accounts) => {
    expect(packageAccountError(JSON.stringify({ package: { credential: { accounts } } }))).toContain('一个账号')
  })

  it('允许没有凭证的待授权账号，拦截不兼容的环境', () => {
    expect(packageAccountError('{"vm":{"platform":"openai"}}')).toBe('')
    expect(packageAccountError('{"vm":{"node_id":"remote"}}')).toContain('远端')
    expect(packageAccountError('{"vm":{"dataplane":"wrap"}}')).toContain('停用')
    expect(packageAccountError('{')).toContain('JSON')
    expect(applyPackageRuntimeOverride(null, 'docker')).toBeNull()
  })
})
