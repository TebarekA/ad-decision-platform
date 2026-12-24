"""Create the snapshot tables. Idempotent - safe to run on every deploy.

Runs DDL through the Supabase management API, which needs SUPABASE_ACCESS_TOKEN and
SUPABASE_PROJECT_REF - developer credentials, deliberately NOT in the app's required
set. The running app only ever needs SUPABASE_URL + SUPABASE_SERVICE_KEY, which reach
these tables over PostgREST once they exist.

    python scripts/migrate_snapshots.py            # show what would run
    python scripts/migrate_snapshots.py --apply
"""
from __future__ import annotations

import argparse
import os
import sys

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config  # noqa: E402,F401  - loads .env

API = "https://api.supabase.com/v1/projects/{ref}/database/query"

#: Each statement stands alone and is re-runnable. No statement drops anything: a
#: migration that can destroy a column is a migration nobody can safely re-run.
STATEMENTS: list[tuple[str, str]] = [
    ("account_snapshot", """
create table if not exists account_snapshot (
  client_key    text        not null,
  window_days   integer     not null,
  client        text,
  account_id    text,
  account_name  text,
  confidence    text,
  status        text        not null,
  detail        text,
  captured_at   timestamptz not null default now(),
  spend         numeric,
  leads         integer,
  impressions   bigint,
  clicks        bigint,
  cpl           numeric,
  cpm           numeric,
  ctr           numeric,
  opt_in        numeric,
  ads           integer,
  delivering    integer,
  needs_action  integer,
  verdicts      jsonb,
  primary key (client_key, window_days)
);"""),

    ("ad_verdict", """
create table if not exists ad_verdict (
  id           bigserial   primary key,
  run_id       text        not null,
  captured_at  timestamptz not null default now(),
  client_key   text        not null,
  client       text,
  account_id   text,
  window_days  integer     not null,
  ad_id        text        not null,
  ad_name      text,
  action       text        not null,
  reason       text,
  confidence   text,
  spend        numeric,
  leads        integer,
  impressions  bigint,
  clicks       bigint,
  cpl          numeric,
  cpm          numeric,
  ctr          numeric,
  opt_in       numeric,
  frequency    numeric
);"""),
    ("ix ad_verdict.run",    "create index if not exists ad_verdict_run_ix on ad_verdict (run_id);"),
    ("ix ad_verdict.ad",     "create index if not exists ad_verdict_ad_ix on ad_verdict (ad_id, captured_at desc);"),
    ("ix ad_verdict.client", "create index if not exists ad_verdict_client_ix on ad_verdict (client_key, captured_at desc);"),

    # The run log is the outcome instrument. accounts_seen high with verdicts_written
    # zero is the green-but-broken state; it must be visible without reading logs.
    ("snapshot_run", """
create table if not exists snapshot_run (
  run_id            text        primary key,
  started_at        timestamptz not null default now(),
  finished_at       timestamptz,
  window_days       integer,
  clients_total     integer,
  clients_ok        integer,
  clients_unmatched integer,
  clients_no_ads    integer,
  clients_error     integer,
  ads_seen          integer,
  verdicts_written  integer,
  host              text,
  detail            text
);"""),

    # The outcome number that matters most: did the account rows actually land?
    # It was missing from the first cut, so /sweepz reported it as null - which reads
    # as "unknown" for the one field that distinguishes a working sweep from a sweep
    # that visited every client and stored nothing. Added separately so the migration
    # stays re-runnable against a database that already has the table.
    ("snapshot_run.accounts_written",
     "alter table snapshot_run add column if not exists accounts_written integer;"),
    ("snapshot_run.history",
     "alter table snapshot_run add column if not exists history boolean;"),
    ("ad_current.vertical_llm",
     "alter table ad_current add column if not exists vertical_llm text;"),
    ("snapshot_run.llm_usd",
     "alter table snapshot_run add column if not exists llm_usd numeric;"),
    ("snapshot_run.llm_calls",
     "alter table snapshot_run add column if not exists llm_calls integer;"),
    ("snapshot_run.postpass",
     "alter table snapshot_run add column if not exists postpass jsonb;"),
    ("snapshot_run.north_star",
     "alter table snapshot_run add column if not exists north_star jsonb;"),

    ("llm_response", """
create table if not exists llm_response (
  id             bigserial   primary key,
  created_at     timestamptz not null default now(),
  input_hash     text        not null,
  job            text,
  scope          text,
  scope_key      text,
  subject_ad_id  text,
  exemplar_ad_id text,
  client_key     text,
  client         text,
  ad_name        text,
  run_id         text,
  window_days    integer,
  inputs         text,
  response       jsonb,
  model          text,
  tokens_in      integer,
  tokens_out     integer,
  usd            numeric
);"""),
    ("ix llm_response.hash",    "create index if not exists llm_response_hash_ix on llm_response (input_hash, created_at desc);"),
    ("ix llm_response.subject", "create index if not exists llm_response_subject_ix on llm_response (subject_ad_id, created_at desc);"),
    ("ix llm_response.scope",   "create index if not exists llm_response_scope_ix on llm_response (scope, scope_key, created_at desc);"),
    ("ix llm_response.client",  "create index if not exists llm_response_client_ix on llm_response (client_key, created_at desc);"),
    ("ad_current.llm_latest", "alter table ad_current add column if not exists llm_latest jsonb;"),
    ("ad_state.llm_latest",   "alter table ad_state   add column if not exists llm_latest jsonb;"),
    ("ad_current.phash2",     "alter table ad_current add column if not exists phash2 text;"),
    ("ad_state.phash2",       "alter table ad_state   add column if not exists phash2 text;"),
    # last sweep's tips, so the next sweep can keep a reference that still qualifies (17.29)
    ("ad_state.suggestions",  "alter table ad_state   add column if not exists suggestions jsonb;"),


    # Every ACTIVE ad, as of the last sweep. Separate from ad_verdict on purpose:
    # this one is UPSERTED every pass so it is always current (~1,540 rows), while
    # ad_verdict is appended once a day for delivering ads only and is the history.
    # Writing all 1,540 hourly into the history table would be 1.1M rows a month to
    # say the same thing.
    ("ad_current", """
create table if not exists ad_current (
  ad_id        text        not null,
  window_days  integer     not null,
  run_id       text        not null,
  captured_at  timestamptz not null default now(),
  client_key   text        not null,
  client       text,
  account_id   text,
  ads_manager  text,
  ad_name      text,
  action       text        not null,
  reason       text,
  confidence   text,
  owner        text,
  rank         integer,
  spend        numeric,
  leads        integer,
  impressions  bigint,
  clicks       bigint,
  cpl          numeric,
  cpm          numeric,
  ctr          numeric,
  opt_in       numeric,
  frequency    numeric,
  created_at   timestamptz,
  primary key (ad_id, window_days)
);"""),
    ("ad_current.north_star", """
alter table ad_current add column if not exists ns_cpm        double precision;
alter table ad_current add column if not exists ns_ctr        double precision;
alter table ad_current add column if not exists ns_ctr_all    double precision;
alter table ad_current add column if not exists ns_opt_in     double precision;
alter table ad_current add column if not exists ns_cpl        double precision;
alter table ad_current add column if not exists ns_n          integer;
alter table ad_current add column if not exists ns_relaxation integer;
alter table ad_current add column if not exists ns_note       text;"""),
    ("ad_current.sop_metrics", """
alter table ad_current add column if not exists clicks_all         integer;
alter table ad_current add column if not exists reach              integer;
alter table ad_current add column if not exists landing_page_views integer;"""),
    # Bucket dimensions. Derived by app/engine/classify.py, stored so the board can
    # filter on them and so a later sweep can be compared with an earlier one.
    ("ad_current.dimensions", """
alter table ad_current add column if not exists objective        text;
alter table ad_current add column if not exists objective_family text;
alter table ad_current add column if not exists destination      text;
alter table ad_current add column if not exists season           text;
alter table ad_current add column if not exists offer            text;
alter table ad_current add column if not exists spend_band       text;
alter table ad_current add column if not exists audience_type    text;
alter table ad_current add column if not exists vertical         text;
alter table ad_current add column if not exists creative_id      text;
alter table ad_current add column if not exists phash            text;
alter table ad_current add column if not exists lead_gen_form_id text;
alter table ad_current add column if not exists is_dynamic       boolean;
alter table ad_current add column if not exists region           text;
alter table ad_current add column if not exists climate          text;
alter table ad_current add column if not exists market_size      text;"""),
    ("ad_current.postpass", """
alter table ad_current add column if not exists vertical_source   text;
alter table ad_current add column if not exists creative_hook     text;
alter table ad_current add column if not exists creative_format   text;
alter table ad_current add column if not exists creative_concept  text;
alter table ad_current add column if not exists creative_offer    text;
alter table ad_current add column if not exists suggestion_action text;
alter table ad_current add column if not exists suggestion_reason text;
alter table ad_current add column if not exists suggestion_source text;
alter table ad_current add column if not exists suggestion_note   text;
alter table ad_current add column if not exists creative_note     text;
alter table ad_current add column if not exists suggestion_key    text;
alter table ad_current add column if not exists suggestion_evidence jsonb;
alter table ad_current add column if not exists suggestions        jsonb;
alter table ad_current add column if not exists adset_budget       numeric;
alter table ad_current add column if not exists adset_budget_kind  text;
alter table ad_state   add column if not exists adset_budget       numeric;
alter table ad_state   add column if not exists adset_budget_kind  text;
-- the ad write's outcome, per run: offered / written / duplicates_collapsed / rows_failed
alter table snapshot_run add column if not exists ads_written integer;
alter table snapshot_run add column if not exists write       jsonb;
alter table ad_state   add column if not exists phash             text;
alter table ad_state   add column if not exists creative_hook     text;
alter table ad_state   add column if not exists creative_format   text;
alter table ad_state   add column if not exists creative_concept  text;
alter table ad_state   add column if not exists creative_offer    text;
alter table ad_state   add column if not exists vertical_llm      text;
alter table ad_state   add column if not exists instagram_media_id text;
alter table ad_state   add column if not exists image_hash        text;
alter table ad_current add column if not exists instagram_media_id text;
alter table ad_current add column if not exists image_hash        text;
alter table ad_current add column if not exists video_id          text;
alter table ad_current add column if not exists body              text;
alter table ad_current add column if not exists title             text;
alter table ad_current add column if not exists cta_type          text;"""),
    ("ad_current.creative_v2", """
alter table ad_current add column if not exists creative_main       text;
alter table ad_current add column if not exists creative_transcript text;
alter table ad_current add column if not exists creative_desc_v     smallint;
alter table ad_current add column if not exists cta_dynamic         boolean;
alter table ad_state   add column if not exists creative_main       text;
alter table ad_state   add column if not exists creative_transcript text;
alter table ad_state   add column if not exists creative_desc_v     smallint;"""),
    ("ad_current.campaign", """
alter table ad_current add column if not exists campaign_id   text;
alter table ad_current add column if not exists campaign_name text;
alter table ad_current add column if not exists adset_id      text;
alter table ad_current add column if not exists adset_name    text;"""),
    # When Meta last touched the ad. The 48h edit gate turns on this value, so the
    # board could show a verdict of "still re-learning" without showing the date it
    # was re-learning from. Added separately so the migration still re-runs against a
    # database that already has the table.
    ("ad_current.last_edited",
     "alter table ad_current add column if not exists last_edited_at timestamptz;"),

    ("ix ad_current.campaign",
     "create index if not exists ad_current_campaign_ix on ad_current (client_key, campaign_id);"),

    ("ix ad_current.run",    "create index if not exists ad_current_run_ix on ad_current (run_id);"),
    ("ix ad_current.action", "create index if not exists ad_current_action_ix on ad_current (action, spend desc);"),
    ("ix ad_current.client", "create index if not exists ad_current_client_ix on ad_current (client_key);"),

    # --- change history -------------------------------------------------------
    # ad_current is UPSERTED, so it only ever holds the latest pass and cannot answer
    # "what changed". These two can: ad_state is the last known state of every ad we
    # have ever seen, keyed on Meta's own ad id, which never changes for the life of
    # the ad; ad_change is the append-only record of every difference between one
    # sweep and the next.
    #
    # Why a separate state table rather than reading ad_current: the sweep asks Meta
    # for ACTIVE ads only, so a paused ad does not come back at all. Its absence IS
    # the signal, and you cannot detect an absence against a table that was just
    # overwritten with the same absence.
    ("ad_state", """
create table if not exists ad_state (
  ad_id          text        primary key,
  first_seen_at  timestamptz not null default now(),
  last_seen_at   timestamptz not null default now(),
  last_seen_run  text,
  active         boolean     not null default true,
  account_id     text,
  client_key     text,
  client         text,
  ads_manager    text,
  campaign_id    text,
  campaign_name  text,
  adset_id       text,
  adset_name     text,
  ad_name        text,
  created_at     timestamptz,
  last_edited_at timestamptz,
  action         text,
  reason         text,
  confidence     text
);"""),
    ("ix ad_state.client", "create index if not exists ad_state_client_ix on ad_state (client_key);"),

    # Append-only. `verdict_before` is the verdict the ad carried on the sweep BEFORE
    # the one that detected the change - which is the whole point: an ad that was cut
    # has no current verdict, so reading the detecting sweep would always answer
    # "gone". It is copied off the state row being replaced.
    ("ad_change", """
create table if not exists ad_change (
  id                bigserial   primary key,
  detected_at       timestamptz not null default now(),
  run_id            text,
  ad_id             text        not null,
  change_type       text        not null,
  account_id        text,
  client_key        text,
  client            text,
  ads_manager       text,
  campaign_id       text,
  campaign_name     text,
  ad_name           text,
  status_before     text,
  status_after      text,
  verdict_before    text,
  verdict_before_reason text,
  verdict_before_confidence text,
  detail            text
);"""),
    ("ix ad_change.when",   "create index if not exists ad_change_when_ix on ad_change (detected_at desc);"),
    ("ix ad_change.client", "create index if not exists ad_change_client_ix on ad_change (client_key, detected_at desc);"),

    ("platform columns", """
alter table ad_current       add column if not exists platform text not null default 'meta';
alter table ad_verdict       add column if not exists platform text not null default 'meta';
alter table ad_state         add column if not exists platform text not null default 'meta';
alter table ad_change        add column if not exists platform text not null default 'meta';
alter table account_snapshot add column if not exists platform text not null default 'meta';
alter table ad_current       add column if not exists approval_status text;
alter table account_snapshot drop constraint if exists account_snapshot_pkey;
alter table account_snapshot add primary key (client_key, platform, window_days);
create index if not exists ad_current_platform_ix on ad_current (platform, window_days, run_id);
create index if not exists ad_verdict_platform_ix on ad_verdict (platform, captured_at);"""),
    ("ix ad_change.type",   "create index if not exists ad_change_type_ix on ad_change (change_type, detected_at desc);"),
    ("ix ad_change.ad",     "create index if not exists ad_change_ad_ix on ad_change (ad_id, detected_at desc);"),

    # Single-runner guard. Two gunicorn workers both sweeping would double every
    # Meta call and race the writes.
    ("refresh_lease", """
create table if not exists refresh_lease (
  name        text        primary key,
  holder      text        not null,
  acquired_at timestamptz not null default now(),
  expires_at  timestamptz not null
);"""),
    ("access_status", """
create table if not exists access_status (
  item_key   text        primary key,
  done       boolean     not null default false,
  updated_by text,
  updated_at timestamptz not null default now()
);"""),

    ("ad_daily view", """
drop view if exists ad_daily;
create view ad_daily as
select distinct on (client_key, window_days, ad_id, (captured_at at time zone 'America/New_York')::date)
  client_key, client, account_id, window_days, ad_id, ad_name, platform,
  (captured_at at time zone 'America/New_York')::date as day,
  captured_at, spend, impressions, clicks, leads, cpm, ctr, opt_in
from ad_verdict
order by client_key, window_days, ad_id, (captured_at at time zone 'America/New_York')::date, captured_at desc;
grant select on ad_daily to service_role;"""),

    ("ad_verdict_first view", """
drop view if exists ad_verdict_first;
create view ad_verdict_first as
select ad_id, action, client_key, client, platform,
       min(captured_at) as first_at,
       max(captured_at) as last_at
from ad_verdict
group by ad_id, action, client_key, client, platform;
grant select on ad_verdict_first to service_role;"""),

    ("verdict_status", """
create table if not exists verdict_status (
  id             bigserial   primary key,
  ad_id          text        not null,
  ad_name        text,
  client_key     text,
  client         text,
  account_id     text,
  ads_manager    text,
  campaign_name  text,
  action         text        not null,
  verdict_since  timestamptz not null default now(),
  opened_run     text,
  status         text        not null default 'pending',
  status_at      timestamptz,
  status_by      text,
  reject_reason  text,
  reject_note    text,
  confirmed_at   timestamptz,
  confirmed_type text,
  closed_at      timestamptz,
  closed_reason  text,
  last_seen_at   timestamptz
);
-- one open item per ad AND role: verdict_status_open_role_ix, created below with the role column (2026-09-15)
create index if not exists verdict_status_client_ix on verdict_status (client_key, closed_at);
grant select, insert, update, delete on table verdict_status to service_role;
alter table verdict_status enable row level security;"""),

    ("ad_current.secondary", """
alter table ad_current add column if not exists secondary_action text;
alter table ad_current add column if not exists secondary_reason text;"""),
    ("ad_verdict.secondary", """
alter table ad_verdict add column if not exists secondary_action text;
alter table ad_verdict add column if not exists secondary_reason text;"""),
    ("ad_state.secondary", """
alter table ad_state add column if not exists secondary_action text;
alter table ad_state add column if not exists secondary_reason text;"""),
    ("verdict_status.role", """
alter table verdict_status add column if not exists role text not null default 'primary';
drop index if exists verdict_status_open_ix;
create unique index if not exists verdict_status_open_role_ix on verdict_status (ad_id, role) where closed_at is null;"""),

    ("suggestion_status", """
create table if not exists suggestion_status (
  id              bigserial   primary key,
  client_key      text        not null,
  client          text,
  ads_manager     text,
  identity        text        not null,
  kind            text        not null,
  source_client   text,
  source_ad_id    text,
  source_ad_name  text,
  suggested_since date,
  opened_run      text,
  opened_at       timestamptz not null default now(),
  status          text        not null default 'pending',
  status_at       timestamptz,
  status_by       text,
  reject_reason   text,
  reject_note     text,
  closed_at       timestamptz,
  closed_reason   text,
  last_seen_at    timestamptz,
  ad_ids          jsonb
);
create unique index if not exists suggestion_status_open_ix on suggestion_status (client_key, identity) where closed_at is null;
create index if not exists suggestion_status_client_ix on suggestion_status (client_key, closed_at);
grant select, insert, update, delete on table suggestion_status to service_role;
alter table suggestion_status enable row level security;"""),
    ("email_subscription", """
create table if not exists email_subscription (
  id             bigserial   primary key,
  email          text        not null,
  name           text,
  send_hour      int         not null default 7,
  filters        jsonb,
  fields         jsonb,
  scope_manager  text,
  active         boolean     not null default true,
  created_by     text,
  created_at     timestamptz not null default now(),
  last_sent_at   timestamptz,
  last_count     int,
  last_error     text
);
grant select, insert, update, delete on table email_subscription to service_role;
alter table email_subscription enable row level security;"""),
    ("email_subscription.last_test_at", "alter table email_subscription add column if not exists last_test_at timestamptz;"),
    ("ad_suggestion", """
create table if not exists ad_suggestion (
  id            bigserial   primary key,
  ad_id         text        not null,
  window_days   integer     not null,
  identity      text        not null,
  source_ad_id  text        not null default '',
  kind          text,
  client_key    text,
  evidence      jsonb,
  first_at      timestamptz not null default now(),
  last_at       timestamptz not null default now(),
  run_first     text,
  run_last      text
);
create unique index if not exists ad_suggestion_key_ix on ad_suggestion (ad_id, window_days, identity, source_ad_id);
create index if not exists ad_suggestion_ad_ix on ad_suggestion (ad_id, window_days);
create or replace function ad_suggestion_keep_first() returns trigger language plpgsql as $fn$
begin
  new.first_at := old.first_at;
  new.run_first := old.run_first;
  return new;
end
$fn$;
drop trigger if exists ad_suggestion_keep_first_tg on ad_suggestion;
create trigger ad_suggestion_keep_first_tg before update on ad_suggestion for each row execute function ad_suggestion_keep_first();
grant select, insert, update, delete on table ad_suggestion to service_role;
alter table ad_suggestion enable row level security;"""),
    ("ad_current.thumbnail_url", "alter table ad_current add column if not exists thumbnail_url text;"),

    ("ad_current.v2", """
alter table ad_current add column if not exists v2_action               text;
alter table ad_current add column if not exists v2_reason               text;
alter table ad_current add column if not exists v2_reason_code          text;
alter table ad_current add column if not exists v2_confidence           text;
alter table ad_current add column if not exists v2_owner                text;
alter table ad_current add column if not exists v2_secondary_action     text;
alter table ad_current add column if not exists v2_secondary_reason     text;
alter table ad_current add column if not exists v2_secondary_confidence text;
alter table ad_current add column if not exists v2_eligibility          text;
alter table ad_current add column if not exists v2_route                text;
alter table ad_current add column if not exists v2_cpl_state            text;
alter table ad_current add column if not exists v2_volume_state         text;
alter table ad_current add column if not exists v2_target_cpl           numeric;
alter table ad_current add column if not exists v2_target_source        text;
alter table ad_current add column if not exists v2_findings             jsonb;
alter table ad_current add column if not exists v2_gates                jsonb;
alter table ad_current add column if not exists v2_execution            text;
alter table ad_current add column if not exists v2_blockers             jsonb;
alter table ad_current add column if not exists v2_flags                jsonb;
alter table ad_current add column if not exists v2_rule_version         text;
create index if not exists ad_current_v2_action_ix on ad_current (v2_action, spend desc);"""),
    ("ad_verdict.v2", """
alter table ad_verdict add column if not exists v2_action           text;
alter table ad_verdict add column if not exists v2_reason           text;
alter table ad_verdict add column if not exists v2_reason_code      text;
alter table ad_verdict add column if not exists v2_confidence       text;
alter table ad_verdict add column if not exists v2_secondary_action text;
alter table ad_verdict add column if not exists v2_secondary_reason text;"""),
    ("ad_state.v2", """
alter table ad_state add column if not exists v2_action           text;
alter table ad_state add column if not exists v2_reason           text;
alter table ad_state add column if not exists v2_confidence       text;
alter table ad_state add column if not exists v2_secondary_action text;
alter table ad_state add column if not exists v2_secondary_reason text;
alter table ad_state add column if not exists v2_flags            jsonb;"""),
    ("ad_change.v2", """
alter table ad_change add column if not exists v2_verdict_before        text;
alter table ad_change add column if not exists v2_verdict_before_reason text;"""),
    ("account_snapshot.v2", """
alter table account_snapshot add column if not exists v2_needs_action integer;
alter table account_snapshot add column if not exists v2_verdicts     jsonb;"""),
    ("snapshot_run.v2", "alter table snapshot_run add column if not exists v2 jsonb;"),
    ("ad_current.v2_explanation", "alter table ad_current add column if not exists v2_explanation jsonb;"),
    ("ad_verdict.v2_explanation", "alter table ad_verdict add column if not exists v2_explanation jsonb;"),
    ("ad_current.adset_state", """
alter table ad_current add column if not exists adset_start_at         timestamptz;
alter table ad_current add column if not exists adset_end_at           timestamptz;
alter table ad_current add column if not exists campaign_stop_at       timestamptz;
alter table ad_current add column if not exists adset_scheduled        boolean;
alter table ad_current add column if not exists adset_status           text;
alter table ad_current add column if not exists adset_budget_remaining numeric;"""),
    ("ad_state.change_fields", """
alter table ad_current add column if not exists link_url         text;
alter table ad_state   add column if not exists creative_id      text;
alter table ad_state   add column if not exists video_id         text;
alter table ad_state   add column if not exists link_url         text;
alter table ad_state   add column if not exists lead_gen_form_id text;"""),
    ("account_snapshot.v2_volume", """
alter table account_snapshot add column if not exists v2_volume_state     text;
alter table account_snapshot add column if not exists v2_client_leads     integer;
alter table account_snapshot add column if not exists v2_expected_leads   numeric;
alter table account_snapshot add column if not exists v2_lead_target      integer;
alter table account_snapshot add column if not exists v2_lead_period_days integer;"""),
    ("account_snapshot.v2_period", """
alter table account_snapshot add column if not exists v2_volume_basis text;
alter table account_snapshot add column if not exists v2_period_since text;
alter table account_snapshot add column if not exists v2_period_until text;"""),
    # The agreement panel's first-seen view, for the Phase 2 column.
    ("ad_verdict_first_v2 view", """
drop view if exists ad_verdict_first_v2;
create view ad_verdict_first_v2 as
select ad_id, v2_action as action, client_key, client, platform,
       min(captured_at) as first_at,
       max(captured_at) as last_at
from ad_verdict
where v2_action is not null
group by ad_id, v2_action, client_key, client, platform;
grant select on ad_verdict_first_v2 to service_role;"""),
    # The runtime switch (app/settings.py): one row per key. `verdict_engine` = v1 | v2.
    ("app_setting", """
create table if not exists app_setting (
  key         text        primary key,
  value       text,
  updated_at  timestamptz not null default now(),
  updated_by  text
);
grant select, insert, update, delete on table app_setting to service_role;
alter table app_setting enable row level security;"""),
    # The client's business targets (app/targets.py). A person writes; the sweep reads.
    ("client_target", """
create table if not exists client_target (
  client_key       text        primary key,
  client           text,
  target_cpl       numeric,
  lead_target      integer,
  lead_period_days integer     not null default 30,
  lead_scope       text        not null default 'client',
  note             text,
  set_by           text,
  set_at           timestamptz not null default now()
);
grant select, insert, update, delete on table client_target to service_role;
alter table client_target enable row level security;"""),
    ("platform columns (status, targets)", """
alter table verdict_status add column if not exists platform text not null default 'meta';
alter table client_target  add column if not exists platform text not null default 'meta';
alter table client_target drop constraint if exists client_target_pkey;
alter table client_target add primary key (client_key, platform);"""),

    ("grants + RLS", """
grant usage on schema public to service_role;
grant select, insert, update, delete on table
  account_snapshot, ad_verdict, ad_current, snapshot_run, refresh_lease,
  access_status, ad_state, ad_change, llm_response to service_role;
grant usage, select on all sequences in schema public to service_role;
alter table account_snapshot enable row level security;
alter table ad_verdict      enable row level security;
alter table snapshot_run    enable row level security;
alter table ad_current      enable row level security;
alter table refresh_lease   enable row level security;
alter table access_status   enable row level security;
alter table ad_state        enable row level security;
alter table ad_change       enable row level security;
alter table llm_response    enable row level security;"""),

    # PostgREST caches the schema. Without this the grants are correct in Postgres and
    # still 403 over HTTP until the next restart.
    ("reload PostgREST schema cache", "notify pgrst, 'reload schema';"),
]



def run(sql: str, ref: str, pat: str) -> tuple[bool, str]:
    r = requests.post(API.format(ref=ref), timeout=60,
                      headers={"Authorization": f"Bearer {pat}",
                               "Content-Type": "application/json"},
                      json={"query": sql})
    ok = r.status_code in (200, 201)
    return ok, ("" if ok else f"{r.status_code} {r.text[:200]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually run the DDL")
    args = ap.parse_args()

    ref = os.getenv("SUPABASE_PROJECT_REF", "").strip()
    pat = os.getenv("SUPABASE_ACCESS_TOKEN", "").strip()
    if not ref or not pat:
        print("[FAIL] SUPABASE_PROJECT_REF and SUPABASE_ACCESS_TOKEN required")
        return 2

    if not args.apply:
        print("DRY RUN - would create:")
        for name, _ in STATEMENTS:
            print(f"  -> {name}")
        print("\nre-run with --apply")
        return 0

    failed = 0
    for name, sql in STATEMENTS:
        ok, err = run(sql, ref, pat)
        print(f"  [{'OK' if ok else 'FAIL'}] {name}{'' if ok else '  ' + err}")
        failed += 0 if ok else 1

    ok, err = run(
        "select table_name from information_schema.tables "
        "where table_schema='public' order by 1", ref, pat)
    print("\ntables now:", err if not ok else "")
    if ok:
        r = requests.post(API.format(ref=ref), timeout=60,
                          headers={"Authorization": f"Bearer {pat}",
                                   "Content-Type": "application/json"},
                          json={"query": "select table_name from information_schema.tables "
                                         "where table_schema='public' order by 1"})
        for row in r.json():
            print("   ", row["table_name"])
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
