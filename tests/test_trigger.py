"""The pg_cron poll trigger. Local Postgres has no pg_cron, pg_net or Vault, so the database tests install small
stand-ins with the same names and signatures (see STUBS) and check what install, status and uninstall do with them.
Needs TEST_DATABASE_URL like test_db.py; the pure tests run without it."""

import os
from datetime import UTC, date, datetime

import httpx
import psycopg
import pytest

from househunter import db, trigger

URL = os.environ.get("TEST_DATABASE_URL")
TOKEN = "github_pat_test_one"
EXPIRES = datetime(2027, 11, 29, 12, tzinfo=UTC)

STUBS = """
drop schema if exists vault, cron, net cascade;
create schema vault;
create schema cron;
create schema net;

create table vault.secrets (id uuid primary key default gen_random_uuid(), name text unique, secret text,
                            description text);
create view vault.decrypted_secrets as select id, name, description, secret as decrypted_secret from vault.secrets;
create function vault.create_secret(new_secret text, new_name text default null, new_description text default '')
    returns uuid language sql as $$
    insert into vault.secrets (name, secret, description) values (new_name, new_secret, new_description) returning id $$;
create function vault.update_secret(secret_id uuid, new_secret text default null) returns void language sql as $$
    update vault.secrets set secret = coalesce(new_secret, secret) where id = secret_id $$;

create table cron.job (jobid bigserial primary key, jobname text unique, schedule text, command text,
                       active boolean not null default true);
create table cron.job_run_details (runid bigserial, jobid bigint, status text, start_time timestamptz,
                                   return_message text);
create function cron.schedule(job_name text, schedule text, command text) returns bigint language sql as $$
    insert into cron.job (jobname, schedule, command) values (job_name, schedule, command)
    on conflict (jobname) do update set schedule = excluded.schedule, command = excluded.command returning jobid $$;
create function cron.unschedule(job_name text) returns boolean language sql as $$
    delete from cron.job where jobname = job_name returning true $$;

-- http_post records each request and answers at once with net.reply's status code.
create table net.reply (status_code integer);
insert into net.reply values (204);
create table net.calls (id bigserial primary key, url text, body jsonb, headers jsonb, timeout_milliseconds integer);
create table net._http_response (id bigint, status_code integer, content text, timed_out boolean, error_msg text,
                                 created timestamptz not null default now());
create function net.http_post(url text, body jsonb default '{}', params jsonb default '{}',
                              headers jsonb default '{"Content-Type": "application/json"}',
                              timeout_milliseconds integer default 2000) returns bigint language plpgsql as $$
declare rid bigint;
begin
    insert into net.calls (url, body, headers, timeout_milliseconds)
        values (http_post.url, http_post.body, http_post.headers, http_post.timeout_milliseconds) returning id into rid;
    insert into net._http_response (id, status_code, content, timed_out)
        select rid, r.status_code, '{"message": "nope"}', false from net.reply r;
    return rid;
end $$;
"""


@pytest.fixture
def conn(monkeypatch):
    if not URL:
        pytest.skip("TEST_DATABASE_URL not set")
    c = db.connect(URL)
    c.execute("drop table if exists alert_checkpoints, poll_trigger, listing_splits, commutes, matches, profiles, runs, listings cascade")
    db.apply_schema(c)
    c.execute(STUBS)
    monkeypatch.setattr(trigger, "ensure_extensions", lambda conn: None)  # the stubs stand in for the extensions
    yield c
    c.execute("drop schema if exists vault, cron, net cascade")
    c.close()


def install(conn, token=TOKEN, expires=EXPIRES):
    trigger.install(conn, token, "someone/househunter", expires, sleep=lambda s: None)


def secrets(conn) -> list[tuple[str, str]]:
    return [(r["name"], r["secret"]) for r in conn.execute("select name, secret from vault.secrets")]


def test_dispatch_sql_reads_the_token_from_vault():
    sql = trigger.dispatch_sql("someone/househunter")
    assert "https://api.github.com/repos/someone/househunter/actions/workflows/poll.yml/dispatches" in sql
    assert "from vault.decrypted_secrets where name = 'househunter_github_token'" in sql
    assert '\'{"ref": "main"}\'::jsonb' in sql


@pytest.mark.parametrize("repo", ["someone/house'; drop table runs; --", "nope", "a/b/c", "a/b c"])
def test_dispatch_sql_rejects_odd_repos(repo):
    with pytest.raises(ValueError):
        trigger.dispatch_sql(repo)


def test_parse_expiry():
    assert trigger.parse_expiry("2027-11-29 12:00:00 UTC") == EXPIRES
    assert trigger.parse_expiry("2027-11-29 12:00:00 +0000") == EXPIRES
    assert trigger.parse_expiry(None) is None and trigger.parse_expiry("soon") is None


def github(status: int, body: dict | None = None, headers: dict | None = None) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.url.path == "/repos/someone/househunter/actions/workflows/poll.yml"
        return httpx.Response(status, json=body or {}, headers=headers or {})
    return httpx.Client(transport=httpx.MockTransport(handle))


def test_check_token():
    ok = github(200, {"state": "active"}, {"github-authentication-token-expiration": "2027-11-29 12:00:00 UTC"})
    assert trigger.check_token(TOKEN, "someone/househunter", ok) == EXPIRES
    assert trigger.check_token(TOKEN, "someone/househunter", github(200, {"state": "active"})) is None
    with pytest.raises(trigger.TriggerError, match="401"):
        trigger.check_token(TOKEN, "someone/househunter", github(401))
    with pytest.raises(trigger.TriggerError, match="404"):
        trigger.check_token(TOKEN, "someone/househunter", github(404))
    with pytest.raises(trigger.TriggerError, match="disabled_manually"):
        trigger.check_token(TOKEN, "someone/househunter", github(200, {"state": "disabled_manually"}))
    with pytest.raises(trigger.TriggerError, match="502"):
        trigger.check_token(TOKEN, "someone/househunter", github(502))

    def unreachable(request):
        raise httpx.ConnectError("no route", request=request)
    with pytest.raises(trigger.TriggerError, match="ConnectError") as e:
        trigger.check_token(TOKEN, "someone/househunter", httpx.Client(transport=httpx.MockTransport(unreachable)))
    assert TOKEN not in str(e.value)


def test_install_dispatches_once_then_schedules(conn):
    install(conn)
    assert secrets(conn) == [("househunter_github_token", TOKEN)]
    [job] = conn.execute("select jobname, schedule, command from cron.job").fetchall()
    assert job["jobname"] == "househunter-poll" and job["schedule"] == "7,37 6-23 * * *"
    assert TOKEN not in job["command"]
    [call] = conn.execute("select * from net.calls").fetchall()
    assert call["url"] == "https://api.github.com/repos/someone/househunter/actions/workflows/poll.yml/dispatches"
    assert call["body"] == {"ref": "main"}
    assert call["headers"] == {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "househunter-pg-cron",
                               "Content-Type": "application/json"}
    assert db.poll_token_expiry(conn) == EXPIRES

    # The scheduled job runs exactly the SQL install tested.
    conn.execute(job["command"])
    assert conn.execute("select count(*) from net.calls").fetchone()["count"] == 2


def test_install_again_rotates_the_token_in_place(conn):
    install(conn)
    install(conn, "github_pat_test_two", None)
    assert secrets(conn) == [("househunter_github_token", "github_pat_test_two")]
    assert conn.execute("select count(*) from cron.job").fetchone()["count"] == 1
    assert db.poll_token_expiry(conn) is None
    assert conn.execute("select count(*) from poll_trigger").fetchone()["count"] == 1


def test_rejected_dispatch_keeps_the_working_token_and_schedules_nothing(conn):
    conn.execute("update net.reply set status_code = 403")
    with pytest.raises(trigger.TriggerError, match="403"):
        install(conn)
    assert conn.execute("select count(*) from cron.job").fetchone()["count"] == 0
    assert secrets(conn) == []  # a rejected first token isn't left behind

    conn.execute("update net.reply set status_code = 204")
    install(conn)
    conn.execute("update net.reply set status_code = 401")
    with pytest.raises(trigger.TriggerError, match="401"):
        install(conn, "github_pat_test_bad", None)
    assert secrets(conn) == [("househunter_github_token", TOKEN)]
    assert db.poll_token_expiry(conn) == EXPIRES


def test_interrupted_install_puts_the_old_token_back(conn, monkeypatch):
    install(conn)

    def interrupted(*a, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(trigger, "dispatch_once", interrupted)
    with pytest.raises(KeyboardInterrupt):
        install(conn, "github_pat_test_two", None)
    assert secrets(conn) == [("househunter_github_token", TOKEN)]


def test_install_interrupted_while_storing_puts_the_old_token_back(conn, monkeypatch):
    # Ctrl-C can land after Vault took the new token but before store_token returned.
    install(conn)
    real = trigger.store_token

    def stored_then_interrupted(c, token):
        real(c, token)
        if token != TOKEN:
            raise KeyboardInterrupt
    monkeypatch.setattr(trigger, "store_token", stored_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        install(conn, "github_pat_test_two", None)
    assert secrets(conn) == [("househunter_github_token", TOKEN)]


def test_failed_restore_says_so_and_keeps_the_first_error(conn, monkeypatch, capsys):
    install(conn)
    conn.execute("update net.reply set status_code = 401")
    real = trigger.store_token

    def restore_fails(c, token):
        if token == TOKEN:
            raise psycopg.OperationalError("connection lost")
        real(c, token)
    monkeypatch.setattr(trigger, "store_token", restore_fails)
    with pytest.raises(trigger.TriggerError, match="401"):
        install(conn, "github_pat_test_bad", None)
    err = capsys.readouterr().err
    assert "Couldn't put the previous token back (OperationalError)" in err
    assert "github_pat" not in err and "connection lost" not in err


def test_no_response_is_a_failure(conn):
    conn.execute("delete from net.reply")
    assert trigger.dispatch_once(conn, trigger.dispatch_sql("someone/househunter"), timeout=0,
                                 sleep=lambda s: None) is None
    assert "no response" in trigger.dispatch_problem(None)
    ok = {"status_code": 200, "content": "", "timed_out": False, "error_msg": None}
    assert trigger.dispatch_problem(ok) is None
    assert "timed out" in trigger.dispatch_problem(ok | {"status_code": None, "timed_out": True})


def test_status_then_uninstall(conn):
    install(conn)
    db.start_run(conn, "rightmove")
    conn.execute("""insert into cron.job_run_details (jobid, status, start_time, return_message)
                    select jobid, 'succeeded', '2027-11-01 06:07+00', '1 row' from cron.job""")
    conn.execute("""insert into cron.job_run_details (jobid, status, start_time, return_message)
                    select jobid, 'failed', null, 'connection failed' from cron.job""")
    lines = "\n".join(trigger.status_lines(conn, today=date(2027, 11, 1)))
    assert "run (never started): failed (connection failed)\n  run 2027-11-01 06:07 UTC: succeeded" in lines
    assert "cron job househunter-poll: '7,37 6-23 * * *' UTC, active" in lines
    assert "token in Vault: yes" in lines and "expires 2027-11-29 (in 28 days)" in lines
    assert ": 204" in lines and "last poll started" in lines
    assert TOKEN not in lines

    assert trigger.uninstall(conn) == ["cron job househunter-poll", "Vault secret househunter_github_token"]
    assert secrets(conn) == [] and db.poll_token_expiry(conn) is None
    assert trigger.uninstall(conn) == []
    assert "no cron job named househunter-poll" in "\n".join(trigger.status_lines(conn))


def test_status_without_pg_cron(conn):
    conn.execute("drop schema cron cascade")
    assert trigger.status_lines(conn)[0].startswith("pg_cron is not enabled")
    assert trigger.uninstall(conn) == []
