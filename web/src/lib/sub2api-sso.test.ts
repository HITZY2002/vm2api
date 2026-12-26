import { describe, expect, it } from 'vitest'
import { ssoInput } from './sub2api-sso'
import { sameOriginPanel } from './session'

describe('Sub2API bootstrap', () => {
  it('supports legacy links without retaining their secrets', () => {
    const url = 'https://kin.fkcodex.com/?token=demo&token=other&x=1&theme=light#/login'
    expect(ssoInput(url)).toEqual({
      token: 'demo', clean: '/?x=1#/login', theme: 'light',
      endpoint: '/api/panel/auth/sub2api-sso',
    })
    expect(sameOriginPanel('kin.fkcodex.com')).toBe(true)
    expect(sameOriginPanel('kin.fkcodex.com.invalid')).toBe(false)
  })
  it('takes a fragment once and preserves the subpath', () => {
    const input = ssoInput('https://example.org/vm2api/?token=old#sso?token=demo')
    expect(input.endpoint).toBe('/vm2api/api/panel/auth/sub2api-sso')
    expect(input.token).toBe('demo')
    expect(input.clean).toBe('/vm2api/#/')
    expect(ssoInput('https://example.org'+input.clean).token).toBe('')
  })
})
