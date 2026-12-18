-- Run via `supabase db query --linked --file supabase/email_alerts.sql`
-- (or paste into the Supabase SQL editor). Safe to re-run.
--
-- Requires subscribers_lockdown.sql to have run first (it provides the
-- password check and throttle used below).
--
-- WHY: carrier email-to-text gateways are failing (T-Mobile rejects the
-- monitor's mail, AT&T's gateway is shut down, Verizon's is being retired), so
-- alerts move to plain email. The site now signs people up by email address.
-- Text alerts are kept only for rows the owner explicitly flags with
-- sms_allowed -- set it once, by hand, for your own number:
--
--   update subscribers set sms_allowed = true where phone_number = '<your 10 digits>';
--
-- (Deliberately not in this file: the repo is public.) Other existing text
-- rows stay in the table but the monitor no longer sends to them.
--
-- ORDER: run this BEFORE deploying the matching docs/rentals.js.

-- 1. Email rows have no phone number; texts become opt-in per row.
alter table subscribers alter column phone_number drop not null;
alter table subscribers add column if not exists sms_allowed boolean not null default false;

-- 2. Shared threshold validation (same rules the site has always enforced).
create or replace function _clean_thresholds(p_thresholds jsonb)
returns jsonb
language plpgsql
immutable
set search_path = public
as $$
declare
  v_clean jsonb := '{}'::jsonb;
  v_key text;
  v_val jsonb;
begin
  if p_thresholds is null or jsonb_typeof(p_thresholds) <> 'object' then
    raise exception 'invalid thresholds' using errcode = '22023';
  end if;
  for v_key, v_val in select key, value from jsonb_each(p_thresholds) loop
    if v_key not in ('0', '1', '2', '3')
       or jsonb_typeof(v_val) <> 'number'
       or (v_val #>> '{}')::numeric <= 0
       or (v_val #>> '{}')::numeric > 100000 then
      raise exception 'invalid thresholds' using errcode = '22023';
    end if;
    v_clean := v_clean || jsonb_build_object(v_key, v_val);
  end loop;
  if v_clean = '{}'::jsonb then
    raise exception 'set a max price for at least one bedroom count' using errcode = '22023';
  end if;
  return v_clean;
end;
$$;
revoke execute on function _clean_thresholds(jsonb) from public, anon, authenticated;

-- Normalizes and validates an address. Carrier SMS gateway domains are
-- refused so the email form can't be used to sign up for texts, which are
-- owner-only now.
create or replace function _clean_email(p_email text)
returns text
language plpgsql
immutable
set search_path = public
as $$
declare
  v_email text := lower(btrim(coalesce(p_email, '')));
  v_domain text;
begin
  if length(v_email) > 254 or v_email !~ '^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$' then
    raise exception 'invalid email address' using errcode = '22023';
  end if;
  v_domain := split_part(v_email, '@', 2);
  if v_domain in ('txt.att.net', 'vtext.com', 'tmomail.net', 'mymetropcs.com', 'sms.myboostmobile.com',
                  'sms.cricketwireless.net', 'email.uscc.net', 'msg.fi.google.com', 'vzwpix.com',
                  'mms.att.net', 'messaging.sprintpcs.com') then
    raise exception 'use a regular email address, not a phone text address' using errcode = '22023';
  end if;
  return v_email;
end;
$$;
revoke execute on function _clean_email(text) from public, anon, authenticated;

-- 3. Email subscription functions. A bad password returns
--    {"status": "invalid_password"} instead of raising, so the failure row the
--    throttle records isn't rolled back (see subscribers_lockdown.sql).
create or replace function subscribe_email(p_password text, p_email text, p_thresholds jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = public
as $$
declare
  v_email text;
  v_thresholds jsonb;
begin
  if not _signup_password_ok(p_password) then
    return jsonb_build_object('status', 'invalid_password');
  end if;
  v_email := _clean_email(p_email);
  v_thresholds := _clean_thresholds(p_thresholds);
  -- Never take over a text row that happens to share the address.
  if exists (select 1 from subscribers where gateway_email = v_email and carrier is distinct from 'Email') then
    return jsonb_build_object('status', 'address_in_use');
  end if;
  insert into subscribers (phone_number, carrier, gateway_email, active, thresholds)
  values (null, 'Email', v_email, true, v_thresholds)
  on conflict (gateway_email) do update
    set active = true, thresholds = excluded.thresholds;
  return jsonb_build_object('status', 'ok');
end;
$$;
revoke execute on function subscribe_email(text, text, jsonb) from public;
grant execute on function subscribe_email(text, text, jsonb) to anon, authenticated;

create or replace function get_email_settings(p_password text, p_email text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = public
as $$
declare
  v_thresholds jsonb;
begin
  if not _signup_password_ok(p_password) then
    return jsonb_build_object('status', 'invalid_password');
  end if;
  select thresholds into v_thresholds
    from subscribers
    where gateway_email = lower(btrim(coalesce(p_email, ''))) and carrier = 'Email';
  if not found then
    return jsonb_build_object('status', 'ok', 'found', false);
  end if;
  return jsonb_build_object('status', 'ok', 'found', true, 'thresholds', v_thresholds);
end;
$$;
revoke execute on function get_email_settings(text, text) from public;
grant execute on function get_email_settings(text, text) to anon, authenticated;

-- Returns "ok" whether or not the address was subscribed, so it can't be used
-- to test which addresses are on the list. Only removes email rows.
create or replace function unsubscribe_email(p_password text, p_email text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = public
as $$
begin
  if not _signup_password_ok(p_password) then
    return jsonb_build_object('status', 'invalid_password');
  end if;
  delete from subscribers
    where gateway_email = lower(btrim(coalesce(p_email, ''))) and carrier = 'Email';
  return jsonb_build_object('status', 'ok');
end;
$$;
revoke execute on function unsubscribe_email(text, text) from public;
grant execute on function unsubscribe_email(text, text) to anon, authenticated;

-- 4. The site can no longer create or change text subscriptions.
drop function if exists subscribe_number(text, text, text, jsonb);
drop function if exists get_subscriber_settings(text, text);
drop function if exists unsubscribe_number(text, text);
