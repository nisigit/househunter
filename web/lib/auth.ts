// Single-password login. The session cookie is an HMAC of a fixed message keyed by SITE_PASSWORD,
// so changing the password signs every browser out. Works in Proxy and in server code (Web Crypto).

export const SESSION_COOKIE = 'hh_session'
export const SESSION_MAX_AGE = 60 * 60 * 24 * 90 // 90 days

export async function sessionToken(password: string): Promise<string> {
  const enc = new TextEncoder()
  const key = await crypto.subtle.importKey('raw', enc.encode(password), { name: 'HMAC', hash: 'SHA-256' },
    false, ['sign'])
  const sig = new Uint8Array(await crypto.subtle.sign('HMAC', key, enc.encode('househunter-session-v1')))
  return btoa(String.fromCharCode(...sig)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export function safeEqual(a: string, b: string): boolean {
  let diff = a.length ^ b.length
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0)
  }
  return diff === 0
}

export async function isValidSession(cookie: string | undefined): Promise<boolean> {
  const password = process.env.SITE_PASSWORD
  if (!password || !cookie) return false
  return safeEqual(cookie, await sessionToken(password))
}
