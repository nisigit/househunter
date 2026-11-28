'use client'

import { useActionState } from 'react'
import { logIn } from '../actions'

export function LoginForm() {
  const [state, action, pending] = useActionState(logIn, {})
  return (
    <form action={action} className="login-form">
      <label htmlFor="password">Password</label>
      <input id="password" name="password" type="password" autoComplete="current-password" required autoFocus
        aria-describedby={state.error ? 'login-error' : undefined} />
      {state.error && <p id="login-error" className="error" role="alert">{state.error}</p>}
      <button type="submit" className="btn btn-primary" disabled={pending}>
        {pending ? 'Logging in…' : 'Log in'}
      </button>
    </form>
  )
}
