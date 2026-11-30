import type { Criteria, Destination, Item, RoomOption } from './types'

export const money = (n: number) => `£${Math.round(n).toLocaleString('en-GB')}`

const WALK_M_PER_MIN = 80
const DETOUR = 1.3 // streets vs straight line; same estimate as the email digest

export const walkMinutes = (m: number) => Math.max(1, Math.round((m * DETOUR) / WALK_M_PER_MIN))

export function eligibleRooms(item: Item, c: Criteria): RoomOption[] {
  return item.roomOptions.filter((r) =>
    (c.max_price_pcm == null || r.price_pcm <= c.max_price_pcm) &&
    (c.min_price_pcm == null || r.price_pcm >= c.min_price_pcm) &&
    (!c.ensuite_only || r.ensuite !== false))
}

/** 'Studio' / '1 bed flat' / 'Double room, en-suite (£950)'. */
export function describe(item: Item, c: Criteria): string {
  if (item.kind === 'whole') {
    const size = item.bedrooms === 0 ? 'Studio' : item.bedrooms ? `${item.bedrooms} bed` : ''
    let type = (item.propertyType ?? '').toLowerCase()
    if (size === 'Studio' && type.includes('studio')) type = ''
    return [size, type].filter(Boolean).join(' ') || 'Whole property'
  }
  const rooms = eligibleRooms(item, c)
  if (rooms.length) {
    const best = rooms.reduce((a, b) => (b.price_pcm < a.price_pcm ? b : a))
    let label = best.room_type ? `${best.room_type[0].toUpperCase()}${best.room_type.slice(1)} room` : 'Room'
    if (best.ensuite) label += ', en-suite'
    return `${label} (${money(best.price_pcm)})`
  }
  return item.ensuite ? 'Room, en-suite' : 'Room'
}

export function priceNote(item: Item): string | null {
  return item.pricePeriod === 'pcm' ? null : `${money(item.priceAmount)} ${item.pricePeriod}`
}

export function facts(item: Item, today: string): string[] {
  const out: string[] = []
  if (item.kind === 'room') {
    if (item.maxSharers != null) out.push(`${item.maxSharers} sharer${item.maxSharers === 1 ? '' : 's'}`)
    if (item.billsIncluded) out.push('Bills included')
  }
  if (item.furnished) out.push(item.furnished[0].toUpperCase() + item.furnished.slice(1).toLowerCase())
  if (item.availableFrom) {
    out.push(item.availableFrom <= today ? 'Available now' : `Available ${new Date(item.availableFrom)
      .toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })}`)
  }
  return out
}

export const UNVERIFIED: Record<string, string> = {
  'en-suite': 'En-suite not confirmed',
  sharers: 'Number of sharers unknown',
  bills: 'Bills not confirmed',
  bedrooms: 'Bedrooms unknown',
  area: 'Exact location unknown',
  station: 'Station distance unknown',
  commute: 'Commute time not confirmed',
}

// With only a postcode district, the pin is the district's centre: area, station and commute checks are
// estimates from there, so one note replaces their three separate warnings.
const APPROX_COVERS = new Set(['area', 'station', 'commute'])
export const APPROX_NOTE = 'Approximate location: walk and commute times are estimates'
export function warnings(unverified: string[], approx: boolean): string[] {
  const out = unverified.filter((u) => !(approx && APPROX_COVERS.has(u))).map((u) => UNVERIFIED[u] ?? u)
  return approx ? [APPROX_NOTE, ...out] : out
}

export const SOURCES: Record<string, string> = {
  rightmove: 'Rightmove', spareroom: 'SpareRoom', zoopla: 'Zoopla', openrent: 'OpenRent',
}
export const sourceName = (source: string) => SOURCES[source] ?? source

// TfL's published mode colours, used as small dots beside the station name.
export const MODE_COLOURS: Record<string, string> = {
  tube: '#DC241F', overground: '#FA7B05', dlr: '#00AFAD', 'elizabeth-line': '#6950A1', tram: '#5FB526',
}
export const MODE_NAMES: Record<string, string> = {
  tube: 'Underground', overground: 'Overground', dlr: 'DLR', 'elizabeth-line': 'Elizabeth line', tram: 'Tram',
}

/** Same cache key as Destination.key in househunter/commute.py. */
export const destKey = (d: Destination) => `${d.lat.toFixed(5)},${d.lng.toFixed(5)}@${d.arrive_by ?? '09:00'}`

export function commuteMinutes(item: Item, d: Destination): number | null {
  return item.commutes[destKey(d)]?.minutes ?? null
}
