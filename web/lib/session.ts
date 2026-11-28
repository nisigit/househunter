import 'server-only'
import { cookies } from 'next/headers'
import { redirect } from 'next/navigation'
import { SESSION_COOKIE, isValidSession } from './auth'

/** The real check (Proxy only does an early redirect). Call at the top of every page and action. */
export async function requireSession(): Promise<void> {
  if (!(await isValidSession((await cookies()).get(SESSION_COOKIE)?.value))) redirect('/login')
}
