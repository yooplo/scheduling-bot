-- Additive migration; run as DB administrator before deploying private state features.
create table if not exists public.scheduler_user_state_entries (
  owner text not null, namespace text not null, key text not null,
  value jsonb not null, expires timestamptz,
  primary key(owner,namespace,key),
  check (length(owner)<=24 and length(namespace)<=64 and length(key)<=128),
  check (octet_length(value::text)<=140000)
);
alter table public.scheduler_user_state_entries enable row level security;
revoke all on public.scheduler_user_state_entries from public, anon, authenticated;
create or replace function public.scheduler_user_state(
  p_op text,p_owner text,p_namespace text,p_key text,p_value jsonb,p_ttl integer
) returns jsonb language plpgsql security invoker set search_path=public as $$
declare result jsonb; expiry timestamptz;
begin
  if p_owner !~ '^[1-9][0-9]{0,23}$' or length(p_namespace) not between 1 and 64
     or length(p_key)>128 or p_ttl not between 0 and 2592000 then
    raise exception 'Invalid state parameters';
  end if;
  delete from public.scheduler_user_state_entries where expires<=now();
  if p_op='write' then
    expiry := case when p_ttl=0 then null else now()+make_interval(secs=>p_ttl) end;
    insert into public.scheduler_user_state_entries values(p_owner,p_namespace,p_key,p_value,expiry)
    on conflict(owner,namespace,key) do update set value=excluded.value,expires=excluded.expires;
    return 'true'::jsonb;
  elsif p_op='scan' then
    select jsonb_object_agg(key,value) into result from public.scheduler_user_state_entries
      where owner=p_owner and namespace=p_namespace and (expires is null or expires>now());
    return coalesce(result,'{}'::jsonb);
  elsif p_op='read' then
    select value into result from public.scheduler_user_state_entries
      where owner=p_owner and namespace=p_namespace and key=p_key and (expires is null or expires>now());
  elsif p_op='consume' then
    delete from public.scheduler_user_state_entries
      where owner=p_owner and namespace=p_namespace and key=p_key and (expires is null or expires>now())
      returning value into result;
  elsif p_op='delete' then
    delete from public.scheduler_user_state_entries where owner=p_owner and namespace=p_namespace and key=p_key;
    return 'true'::jsonb;
  else
    raise exception 'Unsupported state operation';
  end if;
  return coalesce(result,'null'::jsonb);
end; $$;
revoke all on function public.scheduler_user_state(text,text,text,text,jsonb,integer) from public, anon, authenticated;
grant execute on function public.scheduler_user_state(text,text,text,text,jsonb,integer) to service_role;
grant select, insert, update, delete on public.scheduler_user_state_entries to service_role;
