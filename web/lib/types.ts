export const STATES = ['new', 'shortlisted', 'enquired', 'hidden'] as const
export type MatchState = (typeof STATES)[number]

export type Area = {
  center?: [number, number] // [lng, lat]
  radius_m?: number
  polygon?: [number, number][]
  outcodes?: string[]
  label?: string
}

export type Destination = {
  label: string
  lat: number
  lng: number
  max_minutes?: number
  arrive_by?: string
}

export type Criteria = {
  kinds: ('whole' | 'room')[]
  min_price_pcm?: number
  max_price_pcm?: number
  min_bedrooms?: number
  max_bedrooms?: number
  ensuite_only?: boolean
  max_sharers?: number
  bills_included?: boolean
  areas?: Area[]
  max_station_m?: number
  station_modes?: string[]
  available_by?: string
  commutes?: Destination[]
}

export type Profile = { id: number; name: string; criteria: Criteria; toReview: number }

export type RoomOption = { price_pcm: number; room_type: string | null; ensuite: boolean | null }

/** Another site's listing of the same flat (see househunter/dedupe.py). */
export type Copy = {
  id: string
  source: string
  url: string
  pricePcm: number
  notes: string // the note on this copy's match, if it matched and has one
}

export type Item = {
  id: string
  state: MatchState
  notes: string
  unverified: string[]
  matchedMs: number
  source: string
  url: string
  title: string
  kind: 'whole' | 'room'
  pricePcm: number
  priceAmount: number
  pricePeriod: string
  lat: number | null
  lng: number | null
  locationApprox: boolean // lat/lng is the postcode district's centre (email alerts), not the home
  address: string | null
  bedrooms: number | null
  propertyType: string | null
  roomOptions: RoomOption[]
  ensuite: boolean | null
  maxSharers: number | null
  billsIncluded: boolean | null
  furnished: string | null
  availableFrom: string | null // YYYY-MM-DD
  imageUrl: string | null
  agent: string | null
  stationName: string | null
  stationModes: string[] | null
  stationM: number | null
  commutes: Record<string, { minutes: number | null; summary: string | null }> // by destKey()
  copies: Copy[] // the same flat on other sites: one card stands for all of them
}
