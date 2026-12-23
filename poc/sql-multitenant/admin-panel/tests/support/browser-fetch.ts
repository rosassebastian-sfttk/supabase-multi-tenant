/**
 * A `fetch` that behaves like a browser talking to the Admin API from the panel's origin:
 * it sends the `Origin` header, keeps cookies (honouring Max-Age=0 deletions), and only attaches
 * them when the request asks for `credentials: 'include'`.
 */
export interface BrowserFetch {
  fetch: typeof fetch
  cookies: Map<string, string>
  setCookies: string[]
}

export function browserFetch(origin: string, cookies = new Map<string, string>()): BrowserFetch {
  const setCookies: string[] = []
  const impl = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const headers = new Headers(init.headers)
    if (!headers.has('Origin')) headers.set('Origin', origin)
    if (init.credentials === 'include' && cookies.size > 0) {
      headers.set('Cookie', [...cookies].map(([name, value]) => `${name}=${value}`).join('; '))
    }
    const response = await fetch(input, { ...init, headers, credentials: undefined })
    for (const raw of response.headers.getSetCookie()) {
      setCookies.push(raw)
      const [pair, ...attributes] = raw.split(';').map((part) => part.trim())
      const separator = pair.indexOf('=')
      const name = pair.slice(0, separator)
      const value = pair.slice(separator + 1)
      const deleted = attributes.some((a) => /^max-age=0$/i.test(a)) || value === '' || value === '""'
      if (deleted) cookies.delete(name)
      else cookies.set(name, value)
    }
    return response
  }) as typeof fetch
  return { fetch: impl, cookies, setCookies }
}
