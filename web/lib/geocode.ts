import 'server-only'

export type Located = { lat: number; lng: number; name: string }

const POSTCODE = /^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$/i
const STATION_MODES = 'tube,overground,dlr,elizabeth-line,tram,national-rail'

/** A full UK postcode (postcodes.io) or a station name (TfL StopPoint search). */
export async function locate(query: string): Promise<Located | { error: string }> {
  const q = query.trim()
  try {
    if (POSTCODE.test(q)) {
      const r = await fetch(`https://api.postcodes.io/postcodes/${encodeURIComponent(q.replace(/\s+/g, ''))}`,
        { cache: 'no-store', signal: AbortSignal.timeout(10_000) })
      if (r.status === 404) return { error: `${q.toUpperCase()} isn’t a known postcode.` }
      if (!r.ok) return { error: 'The postcode lookup isn’t responding. Try a station name instead.' }
      const { result } = await r.json()
      return { lat: result.latitude, lng: result.longitude, name: result.postcode }
    }
    const r = await fetch(`https://api.tfl.gov.uk/StopPoint/Search/${encodeURIComponent(q)}?modes=${STATION_MODES}&maxResults=5`,
      { cache: 'no-store', signal: AbortSignal.timeout(10_000) })
    if (!r.ok) return { error: 'The station search isn’t responding. Try a postcode instead.' }
    const { matches } = (await r.json()) as { matches: { name: string; lat: number; lon: number }[] }
    if (!matches?.length) return { error: `No station called “${q}”. Check the spelling or use a postcode.` }
    const exact = matches.find((m) => m.name.toLowerCase().startsWith(q.toLowerCase())) ?? matches[0]
    return { lat: exact.lat, lng: exact.lon, name: exact.name }
  } catch {
    return { error: 'Couldn’t look that up. Check your connection and try again.' }
  }
}
