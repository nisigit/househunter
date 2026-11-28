import { NextResponse, type NextRequest } from 'next/server'
import { SESSION_COOKIE, isValidSession } from './lib/auth'

export async function proxy(req: NextRequest) {
  if (await isValidSession(req.cookies.get(SESSION_COOKIE)?.value)) return NextResponse.next()
  return NextResponse.redirect(new URL('/login', req.nextUrl))
}

export const config = {
  matcher: ['/((?!login|_next/static|_next/image|favicon.ico|icon.svg|maplibre-gl-worker.mjs).*)'],
}
