'use client'

import { useActionState, useRef, useTransition } from 'react'
import { addPlace, removePlace, type PlaceFormState } from './actions'
import type { Destination } from '@/lib/types'

export function Places({ profileId, places }: { profileId: number; places: Destination[] }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [state, add, adding] = useActionState<PlaceFormState, FormData>(addPlace.bind(null, profileId), {})
  const [removing, startRemove] = useTransition()

  return (
    <>
      <button type="button" className="btn btn-outline" onClick={() => dialog.current?.showModal()}>
        {places.length ? `Commute places (${places.length})` : 'Add commute places'}
      </button>
      <dialog ref={dialog} className="places" aria-labelledby="places-title">
        <h2 id="places-title">Commute places</h2>
        <p className="muted">
          For each match, TfL works out the public transport journey to these places, arriving by your
          chosen time on a weekday. Matches over a place’s limit are dropped, except ones you’ve shortlisted
          or enquired about.
        </p>

        {places.length > 0 && (
          <ul className="place-list">
            {places.map((p, i) => (
              <li key={`${p.label}-${p.lat}-${p.lng}-${i}`}>
                <div>
                  <strong>{p.label}</strong>
                  <span className="muted">
                    {' '}arrive by {p.arrive_by ?? '09:00'},{' '}
                    {p.max_minutes ? `${p.max_minutes} min at most` : 'time shown, no limit'}
                  </span>
                </div>
                <button type="button" className="btn btn-quiet" disabled={removing}
                  onClick={() => startRemove(() => removePlace(profileId, i))}>Remove</button>
              </li>
            ))}
          </ul>
        )}

        <form action={add} className="place-form">
          <label>Name<input name="label" required maxLength={40} placeholder="Work"
            defaultValue={state.values?.label} /></label>
          <label>Postcode or station<input name="where" required maxLength={80}
            placeholder="EC2A 4NE or Old Street" defaultValue={state.values?.where} /></label>
          <div className="place-form-row">
            <label>Max journey (min)<input name="max" type="number" min={5} max={180} inputMode="numeric"
              placeholder="No limit" defaultValue={state.values?.max} /></label>
            <label>Arrive by<input name="arrive" type="time" required
            defaultValue={state.values?.arrive ?? '09:00'} /></label>
          </div>
          {state.error && <p className="error" role="alert">{state.error}</p>}
          {state.added && !adding && <p className="ok" role="status">{state.added} Journey times appear after the next
            poll, within about half an hour.</p>}
          <div className="place-form-actions">
            <button type="button" className="btn btn-quiet" onClick={() => dialog.current?.close()}>Done</button>
            <button type="submit" className="btn btn-primary" disabled={adding}>{adding ? 'Finding…' : 'Add place'}</button>
          </div>
        </form>
      </dialog>
    </>
  )
}
