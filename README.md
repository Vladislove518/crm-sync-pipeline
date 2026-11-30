# CRM Sync Pipeline: Bitrix24 -> Email Platforms

A nightly sync that takes deals and contacts from Bitrix24 CRM and updates customer profiles in the
email marketing platforms (Altcraft, later Mindbox), so trigger campaigns always work on fresh data.
In production it syncs 8,000+ contacts per run with no manual exports.

> Demo copy of a project that runs in production. Keys, client data and company names are removed,
> so it won't run as is. The working repos are private, I can show them on a call.

## How it works

```
bitrix_client.py   paginated REST API reads with retries (rate limits, dropped connections),
                   live dictionaries of pipelines, stages, sources and list fields
      |
mapping.py         deal + contact -> platform profile: stage, pipeline, amount, source, manager,
                   dates, phone normalization, list fields
      |
sync.py            update existing profiles (match by email) and add new ones with triggers
sync_mindbox.py    disabled, so a new contact doesn't get a welcome chain by mistake;
                   parallel workers for the second platform
      |
known_emails_store.py   remembers what was already sent
```

## Engineering details

- Dry run first: `--dry-run --limit 50` shows exactly what would be sent.
- Offline tests: with fake data (`test_offline.py`): no real credentials needed.
- Safe unsubscribes: a bug where the sync re-subscribed people who had unsubscribed was found
  and fixed; unsubscribe status is never overwritten from the CRM.
- Scheduled with GitHub Actions cron, later moved to a VPS cron job.

## Stack

Python, requests, Bitrix24 REST API, Altcraft API, Mindbox API, GitHub Actions.

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env
python test_offline.py
python sync.py --limit 50 --dry-run
```
