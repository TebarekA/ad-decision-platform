# Ad Decision Platform

A dashboard and rules engine that reviews Meta, Google and TikTok ads across many client accounts. For each ad it recommends what to do (cut, fix, keep or scale), explains why, and suggests a specific edit.

It only recommends. It never changes an ad account.

This is a clean portfolio copy. Every client, person, account and figure in it is invented sample data.

## What it does

- **Board:** every active client with spend, cost per lead and the ads that need work
- **Verdicts:** a decision per ad, with the reason and the numbers behind it
- **Suggestions:** offers, creative and copy ideas taken from comparable ads that perform better
- **Exact edits:** an AI-written change, checked by code before anyone sees it
- **Tracking:** verdict status, change history, trends and CSV export
- **Roles:** managers see their own clients, admins see all of them

## Architecture

```mermaid
flowchart LR
  Meta[Meta Ads] --> Worker[Scheduled sweep]
  Google[Google Ads] --> Worker
  TikTok[TikTok Ads] --> Worker
  Roster[Client roster] --> Worker
  Worker --> Engine[Verdict engine]
  Engine --> Compare[Compare with similar ads]
  Compare --> LLM[AI analysis of copy, images and video]
  LLM --> Checks[Code checks]
  Checks --> DB[(PostgreSQL)]
  DB --> Web[Flask dashboard]
  Web --> Team[Ads managers]
```

The web pages read stored results and make no ad platform calls to build the board. A database lease stops two sweeps from running at once.

## Logic worth reading

| Problem | How it is handled | Where |
|---|---|---|
| Judging an ad too early | Spend and age gates hold the verdict until there is enough data | `app/engine/diagnose.py` |
| Fair comparison | Each ad is measured against its own account's medians | `app/engine/baselines.py` |
| Finding the real cause | A ladder checks cost to show, then clicks, landing page, then leads, and names the first weak step | `app/engine/diagnose_v2.py` |
| Avoiding bad cuts | Fatigue, recent edits and comments are checked before a cut is advised | `app/engine/diagnose.py` |
| Learning across accounts | Similar ads are grouped, and the group's best performers become the target | `app/engine/northstar.py` |
| Same creative, many ads | Perceptual image hashes link copies of one creative | `app/creative.py`, `app/engine/identity.py` |
| Invented AI output | A suggestion is rejected if it quotes words or numbers that are not in the ads | `app/exact_edit.py` |
| AI cost | Results are cached and each run has a cap | `app/llm.py` |
| Changing the engine safely | Two engine versions can run side by side and be compared | `app/verdict_engine.py` |

## Tech stack

Python, Flask, PostgreSQL (Supabase), Gemini, Meta Marketing API, Google Ads API, TikTok Business API, Monday.com API, Go High Level API, Pillow, FFmpeg, Pytest, Railway

## Run it

Needs Python 3.12.

```bash
python -m venv .venv
.venv/Scripts/activate        # macOS or Linux: source .venv/bin/activate
pip install -r requirements.txt
flask --app app.web.app run   # http://127.0.0.1:5000/?preview=1
```

With no settings filled in, the board shows built-in sample clients. To connect real sources, copy `.env.example` to `.env`.

```bash
python -m pytest
```
