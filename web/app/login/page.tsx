import { LoginForm } from './form'

export const metadata = { title: 'Log in · househunter' }

export default function LoginPage() {
  return (
    <main className="login">
      <div className="login-box">
        <h1 className="wordmark">househunter</h1>
        <p className="muted">Your London matches, on a map.</p>
        <LoginForm />
      </div>
    </main>
  )
}
