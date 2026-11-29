import 'server-only'
import { sql } from './db'
import type { Item, Profile } from './types'

export async function getProfiles(): Promise<Profile[]> {
  const rows = await sql()`
    select p.id, p.name, p.criteria,
           (select count(*) from matches m where m.profile_id = p.id and m.state = 'new')::int as "toReview"
    from profiles p where p.active order by p.id`
  return rows.map((r) => ({ id: r.id, name: r.name, criteria: r.criteria, toReview: r.toReview }))
}

export async function getItems(profileId: number): Promise<Item[]> {
  const rows = await sql()`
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
           l.station_m as "stationM",
           (select coalesce(jsonb_object_agg(c.dest_key, jsonb_build_object('minutes', c.minutes, 'summary', c.summary)), '{}')
              from commutes c where c.listing_id = l.id) as commutes
    from matches m join listings l on l.id = m.listing_id
    where m.profile_id = ${profileId}
    order by m.matched_at desc
    limit 1000`
  return rows as unknown as Item[]
}
