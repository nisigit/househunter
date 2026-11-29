'use server'

import { revalidatePath } from 'next/cache'
import { cookies } from 'next/headers'
import { redirect } from 'next/navigation'
import { SESSION_COOKIE, SESSION_MAX_AGE, safeEqual, sessionToken } from '@/lib/auth'
import { getItems, hasGroups } from '@/lib/data'
import { sql } from '@/lib/db'
import { locate } from '@/lib/geocode'
import { requireSession } from '@/lib/session'
import { STATES, type Destination, type Item, type MatchState } from '@/lib/types'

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

// Server actions take any arguments by direct POST, not only what the board sends.
function checkIds(profileId: unknown, listingId: unknown): void {
  if (!Number.isInteger(profileId)) throw new Error('bad profile id')
  if (typeof listingId !== 'string' || !listingId || listingId.length > 200) throw new Error('bad listing id')
}

/** Moves the listing's match, and the matches on its copies on other sites (see househunter/dedupe.py). */
export async function setState(profileId: number, listingId: string, state: MatchState): Promise<void> {
  await requireSession()
  checkIds(profileId, listingId)
  if (!STATES.includes(state)) throw new Error('unknown state')
  const copies = (await hasGroups())
    ? sql()`or l.group_id = (select g.group_id from listings g where g.id = ${listingId})`
    : sql()``
  await sql()`update matches m set state = ${state} from listings l
              where m.profile_id = ${profileId} and l.id = m.listing_id and (l.id = ${listingId} ${copies})`
}

/** "Not the same flat": take a copy out of its group for good. Returns the profile's items, regrouped. */
export async function splitListing(profileId: number, listingId: string): Promise<Item[]> {
  await requireSession()
  checkIds(profileId, listingId)
  await sql()`select split_listing(${listingId})`
  return getItems(profileId)
}

export async function setNotes(profileId: number, listingId: string, notes: string): Promise<void> {
  await requireSession()
  const clean = notes.slice(0, 4000).trim()
  await sql()`update matches set notes = ${clean || null}
              where profile_id = ${profileId} and listing_id = ${listingId}`
}

export type PlaceFormState = {
  error?: string
  added?: string
  values?: Record<'label' | 'where' | 'max' | 'arrive', string> // echoed back on error so the form keeps them
}

/** Append a commute place to the profile. The next poll times journeys to it and re-checks matches. */
export async function addPlace(profileId: number, _prev: PlaceFormState, form: FormData): Promise<PlaceFormState> {
  await requireSession()
  const label = String(form.get('label') ?? '').trim().slice(0, 40)
  const where = String(form.get('where') ?? '').trim().slice(0, 80)
  const maxRaw = String(form.get('max') ?? '').trim()
  const arrive = String(form.get('arrive') ?? '09:00').trim()
  const values = { label, where, max: maxRaw, arrive }
  const fail = (error: string): PlaceFormState => ({ error, values })
  if (!label) return fail('Give the place a name, like “Work”.')
  if (!where) return fail('Enter a postcode or a station name.')
  const max = maxRaw ? Number(maxRaw) : undefined
  if (max !== undefined && !(Number.isInteger(max) && max >= 5 && max <= 180)) {
    return fail('Max journey time should be a whole number of minutes, from 5 to 180.')
  }
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(arrive)) return fail('Arrive-by time should look like 09:00.')

  const found = await locate(where)
  if ('error' in found) return fail(found.error)
  const place: Destination = {
    label, lat: Math.round(found.lat * 1e6) / 1e6, lng: Math.round(found.lng * 1e6) / 1e6, arrive_by: arrive,
    ...(max !== undefined ? { max_minutes: max } : {}),
  }
  await sql()`update profiles
              set criteria = jsonb_set(criteria, '{commutes}', coalesce(criteria->'commutes', '[]'::jsonb) || ${sql().json([place])}),
                  updated_at = now()
              where id = ${profileId}`
  revalidatePath('/')
  return { added: `Added ${label} (${found.name}).` }
}

export async function removePlace(profileId: number, index: number): Promise<void> {
  await requireSession()
  if (!Number.isInteger(index) || index < 0) throw new Error('bad index')
  await sql()`update profiles set criteria = jsonb_set(criteria, '{commutes}', (criteria->'commutes') - ${index}::int),
                                  updated_at = now()
              where id = ${profileId} and jsonb_typeof(criteria->'commutes') = 'array'`
  revalidatePath('/')
}

