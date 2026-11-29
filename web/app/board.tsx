'use client'

import dynamic from 'next/dynamic'
import { useEffect, useMemo, useRef, useState, useTransition } from 'react'
import { setNotes, setState, splitListing } from './actions'
import { Places } from './places'
import { commuteMinutes, describe, destKey, facts, MODE_COLOURS, MODE_NAMES, money, priceNote, sourceName, UNVERIFIED, walkMinutes } from '@/lib/format'
import type { Criteria, Item, MatchState } from '@/lib/types'

const MatchMap = dynamic(() => import('./map'), { ssr: false, loading: () => <div className="map-loading" /> })

const TABS: { state: MatchState; label: string }[] = [
  { state: 'new', label: 'To review' },
  { state: 'shortlisted', label: 'Shortlisted' },
  { state: 'enquired', label: 'Enquired' },
  { state: 'hidden', label: 'Hidden' },
]

type Sorter = { label: string; fn: (a: Item, b: Item, c: Criteria) => number }
const SORTS = {
  newest: { label: 'Newest', fn: (a, b) => b.matchedMs - a.matchedMs },
  cheapest: { label: 'Cheapest', fn: (a, b) => a.pricePcm - b.pricePcm },
  station: { label: 'Nearest station', fn: (a, b) => (a.stationM ?? 1e9) - (b.stationM ?? 1e9) },
  commute: {
    label: 'Shortest commute',  // to the profile's first place
    fn: (a, b, c) => (commuteMinutes(a, c.commutes![0]) ?? 1e9) - (commuteMinutes(b, c.commutes![0]) ?? 1e9),
  },
} satisfies Record<string, Sorter>
type SortKey = keyof typeof SORTS

export function Board({ profileId, criteria, initialItems, today }: {
  profileId: number; criteria: Criteria; initialItems: Item[]; today: string
}) {
  const [items, setItems] = useState(initialItems)
  const [tab, setTab] = useState<MatchState>('new')
  const [sort, setSort] = useState<SortKey>('newest')
  const [selected, setSelected] = useState<string | null>(null)
  const [hovered, setHovered] = useState<string | null>(null)
  const [view, setView] = useState<'list' | 'map'>('list')
  const [error, setError] = useState<string | null>(null)
  const [, startTransition] = useTransition()
  const listRef = useRef<HTMLOListElement>(null)

  const counts = useMemo(() => {
    const c: Record<MatchState, number> = { new: 0, shortlisted: 0, enquired: 0, hidden: 0 }
    for (const i of items) c[i.state]++
    return c
  }, [items])
  const shown = useMemo(() => items.filter((i) => i.state === tab).sort((a, b) => SORTS[sort].fn(a, b, criteria)),
    [items, tab, sort, criteria])
  const sortKeys = (Object.keys(SORTS) as SortKey[]).filter((k) => k !== 'commute' || criteria.commutes?.length)

  function update(id: string, patch: Partial<Item>, save: () => Promise<void>) {
    const before = items
    setItems((xs) => xs.map((x) => (x.id === id ? { ...x, ...patch } : x)))
    setError(null)
    startTransition(async () => {
      try { await save() } catch {
        setItems(before)
        setError('That change didn’t save. Check your connection and try again.')
      }
    })
  }
  const move = (id: string, state: MatchState) => update(id, { state }, () => setState(profileId, id, state))
  const saveNotes = (id: string, notes: string) => update(id, { notes }, () => setNotes(profileId, id, notes))
  // "Not the same flat": the copy becomes its own card in the same tab (if it matched); never grouped again.
  function split(copyId: string) {
    if (!confirm('Show this as a different flat? It gets its own card, and the two won’t be grouped again.')) return
    setError(null)
    startTransition(async () => {
      try { setItems(await splitListing(profileId, copyId)) } catch {
        setError('That change didn’t save. Check your connection and try again.')
      }
    })
  }

  // A pin click selects the card: bring it into view.
  useEffect(() => {
    if (!selected) return
    listRef.current?.querySelector(`[data-id="${CSS.escape(selected)}"]`)
      ?.scrollIntoView({ block: 'nearest', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' })
  }, [selected])

  return (
    <div className="board" data-view={view}>
      <section className="list-pane" aria-label="Matches">
        <div className="toolbar">
          <div className="tabs" role="tablist" aria-label="Review state">
            {TABS.map((t) => (
              <button key={t.state} role="tab" aria-selected={tab === t.state} className="tab"
                onClick={() => { setTab(t.state); setSelected(null) }}>
                {t.label} <span className="tab-count">{counts[t.state]}</span>
              </button>
            ))}
          </div>
          <div className="toolbar-end">
          <Places profileId={profileId} places={criteria.commutes ?? []} />
          <label className="sort">
            <span className="visually-hidden">Sort by</span>
            <select value={sort} onChange={(e) => setSort(e.target.value as SortKey)}>
              {sortKeys.map((k) => <option key={k} value={k}>{SORTS[k].label}</option>)}
            </select>
          </label>
          </div>
        </div>
        {error && <p className="error banner" role="alert">{error}</p>}
        {shown.length === 0 ? (
          <EmptyTab tab={tab} />
        ) : (
          <ol className="cards" ref={listRef}>
            {shown.map((item) => (
              <Card key={item.id} item={item} criteria={criteria} today={today}
                selected={selected === item.id}
                onSelect={() => setSelected(item.id)}
                onHover={(on) => setHovered(on ? item.id : null)}
                onMove={(s) => move(item.id, s)}
                onNotes={(n) => saveNotes(item.id, n)}
                onSplit={split} />
            ))}
          </ol>
        )}
      </section>
      <section className="map-pane" aria-label="Map">
        <MatchMap items={shown} areas={criteria.areas ?? []} places={criteria.commutes ?? []} selected={selected} hovered={hovered}
          shortlisted={tab === 'shortlisted'} onSelect={(id) => { setSelected(id); setView('list') }} />
      </section>
      <button className="view-toggle btn btn-primary" onClick={() => setView(view === 'list' ? 'map' : 'list')}>
        {view === 'list' ? 'Show map' : 'Show list'}
      </button>
    </div>
  )
}

function EmptyTab({ tab }: { tab: MatchState }) {
  const text: Record<MatchState, string> = {
    new: 'Nothing to review. New matches arrive here and in your inbox after each poll.',
    shortlisted: 'Nothing shortlisted yet. Shortlist places from To review to compare them here.',
    enquired: 'No enquiries yet. Mark a place as enquired once you’ve contacted the agent or landlord.',
    hidden: 'Nothing hidden. Hidden places stay out of your list and your emails.',
  }
  return <p className="empty-tab">{text[tab]}</p>
}

function Card({ item, criteria, today, selected, onSelect, onHover, onMove, onNotes, onSplit }: {
  item: Item; criteria: Criteria; today: string; selected: boolean
  onSelect: () => void; onHover: (on: boolean) => void
  onMove: (s: MatchState) => void; onNotes: (n: string) => void; onSplit: (copyId: string) => void
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(item.notes)
  const note = priceNote(item)
  const details = facts(item, today)

  return (
    <li className="card" data-id={item.id} aria-current={selected || undefined}
      onMouseEnter={() => onHover(true)} onMouseLeave={() => onHover(false)} onClick={onSelect}>
      <a className="thumb" href={item.url} target="_blank" rel="noreferrer" tabIndex={-1} aria-hidden>
        {item.imageUrl?.startsWith('https://')
          ? <img src={item.imageUrl} alt="" loading="lazy" referrerPolicy="no-referrer" />
          : <span className="thumb-none" />}
      </a>
      <div className="card-body">
        <p className="price">
          {money(item.pricePcm)}<span className="per"> pcm</span>
          {note && <span className="price-note">{note}</span>}
        </p>
        <h3 className="what">
          <a href={item.url} target="_blank" rel="noreferrer">{describe(item, criteria)}</a>
        </h3>
        {item.address && <p className="address">{item.address}{item.locationApprox && <span className="muted"> · approximate location</span>}</p>}
        {item.stationName && item.stationM != null && (
          <p className="station">
            <span className="modes" aria-hidden>
              {(item.stationModes ?? []).map((m) => <i key={m} style={{ background: MODE_COLOURS[m] }} />)}
            </span>
            <span>{item.stationName}</span>
            <span className="muted">{walkMinutes(item.stationM)} min walk</span>
            <span className="visually-hidden">({(item.stationModes ?? []).map((m) => MODE_NAMES[m]).join(', ')})</span>
          </p>
        )}
        {(criteria.commutes ?? []).map((d) => {
          const info = item.commutes[destKey(d)]
          if (!info) return null
          return (
            <p className="commute" key={destKey(d)}>
              <span className="commute-place">{d.label}</span>{' '}
              {info.minutes == null ? <span className="muted">no public transport route</span> : <>
                <b>{info.minutes} min</b> <span className="muted">by {info.summary}</span>
              </>}
            </p>
          )
        })}
        {details.length > 0 && <p className="facts">{details.join(', ')}</p>}
        {item.unverified.length > 0 && (
          <p className="unverified">{item.unverified.map((u) => UNVERIFIED[u] ?? u).join('. ')}</p>
        )}
        {item.copies.length > 0 && (
          <ul className="copies" onClick={(e) => e.stopPropagation()}>
            {item.copies.map((c) => (
              <li key={c.id}>
                Also on <a href={c.url} target="_blank" rel="noreferrer">
                  {sourceName(c.source)} ({money(c.pricePcm)})</a>
                <button className="btn btn-quiet btn-small" onClick={() => onSplit(c.id)}>Not the same flat</button>
              </li>
            ))}
          </ul>
        )}
        {editing ? (
          <textarea className="notes-edit" value={draft} autoFocus rows={3} maxLength={4000}
            placeholder="Viewing times, questions for the agent…"
            onClick={(e) => e.stopPropagation()}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={() => { setEditing(false); if (draft.trim() !== item.notes) onNotes(draft) }} />
        ) : item.notes ? (
          <p className="notes">{item.notes}</p>
        ) : null}
        {item.copies.filter((c) => c.notes).map((c) => (
          <p className="notes" key={c.id}><span className="muted">On {sourceName(c.source)}:</span> {c.notes}</p>
        ))}
        <div className="actions" onClick={(e) => e.stopPropagation()}>
          {item.state === 'new' && <>
            <button className="btn btn-shortlist" onClick={() => onMove('shortlisted')}>Shortlist</button>
            <button className="btn btn-quiet" onClick={() => onMove('hidden')}>Hide</button>
          </>}
          {item.state === 'shortlisted' && <>
            <button className="btn btn-primary" onClick={() => onMove('enquired')}>Mark enquired</button>
            <button className="btn btn-quiet" onClick={() => onMove('new')}>Remove from shortlist</button>
          </>}
          {item.state === 'enquired' && (
            <button className="btn btn-quiet" onClick={() => onMove('shortlisted')}>Back to shortlist</button>
          )}
          {item.state === 'hidden' && <button className="btn btn-quiet" onClick={() => onMove('new')}>Unhide</button>}
          {!editing && (
            <button className="btn btn-quiet" onClick={() => { setDraft(item.notes); setEditing(true) }}>
              {item.notes ? 'Edit note' : 'Add note'}
            </button>
          )}
          <span className="source">{sourceName(item.source)}</span>
        </div>
      </div>
    </li>
  )
}
