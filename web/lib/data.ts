import 'server-only'
import { sql } from './db'
import type { Copy, Item, MatchState, Profile } from './types'

// The poller adds listings.group_id (db/schema.sql) on its next run, so the app can be deployed first and
// can't name the column until then; nothing is grouped before it exists. Checked until found, then remembered.
let groupsReady = false

/** True once listings.group_id exists. */
export async function hasGroups(): Promise<boolean> {
  if (!groupsReady) {
    const [r] = await sql()`select exists (select 1 from pg_attribute where attrelid = 'listings'::regclass
                                            and attname = 'group_id' and not attisdropped) as ok`
    groupsReady = r.ok
  }
  return groupsReady
}

/** `l.group_id` as text, or null before the column exists. A fragment, not a query: don't await it. */
const groupIdOf = (ready: boolean) => (ready ? sql()`l.group_id::text` : sql()`null::text`)

export async function getProfiles(): Promise<Profile[]> {
  const gid = groupIdOf(await hasGroups())
  const rows = await sql()`
    select p.id, p.name, p.criteria,
           (select count(distinct coalesce('g' || ${gid}, l.id))
              from matches m join listings l on l.id = m.listing_id
             where m.profile_id = p.id and m.state = 'new')::int as "toReview"
    from profiles p where p.active order by p.id`
  return rows.map((r) => ({ id: r.id, name: r.name, criteria: r.criteria, toReview: r.toReview }))
}

type Row = Omit<Item, 'copies'> & { groupId: string | null }
type Place = Pick<Item, 'lat' | 'lng' | 'locationApprox' | 'stationName' | 'stationModes' | 'stationM'>
type Member = Place & { id: string; groupId: string; source: string; url: string; pricePcm: number }

/** The profile's matches, one per flat: copies of a flat on several sites become one item. */
export async function getItems(profileId: number): Promise<Item[]> {
  const gid = groupIdOf(await hasGroups())
  const rows = (await sql()`
    select l.id, m.state, coalesce(m.notes, '') as notes, m.unverified,
           (extract(epoch from m.matched_at) * 1000)::float8 as "matchedMs",
           l.source, l.url, l.title, l.kind, l.price_pcm as "pricePcm", l.price_amount::float8 as "priceAmount",
           l.price_period as "pricePeriod", l.lat, l.lng,
           -- Read through jsonb so a deploy that lands before the poll has added the column still works.
           coalesce((to_jsonb(l) ->> 'location_approx')::boolean, false) as "locationApprox",
           l.address, l.bedrooms, l.property_type as "propertyType",
           l.room_options as "roomOptions", l.ensuite, l.max_sharers as "maxSharers",
           l.bills_included as "billsIncluded", l.furnished, l.available_from::text as "availableFrom",
           l.image_url as "imageUrl", l.agent, l.station_name as "stationName", l.station_modes as "stationModes",
           l.station_m as "stationM", ${gid} as "groupId",
           (select coalesce(jsonb_object_agg(c.dest_key, jsonb_build_object('minutes', c.minutes, 'summary', c.summary)), '{}')
              from commutes c where c.listing_id = l.id) as commutes
    from matches m join listings l on l.id = m.listing_id
    where m.profile_id = ${profileId}
    order by m.matched_at desc
    limit 1000`) as unknown as Row[]
  const groupIds = [...new Set(rows.flatMap((r) => (r.groupId ? [r.groupId] : [])))]
  const members = groupIds.length
    ? (await sql()`select l.id, l.group_id::text as "groupId", l.source, l.url, l.price_pcm as "pricePcm",
                          l.lat, l.lng, coalesce((to_jsonb(l) ->> 'location_approx')::boolean, false) as "locationApprox",
                          l.station_name as "stationName", l.station_modes as "stationModes", l.station_m as "stationM"
                   from listings l where l.group_id = any(${groupIds}::bigint[])`) as unknown as Member[]
    : []
  return groupItems(rows, members)
}

const RANK: Record<MatchState, number> = { new: 0, hidden: 1, shortlisted: 2, enquired: 3 }

/** Fold each group's matched rows into one item. The item leads with the copy holding a note (that's where
 *  edits go), then as the email does; it shows the furthest review state any copy reached (the poller keeps them
 *  in step) and the earliest match time; every other listing in the group is a copy. */
function groupItems(rows: Row[], members: Member[]): Item[] {
  const matched = new Map<string, Row[]>()
  for (const r of rows) {
    const key = r.groupId ? `g${r.groupId}` : r.id
    matched.set(key, [...(matched.get(key) ?? []), r])
  }
  const byGroup = new Map<string, Member[]>()
  for (const m of members) byGroup.set(m.groupId, [...(byGroup.get(m.groupId) ?? []), m])

  return [...matched.values()].map((group) => {
    const lead = [...group].sort(leadFirst)[0]
    const notes = new Map(group.map((r) => [r.id, r.notes]))
    const copies: Copy[] = (lead.groupId ? byGroup.get(lead.groupId) ?? [] : [])
      .filter((m) => m.id !== lead.id)
      .map((m) => ({ id: m.id, source: m.source, url: m.url, pricePcm: m.pricePcm, notes: notes.get(m.id) ?? '' }))
      .sort((a, b) => a.pricePcm - b.pricePcm || a.source.localeCompare(b.source))
    const { groupId: _, ...item } = lead
    return {
      ...item,
      ...placeOf(lead, lead.groupId ? byGroup.get(lead.groupId) ?? [] : []),
      state: group.reduce((s, r) => (RANK[r.state] > RANK[s] ? r.state : s), lead.state),
      matchedMs: Math.min(...group.map((r) => r.matchedMs)),
      copies,
    }
  })
}

/** Where to pin the flat: the lead's own pin, unless that's only a postcode district's centre (an email
 *  alert's copy) and another site's copy has the home's pin; then that copy's pin and nearest station.
 *  As the digest's place_of (househunter/digest.py). */
function placeOf(lead: Row, members: Member[]): Place {
  const pick = ({ lat, lng, locationApprox, stationName, stationModes, stationM }: Place): Place =>
    ({ lat, lng, locationApprox, stationName, stationModes, stationM })
  if (lead.lat != null && !lead.locationApprox) return pick(lead)
  const precise = members.find((m) => m.id !== lead.id && m.lat != null && m.lng != null && !m.locationApprox)
  return pick(precise ?? lead)
}

// The digest's lead_order (househunter/digest.py), after the note: map pin, price, photo.
const leadFirst = (a: Row, b: Row) =>
  Number(!a.notes) - Number(!b.notes) || Number(a.lat == null) - Number(b.lat == null) ||
  a.pricePcm - b.pricePcm || Number(!a.imageUrl) - Number(!b.imageUrl) || a.id.localeCompare(b.id)
