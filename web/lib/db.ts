import 'server-only'
import postgres from 'postgres'

// One connection per server instance; the Supabase pooler does the real pooling.
const g = globalThis as unknown as { sql?: postgres.Sql }

export function sql(): postgres.Sql {
  if (!g.sql) {
    const url = process.env.DATABASE_URL
    if (!url) throw new Error('DATABASE_URL is not set')
    g.sql = postgres(url, { max: 1, idle_timeout: 20, prepare: false })
  }
  return g.sql
}
