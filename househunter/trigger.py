"""Start a poll every 30 minutes from Supabase, because GitHub's own schedule doesn't fire reliably.

    uv run --env-file .env python -m househunter.trigger install     # asks for the GitHub token, hidden
    uv run --env-file .env python -m househunter.trigger status
    uv run --env-file .env python -m househunter.trigger uninstall

A pg_cron job in the database asks GitHub to run poll.yml (the workflow-dispatch API, called through pg_net). It
signs in with a fine-grained token (this repository only, Actions: Read and write) that lives in Supabase Vault
and is read when the job runs, so the token is never in the repo, in the job's SQL, or in any log.
Run install again to replace the token; install checks a new token by starting one poll before it keeps it.
"""

import argparse
import getpass
import re
import subprocess
import sys
import time
from datetime import UTC, date, datetime

import httpx
import psycopg

from househunter import db

JOB = "househunter-poll"
SECRET = "househunter_github_token"
SCHEDULE = "7,37 6-23 * * *"  # UTC (pg_cron's default on Supabase): twice an hour, 06:07-23:37
WORKFLOW = "poll.yml"
API = "https://api.github.com"
GITHUB_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                  "User-Agent": "househunter-trigger"}
RESPONSE_WAIT_S = 30
INSTALL_COMMAND = "uv run --env-file .env python -m househunter.trigger install"

_REPO = re.compile(r"[\w-]+/[\w.-]+")


class TriggerError(Exception):
    """Something the user has to fix; the message says what."""


def dispatch_sql(repo: str) -> str:
    """The job's SQL: one workflow-dispatch request for main, signed with the token read from Vault at run time.
    `repo` must be owner/name (no quotes possible), so it can sit in the SQL as a literal."""
    if not _REPO.fullmatch(repo):
        raise ValueError(f"not an owner/name repository: {repo!r}")
    return f"""select net.http_post(
    url := '{API}/repos/{repo}/actions/workflows/{WORKFLOW}/dispatches',
    body := '{{"ref": "main"}}'::jsonb,
    headers := jsonb_build_object(
        'Authorization', 'Bearer ' || (select decrypted_secret from vault.decrypted_secrets where name = '{SECRET}'),
        'Accept', '{GITHUB_HEADERS["Accept"]}',
        'X-GitHub-Api-Version', '{GITHUB_HEADERS["X-GitHub-Api-Version"]}',
        'User-Agent', 'househunter-pg-cron',
        'Content-Type', 'application/json'),
    timeout_milliseconds := 10000)"""


def repo_from_git() -> str | None:
    """owner/name of this checkout's GitHub origin, if it has one."""
    try:
        url = subprocess.run(["git", "config", "--get", "remote.origin.url"], capture_output=True, text=True,
                             check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    m = re.search(r"github\.com[:/]([\w-]+/[\w.-]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


def parse_expiry(value: str | None) -> datetime | None:
    """GitHub's `github-authentication-token-expiration` header, e.g. '2027-11-29 12:00:00 UTC'."""
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S %z"):
        try:
            dt = datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


def check_token(token: str, repo: str, client: httpx.Client) -> datetime | None:
    """Fails fast on a mistyped or expired token, before anything is stored. Returns the token's expiry, if GitHub
    says. (Whether it may start runs only shows when install dispatches once.)"""
    try:
        r = client.get(f"{API}/repos/{repo}/actions/workflows/{WORKFLOW}",
                       headers=GITHUB_HEADERS | {"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as e:
        raise TriggerError(f"Couldn't reach GitHub ({type(e).__name__}). Try again in a minute.") from None
    if r.status_code == 401:
        raise TriggerError("GitHub rejected the token (401). Check you copied all of it and that it hasn't expired.")
    if r.status_code in (403, 404):
        raise TriggerError(f"The token can't see {repo}'s {WORKFLOW} ({r.status_code}). Give it access to that "
                           "repository with Actions: Read and write.")
    if r.status_code != 200:
        raise TriggerError(f"GitHub answered {r.status_code} when checking the token. Try again in a minute.")
    if (state := r.json().get("state")) != "active":
        raise TriggerError(f"{WORKFLOW} is {state} on GitHub: enable it in the repository's Actions tab first.")
    return parse_expiry(r.headers.get("github-authentication-token-expiration"))


def ensure_extensions(conn) -> None:
    """pg_cron runs the job; pg_net makes its HTTP request. Vault is on in every Supabase project."""
    conn.execute("create extension if not exists pg_cron with schema pg_catalog")
    conn.execute("create extension if not exists pg_net with schema extensions")


def _exists(conn, relation: str) -> bool:
    return conn.execute("select to_regclass(%s) is not null as e", (relation,)).fetchone()["e"]


def _secret(conn) -> dict | None:
    """The Vault row: {id, decrypted_secret}."""
    return conn.execute("select id, decrypted_secret from vault.decrypted_secrets where name = %s",
                        (SECRET,)).fetchone()


def store_token(conn, token: str) -> None:
    """Create the Vault secret, or replace its value. The token travels as a bound parameter, not in the SQL text."""
    if row := _secret(conn):
        conn.execute("select vault.update_secret(%s, %s)", (row["id"], token))
    else:
        conn.execute("select vault.create_secret(%s, %s, %s)",
                     (token, SECRET, "GitHub token that starts the househunter poll workflow"))


def delete_token(conn) -> bool:
    return bool(conn.execute("delete from vault.secrets where name = %s", (SECRET,)).rowcount)


def dispatch_once(conn, command: str, timeout: float = RESPONSE_WAIT_S, sleep=time.sleep) -> dict | None:
    """Run the job's SQL now and wait for pg_net's response row: {status_code, content, timed_out, error_msg},
    or None if none arrived in time."""
    request_id = next(iter(conn.execute(command).fetchone().values()))
    deadline = time.monotonic() + timeout
    while True:
        row = conn.execute("select status_code, content, timed_out, error_msg from net._http_response where id = %s",
                           (request_id,)).fetchone()
        if row or time.monotonic() > deadline:
            return row
        sleep(1)


def dispatch_problem(resp: dict | None) -> str | None:
    """None when GitHub accepted the dispatch (204, or 200 with run details); otherwise what went wrong."""
    if resp is None:
        return ("no response from GitHub in time. pg_net's background worker may be stopped: run "
                "`select net.worker_restart();` in the Supabase SQL editor, then install again")
    if resp["status_code"] and 200 <= resp["status_code"] < 300:
        return None
    if resp["timed_out"] or resp["error_msg"]:
        return f"request failed: {resp['error_msg'] or 'timed out'}"
    hint = {401: "the token is wrong or expired", 403: "the token lacks Actions: Read and write on this repository",
            404: "the token can't see this repository or workflow",
            422: "GitHub refused the dispatch (is the workflow disabled, or the branch missing?)"}
    return f"GitHub answered {resp['status_code']}: {hint.get(resp['status_code'], (resp['content'] or '')[:200])}"


def install(conn, token: str, repo: str, expires_at: datetime | None, sleep=time.sleep) -> None:
    """Store the token, prove it can start a run, then (re)schedule the job. On failure the previous token, if any,
    is put back (and a first, rejected token removed), so a bad replacement doesn't break a working trigger.
    Safe to repeat."""
    ensure_extensions(conn)
    db.apply_schema(conn)
    previous = _secret(conn)
    command = dispatch_sql(repo)
    try:
        store_token(conn, token)
        problem = dispatch_problem(dispatch_once(conn, command, sleep=sleep))
        if problem:
            raise TriggerError(problem)
    except BaseException:  # also Ctrl-C while waiting: never leave an untested token in place of a working one
        _put_back(conn, previous)
        raise
    conn.execute("select cron.schedule(%s, %s, %s)", (JOB, SCHEDULE, command))
    db.set_poll_token_expiry(conn, expires_at)


def _put_back(conn, previous: dict | None) -> None:
    """Undo store_token after a failed or interrupted install. Says so if that fails, rather than hiding the
    first error behind this one."""
    try:
        if previous:
            store_token(conn, previous["decrypted_secret"])
        else:
            delete_token(conn)  # a first token that never worked
    except psycopg.Error as e:
        if previous:
            print(f"  ✗ Couldn't put the previous token back ({type(e).__name__}), so polls may now use the new, "
                  "untested one. Run install again with a working token.", file=sys.stderr)


def uninstall(conn) -> list[str]:
    """Remove the job, the token and the stored expiry. Returns what was removed."""
    done = []
    if _exists(conn, "cron.job") and conn.execute("select 1 from cron.job where jobname = %s", (JOB,)).fetchone():
        conn.execute("select cron.unschedule(%s)", (JOB,))
        done.append(f"cron job {JOB}")
    if _exists(conn, "vault.secrets"):
        try:
            if delete_token(conn):
                done.append(f"Vault secret {SECRET}")
        except psycopg.errors.InsufficientPrivilege:
            print(f"  Couldn't delete the Vault secret {SECRET}: delete it in the Supabase dashboard "
                  "(Integrations > Vault).")
    db.apply_schema(conn)
    db.set_poll_token_expiry(conn, None)
    return done


def status_lines(conn, today: date | None = None) -> list[str]:
    today = today or date.today()
    if not _exists(conn, "cron.job"):
        return [f"pg_cron is not enabled: run {INSTALL_COMMAND}"]
    out = []
    job = conn.execute("select jobid, schedule, active from cron.job where jobname = %s", (JOB,)).fetchone()
    if not job:
        out.append(f"no cron job named {JOB}: run {INSTALL_COMMAND}")
    else:
        out.append(f"cron job {JOB}: '{job['schedule']}' UTC, {'active' if job['active'] else 'INACTIVE'}")
        # start_time stays null for a run that never got going (e.g. "connection failed"), so order by runid.
        for r in conn.execute("""select status, start_time, return_message from cron.job_run_details
                                 where jobid = %s order by runid desc limit 5""", (job["jobid"],)):
            msg = f" ({r['return_message']})" if r["status"] != "succeeded" else ""
            when = f"{r['start_time']:%Y-%m-%d %H:%M} UTC" if r["start_time"] else "(never started)"
            out.append(f"  run {when}: {r['status']}{msg}")
    has_secret = _exists(conn, "vault.decrypted_secrets") and _secret(conn) is not None
    out.append(f"token in Vault: {'yes' if has_secret else 'NO'}")
    if expires := db.poll_token_expiry(conn):
        days = (expires.date() - today).days
        out.append(f"token expires {expires:%Y-%m-%d}" + (" (EXPIRED)" if days < 0 else f" (in {days} days)"))
    if _exists(conn, "net._http_response"):
        rows = conn.execute("""select status_code, timed_out, error_msg, created from net._http_response
                               order by created desc limit 5""").fetchall()
        out.append("recent pg_net responses (kept 6 hours; 204 or 200 = GitHub started a poll):" if rows
                   else "no pg_net responses in the last 6 hours")
        for r in rows:
            result = r["status_code"] or ("timed out" if r["timed_out"] else r["error_msg"])
            out.append(f"  {r['created']:%Y-%m-%d %H:%M} UTC: {result}")
    last = db.last_poll_started(conn)
    out.append(f"last poll started: {last:%Y-%m-%d %H:%M} UTC" if last else "no polls recorded yet")
    return out


def ask_expiry() -> datetime | None:
    while True:
        raw = input("  GitHub didn't say when the token expires. Its expiry date (YYYY-MM-DD), "
                    "or Enter if it never expires: ").strip()
        if not raw:
            return None
        try:
            return datetime.combine(date.fromisoformat(raw), datetime.min.time(), UTC)
        except ValueError:
            print("  That isn't a YYYY-MM-DD date.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("action", choices=["install", "status", "uninstall"])
    ap.add_argument("--repo", help="owner/name (default: this checkout's GitHub origin)")
    args = ap.parse_args()
    conn = db.connect()

    if args.action == "status":
        print("\n".join(status_lines(conn)))
        return
    if args.action == "uninstall":
        done = uninstall(conn)
        print(f"Removed: {', '.join(done)}." if done else "Nothing to remove.")
        print("Revoke the token on GitHub too. Nothing starts polls now; run one by hand with: gh workflow run poll.yml")
        return

    repo = args.repo or repo_from_git()
    if not repo:
        sys.exit("Couldn't tell which GitHub repository this is; pass --repo owner/name.")
    if not _REPO.fullmatch(repo):
        sys.exit(f"--repo should look like owner/name, not {repo!r}.")
    token = getpass.getpass("  Paste the GitHub token (hidden): ").strip()
    if not token:
        sys.exit("No token given.")
    try:
        with httpx.Client(timeout=20) as client:
            expires = check_token(token, repo, client)
        expires = expires or ask_expiry()
        print("  Token works. Saving it in Supabase Vault and starting one poll to prove it can…")
        install(conn, token, repo, expires)
    except TriggerError as e:
        sys.exit(f"  ✗ {e}")
    print(f"  ✓ GitHub accepted the dispatch. Polls now start at :07 and :37, 06:07-23:37 UTC ('{SCHEDULE}').")
    if expires:
        print(f"  The token expires on {expires:%-d %B %Y}. Put a reminder in your calendar a week before: make a new")
        print("  token and run this again. Digest emails sent in the last 14 days also warn.")
    print("  Check any time with: uv run --env-file .env python -m househunter.trigger status")


if __name__ == "__main__":
    main()
