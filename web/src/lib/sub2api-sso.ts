// Keep the second factor in memory only. Never put the challenge in the URL or local storage.
export let pendingPanelChallenge = ''
export function setPanelChallenge(value: string) {
  pendingPanelChallenge = value
}

export function ssoInput(href: string) {
  const url = new URL(href)
  const isFragment = url.hash.startsWith('#sso?')
  const params = isFragment ? new URLSearchParams(url.hash.slice(5)) : url.searchParams
  const token = params.get('token')?.trim() || ''
  const theme = params.get('theme')
  if (isFragment) url.hash = '#/'
  for (const key of ['token', 'lang', 'theme']) url.searchParams.delete(key)
  const endpoint = /^\/vm2api(?:\/|$)/.test(url.pathname)
    ? '/vm2api/api/panel/auth/sub2api-sso'
    : '/api/panel/auth/sub2api-sso'
  return { token, theme, endpoint, clean: url.pathname + url.search + url.hash }
}
