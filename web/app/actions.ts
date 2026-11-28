'use server'

import { cookies } from 'next/headers'
import { redirect } from 'next/navigation'
import { SESSION_COOKIE, SESSION_MAX_AGE, safeEqual, sessionToken } from '@/lib/auth'
import { sql } from '@/lib/db'
import { requireSession } from '@/lib/session'
import { STATES, type MatchState } from '@/lib/types'

export async function logIn(_prev: { error?: string }, form: FormData): Promise<{ error?: string }> {
  const expected = process.env.SITE_PASSWORD
  if (!expected) return { error: 'SITE_PASSWORD isn’t set on the server, so nobody can log in yet.' }
  const given = String(form.get('password') ?? '')
  if (!safeEqual(given, expected)) {
    await new Promise((r) => setTimeout(r, 1000)) // slows down guessing
    return { error: 'That password isn’t right.' }
  }
  ;(await cookies()).set(SESSION_COOKIE, await sessionToken(expected), {
    httpOnly: true, secure: process.env.NODE_ENV === 'production', sameSite: 'lax', path: '/',
    maxAge: SESSION_MAX_AGE,
  })
  redirect('/')
}

export async function logOut(): Promise<void> {
  ;(await cookies()).delete(SESSION_COOKIE)
  redirect('/login')
}

export async function setState(profileId: number, listingId: string, state: MatchState): Promise<void> {
  await requireSession()
  if (!STATES.includes(state)) throw new Error('unknown state')
  await sql()`update matches set state = ${state} where profile_id = ${profileId} and listing_id = ${listingId}`
}

export async function setNotes(profileId: number, listingId: string, notes: string): Promise<void> {
  await requireSession()
  const clean = notes.slice(0, 4000).trim()
  await sql()`update matches set notes = ${clean || null}
              where profile_id = ${profileId} and listing_id = ${listingId}`
}
