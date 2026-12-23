-- Run once as database administrator in a dedicated project.
create table if not exists public.scheduler_ledger_entries (
  key text primary key, owner text not null, kind text not null, state text not null,
  updated bigint not null, expires bigint not null
);
alter table public.scheduler_ledger_entries enable row level security;
revoke all on public.scheduler_ledger_entries from anon, authenticated;
create or replace function public.scheduler_ledger(
  p_op text, p_key text, p_owner text, p_kind text, p_state text, p_ttl integer
) returns jsonb language plpgsql security invoker set search_path = public as $$
declare n bigint := extract(epoch from now())::bigint;
        changed integer; answer jsonb;
begin
  if p_op = 'claim' then
    delete from public.scheduler_ledger_entries where expires <= n;
    insert into public.scheduler_ledger_entries values (p_key,p_owner,p_kind,'claimed',n,n+p_ttl)
    on conflict (key) do update set state='claimed',updated=n,expires=n+p_ttl
      where scheduler_ledger_entries.state='retry';
    get diagnostics changed = row_count;
    return to_jsonb(changed=1);
  elsif p_op = 'set' then
    insert into public.scheduler_ledger_entries values (p_key,p_owner,p_kind,p_state,n,n+p_ttl)
    on conflict (key) do update set state=p_state,updated=n,expires=n+p_ttl;
    return 'true'::jsonb;
  elsif p_op = 'get' then
    select to_jsonb(state) into answer from public.scheduler_ledger_entries where key=p_key and expires>n;
    return coalesce(answer,'null'::jsonb);
  elsif p_op = 'list' then
    select jsonb_agg(to_jsonb(r)) into answer from
      (select kind,state,updated from public.scheduler_ledger_entries where owner=p_owner and expires>n
        and kind in ('event','standalone','scan') order by updated desc limit 25) r;
    return coalesce(answer,'[]'::jsonb);
  end if;
  raise exception 'Unsupported operation';
end; $$;
revoke all on function public.scheduler_ledger(text,text,text,text,text,integer) from public, anon, authenticated;
grant execute on function public.scheduler_ledger(text,text,text,text,text,integer) to service_role;
grant select, insert, update, delete on public.scheduler_ledger_entries to service_role;
