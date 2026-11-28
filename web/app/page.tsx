import { getItems, getProfiles } from '@/lib/data'
import { requireSession } from '@/lib/session'
import { Board } from './board'
import { logOut } from './actions'

export default async function Home({ searchParams }: { searchParams: Promise<{ p?: string }> }) {
  await requireSession()
  const { p } = await searchParams
  const profiles = await getProfiles()
  const profile = profiles.find((x) => String(x.id) === p) ?? profiles[0]
  const items = profile ? await getItems(profile.id) : []
  const today = new Date().toLocaleDateString('en-CA', { timeZone: 'Europe/London' }) // YYYY-MM-DD

  return (
    <div className="app">
      <header className="topbar">
        <span className="wordmark">househunter</span>
        <nav className="profiles" aria-label="Profiles">
          {profiles.map((x) => (
            <a key={x.id} href={`/?p=${x.id}`} className="profile-tab"
              aria-current={x.id === profile?.id ? 'page' : undefined}>
              {x.name}
              {x.toReview > 0 && <span className="count" aria-label={`${x.toReview} to review`}>{x.toReview}</span>}
            </a>
          ))}
        </nav>
        <form action={logOut}><button className="btn btn-quiet">Log out</button></form>
      </header>
      {profile ? (
        <Board key={profile.id} profileId={profile.id} criteria={profile.criteria} initialItems={items} today={today} />
      ) : (
        <main className="empty">
          <h2>No search profiles yet</h2>
          <p>Add one with <code>uv run python scripts/add_profile.py</code>, and matches will show up here
            after the next poll.</p>
        </main>
      )}
    </div>
  )
}
