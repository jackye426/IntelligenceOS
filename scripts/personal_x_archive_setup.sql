-- Additive setup for the personal X archive mirror. This is intentionally not
-- numbered into the existing SQL chain until the target project is confirmed.
-- Only the server-side service role can access this personal research corpus.
begin;

create table if not exists public.personal_x_accounts (
    handle text primary key,
    user_id text,
    backfill_status text,
    last_status text not null,
    checked_at timestamptz not null
);

create table if not exists public.personal_x_posts (
    id text primary key,
    handle text not null references public.personal_x_accounts(handle),
    user_id text not null,
    published_at timestamptz not null,
    url text not null,
    text text not null,
    kind text not null check (kind in ('original', 'quote'))
);

create table if not exists public.personal_x_metrics (
    post_id text not null references public.personal_x_posts(id),
    day date not null,
    captured_at timestamptz not null,
    source text not null,
    public_counts jsonb not null check (jsonb_typeof(public_counts) = 'object'),
    primary key (post_id, day)
);

create index if not exists personal_x_posts_published_idx
    on public.personal_x_posts (published_at desc, id desc);
create index if not exists personal_x_posts_handle_published_idx
    on public.personal_x_posts (handle, published_at desc, id desc);
create index if not exists personal_x_metrics_latest_idx
    on public.personal_x_metrics (post_id, captured_at desc, day desc);

-- A delayed or retried sync must not roll back a newer collector observation.
create or replace function public.personal_x_keep_newer_account()
returns trigger language plpgsql security invoker set search_path = '' as $$
begin
    if new.checked_at < old.checked_at then
        return old;
    end if;
    return new;
end;
$$;
revoke all on function public.personal_x_keep_newer_account() from public, anon, authenticated;
drop trigger if exists personal_x_account_freshness on public.personal_x_accounts;
create trigger personal_x_account_freshness before update on public.personal_x_accounts
    for each row execute function public.personal_x_keep_newer_account();

create or replace function public.personal_x_keep_newer_metric()
returns trigger language plpgsql security invoker set search_path = '' as $$
begin
    if new.captured_at < old.captured_at then
        return old;
    end if;
    return new;
end;
$$;
revoke all on function public.personal_x_keep_newer_metric() from public, anon, authenticated;
drop trigger if exists personal_x_metric_freshness on public.personal_x_metrics;
create trigger personal_x_metric_freshness before update on public.personal_x_metrics
    for each row execute function public.personal_x_keep_newer_metric();

alter table public.personal_x_accounts enable row level security;
alter table public.personal_x_posts enable row level security;
alter table public.personal_x_metrics enable row level security;

create or replace view public.personal_x_posts_latest
with (security_invoker = true) as
select p.*, m.day as metric_day, m.captured_at as metrics_captured_at,
       m.source as metrics_source, m.public_counts
from public.personal_x_posts p
left join lateral (
    select day, captured_at, source, public_counts
    from public.personal_x_metrics
    where post_id = p.id
    order by captured_at desc, day desc
    limit 1
) m on true;

revoke all on public.personal_x_accounts, public.personal_x_posts,
    public.personal_x_metrics, public.personal_x_posts_latest
    from public, anon, authenticated, service_role;
grant select, insert, update on public.personal_x_accounts, public.personal_x_posts,
    public.personal_x_metrics to service_role;
grant select on public.personal_x_posts_latest to service_role;

notify pgrst, 'reload schema';
commit;
