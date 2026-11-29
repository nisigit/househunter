-- Plain Postgres (works on Supabase, Neon, or a local container). Idempotent.

create table if not exists listings (
    id              text primary key,            -- "<source>:<source_id>"
    source          text not null,
    source_id       text not null,
    url             text not null,
    kind            text not null check (kind in ('whole', 'room')),
    title           text not null,
    price_amount    numeric not null,
    price_period    text not null,
    price_pcm       integer not null,
    lat             double precision,
    lng             double precision,
    address         text,
    outcode         text,
    bedrooms        integer,
    bathrooms       integer,
    property_type   text,
    room_options    jsonb not null default '[]',
    ensuite         boolean,
    housemates      integer,
    total_rooms     integer,
    max_sharers     integer,
    bills_included  boolean,
    furnished       text,
    available_from  date,
    listed_at       timestamptz,
    image_url       text,
    summary         text,
    agent           text,
    station_name    text,
    station_modes   text[],
    station_m       integer,
    detail_fetched  boolean not null default false,
    raw             jsonb not null default '{}',
    first_seen_at   timestamptz not null default now(),
    last_seen_at    timestamptz not null default now(),
    price_history   jsonb not null default '[]'   -- [{"at": ..., "price_pcm": ...}] on change
);
create index if not exists listings_first_seen on listings (first_seen_at desc);
create index if not exists listings_latlng on listings (lat, lng);

create table if not exists profiles (
    id          serial primary key,
    name        text not null,
    email       text,
    criteria    jsonb not null,
    active      boolean not null default true,
    created_at  timestamptz not null default now()
);
-- Criteria edits set updated_at; the poller re-checks recent listings when rematched_at is older.
alter table profiles add column if not exists updated_at timestamptz not null default now();
alter table profiles add column if not exists rematched_at timestamptz;

create table if not exists matches (
    profile_id   integer not null references profiles (id) on delete cascade,
    listing_id   text not null references listings (id) on delete cascade,
    unverified   text[] not null default '{}',
    matched_at   timestamptz not null default now(),
    notified_at  timestamptz,
    state        text not null default 'new' check (state in ('new', 'shortlisted', 'hidden', 'enquired')),
    notes        text,
    primary key (profile_id, listing_id)
);
create index if not exists matches_unnotified on matches (profile_id) where notified_at is null;

create table if not exists runs (
    id           serial primary key,
    source       text not null,
    started_at   timestamptz not null default now(),
    finished_at  timestamptz,
    seen         integer,
    new          integer,
    requests     integer,
    error        text
);

-- Public transport time from a listing to a profile's place (see househunter/commute.py), looked up once.
create table if not exists commutes (
    listing_id   text not null references listings (id) on delete cascade,
    dest_key     text not null,              -- "<lat>,<lng>@<HH:MM arrive by>"
    minutes      integer,                    -- null: TfL found no route
    summary      text,                       -- e.g. "Windrush line, District line"
    computed_at  timestamptz not null default now(),
    primary key (listing_id, dest_key)
);

-- Email alerts (Zoopla, OpenRent): a district-centre location from an outcode, not the home's own.
alter table listings add column if not exists location_approx boolean not null default false;

-- How far each source's alert emails have been read, per mailbox (see househunter/alerts). Each mail is read
-- once: UIDs only grow within one UIDVALIDITY, and a new UIDVALIDITY starts again from the lookback window.
create table if not exists alert_checkpoints (
    source       text not null,
    mailbox      text not null,              -- hash of host, address and folder: never the address itself
    uidvalidity  bigint not null,
    last_uid     bigint not null,
    updated_at   timestamptz not null default now(),
    primary key (source, mailbox)
);

-- One row, written by `python -m househunter.trigger install`: Supabase pg_cron starts each poll with a GitHub
-- token (kept in Supabase Vault, never here), and the digest warns before that token expires.
create table if not exists poll_trigger (
    id                boolean primary key default true check (id),
    token_expires_at  timestamptz,               -- null: no expiry, or unknown
    updated_at        timestamptz not null default now()
);

-- Supabase serves the public schema over its Data API to anyone holding the project's anon key.
-- RLS with no policies closes that door; the worker connects as the table owner, which bypasses RLS.
alter table listings enable row level security;
alter table profiles enable row level security;
alter table matches enable row level security;
alter table runs enable row level security;
alter table commutes enable row level security;
alter table alert_checkpoints enable row level security;
alter table poll_trigger enable row level security;

-- Cross-source duplicates (see househunter/dedupe.py): listings believed to be the same property, one per
-- source, share a group_id; null means the listing stands alone. dedupe_at is when the poller last looked
-- for its duplicates, so it re-checks only listings sighted since. listing_splits holds pairs the user said
-- are different flats: the poller never puts them in one group again.
create sequence if not exists listing_group_ids;
alter table listings add column if not exists group_id bigint;
alter table listings add column if not exists dedupe_at timestamptz;
create index if not exists listings_group on listings (group_id) where group_id is not null;
create table if not exists listing_splits (
    a           text not null references listings (id) on delete cascade,
    b           text not null references listings (id) on delete cascade,
    created_at  timestamptz not null default now(),
    primary key (a, b),
    check (a < b)
);
alter table listing_splits enable row level security;
-- "Not the same flat" in the web app: take a listing out of its group, for good. Both flats keep the
-- group's review state and sent mark: which listing the user acted on (or was emailed) can't be told apart,
-- so the split shows both, side by side in the same tab, for the user to sort out.
create or replace function split_listing(listing text) returns void language plpgsql as $$
declare g bigint;
begin
    select group_id into g from listings where id = listing;
    if g is null then return; end if;
    -- Lock the group in id order, as the poller's merge does, then re-read in case it changed meanwhile.
    perform 1 from listings where group_id = g or id = listing order by id for update;
    select group_id into g from listings where id = listing;
    if g is null then return; end if;
    insert into listing_splits (a, b)
        select least(listing, id), greatest(listing, id) from listings where group_id = g and id <> listing
        on conflict do nothing;
    update listings set group_id = null where id = listing;
    update listings set group_id = null where group_id = g and (select count(*) from listings where group_id = g) < 2;
end $$;
-- Only the web app (table owner) calls it; keep it off Supabase's Data API roles.
revoke execute on function split_listing(text) from public;
do $$ begin
    if exists (select 1 from pg_roles where rolname = 'anon') then
        revoke execute on function split_listing(text) from anon, authenticated;
    end if;
end $$;
