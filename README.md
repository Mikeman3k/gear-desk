# Gear Desk

[![tests](https://github.com/Mikeman3k/gear-desk/actions/workflows/tests.yml/badge.svg)](https://github.com/Mikeman3k/gear-desk/actions/workflows/tests.yml)

A Slack bot that runs the equipment desk for a small video production team. Crews check gear in and out, reserve it for a later day, get reminded when it's overdue, and log shoots, all in plain language. A local model reads the message and picks the action; the code decides whether it actually happens.

## What this shows

- **The problem:** on a production team, nobody opens an asset-management app at 6 a.m. on a shoot day, so gear goes out unlogged, gets double-booked and doesn't come back. Gear Desk puts the desk where the crew already is: Slack.
- **What it does:** check-out and check-in by chat or by photo of the asset tag, kits ("the FX6 kit"), reservations ("I want a tripod on Friday"), gear booked to a logged shoot, due dates, damage reports that take gear out of service, overdue and reservation reminders by DM, a morning summary for the gear manager, and a usage report. It works on its own SQLite database or on a real AssetTiger account through AssetTiger's API.
- **Why it's safe to let a model run it:** the model only proposes an action. Plain code enforces every rule (no double check-outs, no clashing reservations, no guessing between different models, dates worked out in code), and every confirmation is written from what the database actually did, so the bot can't confirm something that didn't happen.
- **How it's measured:** 28 scripted Slack requests scored on what the bot *did* to the database (28/28 on a laptop-sized local model), plus 53 unit tests that run on every change.
- **Private by default:** a free local model (Llama 3.1 8B via Ollama) on a laptop; no public server, no paid AI API.

```
Ana:  @geardesk grabbing the fx6 for today
Bot:  Checked out to Ana: GD-0001 Sony FX6. Due back today (Tue Dec 1).

Ben:  @geardesk taking the fx6
Bot:  GD-0001 Sony FX6 is out with Ana.

Mike: @geardesk I want a tripod on Friday
Bot:  Reserved for Mike, Fri Dec 4: GD-0013 Sachtler Ace XL tripod. I'll message you that morning.

Ana:  @geardesk taking the fx3, I'll bring it back thursday
Bot:  Checked out to Ana: GD-0002 Sony FX3. Due back Thu Dec 3.

Ana:  @geardesk dropping off the c70
Bot:  GD-0003 Canon C70 is not checked out; it is already on the shelf, so nothing was checked in.

(DM to Ana on Friday morning, the FX3 still not back)
Bot:  Reminder: GD-0002 Sony FX3 was due back Thu Dec 3, 1 day ago. When it's back, tell me "returned GD-0002". Need it longer? Say "keep GD-0002 until <day>".
```

The chat replies are real output from the eval run below (llama3.1:8b on an M1 MacBook Pro, 16GB, "today" set to Tue Dec 1, 2026); the reminder is real output of the reminder code on the sample inventory.

## How it works

```mermaid
flowchart LR
    S["Slack message<br/>@geardesk I want a tripod on Friday"] --> M["Local model<br/>(Llama 3.1 8B, Ollama)<br/>picks a tool + arguments"]
    M --> C{"Rules in code<br/>tools.py / schedule.py"}
    C -->|allowed| I[("Inventory<br/>SQLite or AssetTiger API")]
    C -->|refused or unclear| Q["Question or refusal<br/>written by code"]
    I --> R["Confirmation written<br/>from what was recorded"]
    R --> S2["Slack reply"]
    Q --> S2
    T["Reminder loop<br/>every 5 min"] --> I
    T --> D["Slack DMs: overdue gear,<br/>reservation tomorrow / today"]
```

This is a personal open-source rebuild of a tool I designed and ran at a previous job. It is written from scratch and contains no code, data or configuration from that employer. The sample inventory is generic gear.

## Why it is built this way

- **Crews already live in Slack.** Nobody opens an asset-management app in the middle of a shoot, so the desk comes to the chat they already use.
- **The model proposes, the code decides.** Every write goes through `gear_desk/tools.py`. The model cannot check out gear that is already out, check in gear that is already in, or work out dates. When several identical units match ("a crucial ssd"), the code picks a free one; when different models match, the request comes back as a question.
- **Confirmations come from the database, not the model.** After a check-out or check-in, the reply is built from what the database actually recorded. In early runs the model sometimes misread a tool result and confirmed the wrong thing; this removes that failure entirely.
- **Local and private.** It runs on a laptop with [Ollama](https://ollama.com) (default `llama3.1:8b`), and Slack connects over Socket Mode, so there is no public server and no message text leaves the machine except to Slack.
- **Measured, not assumed.** `evals/` replays scripted requests and scores what the bot *did* to the database, not how its reply sounded.

## Kits, photos, damage and follow-ups

- **Kits.** "Check out the FX6 kit" takes the body, batteries, lens and media together, or nothing: if one piece is out, the reply names it and offers "the FX6 kit without GD-0018". Returning a kit with a piece missing ("the wireless pro didn't come back") checks in the rest and flags the missing piece to the gear manager. Kits live in `data/kits.json` (sample) or `data/kits.local.json` (yours, gitignored).
- **Photo check-out.** Post a photo of the asset-tag barcode with "I want to check out this". The barcode is read by [zxing-cpp](https://github.com/zxing-cpp/zxing-cpp) on the machine, not by the model; if no barcode matches an asset, the bot says so instead of guessing.
- **Damage.** "Returning the FX3, the battery door is loose" checks it in, marks it for repair (a repair event in AssetTiger), blocks new check-outs, moves anyone's reservation to an identical spare (or warns them) and tells the gear manager. "The C70 is fixed" puts it back in service.
- **Follow-ups in the thread.** The bot reads the earlier messages in the Slack thread, so "the 70-200", "actually cancel that" or "make it Monday" work as replies.
- **Confirm button** before check-outs of 5 or more items (set `GEARDESK_CONFIRM_MIN`); only the person who asked can confirm.
- **Shoots.** "Log a shoot: chef profile Thursday in the Bronx, we need the lighting kit" logs it, makes the folders and reserves the kit for the shoot dates; on the day, the check-out is due back the day after wrap.
- **Gear manager.** A weekday 9:00 summary in a channel (`GEARDESK_DIGEST_CHANNEL`): what's out, overdue, due back, reserved for today, in repair. Damage reports and missing kit pieces go to `GEARDESK_MANAGER`. "Usage report" lists the most-used gear, what comes back late and what never leaves the shelf.
- **Reminders for gear checked out elsewhere.** With AssetTiger, overdue gear checked out on the AssetTiger site is matched to a Slack user by the person's email (`users:read.email` scope), so they get the same reminder.

## Reservations and reminders

- **Reserve ahead.** "I want a tripod on Friday" reserves a tripod that is free that day: not reserved by anyone else, and not out unless it's due back before then. In AssetTiger it shows up as a normal reservation, and AssetTiger itself refuses check-outs that collide with it.
- **Due dates.** Every check-out gets one: the day the person names ("back Thursday"), or the next working day by default. "Keep the FX6 until Monday" moves it, unless someone has it reserved before then.
- **Your reservation, your unit.** On the day, "check out a tripod" hands over the unit reserved for you.
- **Reminders by DM**, each sent once:
  - overdue gear: weekdays from 10:00, once a day, until it's checked in;
  - the afternoon before a reservation, if the reserved unit isn't back: swap the reservation to an identical unit on the shelf, or warn both people;
  - the morning of a reservation: "your tripod is reserved for today."
- Dates are read by code (`gear_desk/bookings.py`), not by the model; the model passes the words people used. Reminders only go to people who checked gear out or reserved it through Gear Desk.

Set `GEARDESK_REMINDERS=off` to disable the reminder loop.

**Hosting.** Reminders and the morning summary need the bot running all day. Run it on a machine that stays on (the original ran on an always-on Mac Studio on the office network) and restart it when nobody is using it.

## Run it

```bash
git clone https://github.com/Mikeman3k/gear-desk && cd gear-desk
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt pytest
ollama pull llama3.1:8b

# try it without Slack
.venv/bin/python -m gear_desk.cli --user Ana --load data/sample_inventory.csv

# tests and evals
.venv/bin/python -m pytest -q
.venv/bin/python evals/run_evals.py
```

### Connect Slack

1. At [api.slack.com/apps](https://api.slack.com/apps), choose **Create an App > From a manifest**, pick your workspace and paste `slack-manifest.json`.
2. **Basic Information > App-Level Tokens:** generate a token with the `connections:write` scope (starts with `xapp-`).
3. **Install App:** install to the workspace and copy the Bot User OAuth Token (starts with `xoxb-`).
4. `cp .env.example .env` and put both tokens in `.env` (it is git-ignored). Optional: `GEARDESK_MANAGER` (a Slack user ID for damage reports) and `GEARDESK_DIGEST_CHANNEL` (a channel ID for the morning summary).
5. `.venv/bin/python -m gear_desk.slack_app`, then invite the bot to a channel (`/invite @geardesk`) and @mention it, or DM it.

### Use AssetTiger as the inventory (optional)

Gear Desk can read assets from and write check-out / check-in events to [AssetTiger](https://www.assettiger.com) through its REST API (paid plans). People are matched to AssetTiger Persons by name. When a Slack name differs from the AssetTiger one ("Sam" vs "Samantha Lee"), copy `data/people.example.json` to `data/people.local.json` and map them; that file is gitignored because it lists real people.

1. In AssetTiger, **Settings > API Configuration**: generate an API Token and Auth Token (sandbox tokens are generated separately).
2. In `.env`: `GEARDESK_BACKEND=assettiger`, the two tokens, and `ASSETTIGER_MODE=sandbox`.
3. Run the bot. Sandbox requests are validated like production but writes are not saved. Switch to `ASSETTIGER_MODE=live` only when you mean to change real records.

Shoot logs stay in the local SQLite file either way.

## Layout

| Path | What it is |
|---|---|
| `gear_desk/tools.py` | Search, check out, check in, who has, log shoot, and their rules |
| `gear_desk/schedule.py` | Reservations, shoot bookings, damage and repairs, the morning summary, usage report, and the reminder rules |
| `gear_desk/bookings.py` | Date parsing ("next friday", "dec 4"), reservation overlaps, loans with due dates |
| `gear_desk/photo.py` | Barcode reading from Slack photos (zxing-cpp) and matching codes to asset tags |
| `gear_desk/agent.py` | Tool-calling loop over Ollama's chat API, standard library only; code-written confirmations for writes |
| `gear_desk/slack_app.py` | Slack Bolt app in Socket Mode; replies in threads; sends reminder DMs |
| `gear_desk/db.py` | SQLite schema: assets, transactions, shoots, bookings, loans, kits, repairs, reminders sent |
| `gear_desk/inventory.py` | Inventory backends: local SQLite (default) and AssetTiger REST API |
| `evals/` | Scripted requests with expected end states, and the runner |
| `tests/` | Unit tests for the rules, reservations and reminders (fake clock, fake AssetTiger); run on every push |

## Eval results

28 scripted requests, `llama3.1:8b` via Ollama on an M1 MacBook Pro (16GB), run 2026-12-01: **28/28 passed**. Median 22 seconds per request (8 to 40 s for all but two; two requests waited 10 to 15 minutes while the laptop's model was busy with another job). Unit tests: 53/53, run in GitHub Actions on every push (including the AssetTiger backend against a fake API, a fake clock for reminders, and generated barcode photos).

Each case starts from a fresh copy of `data/sample_inventory.csv` and is scored on the end state of the database, whether anything was written when nothing should have been, and words the reply must or must not contain.

| Case | Request | Checks |
|---|---|---|
| co-alias | "grabbing the fx6 for today" | FX6 out to the sender |
| co-multi | "I'm taking the FX3, the 24-70 and the ace xl tripod" | all three out |
| co-other-person | "check out the zoom f6 to Ben" | out to Ben, not the sender |
| co-ambiguous | "need a sony fe lens" | nothing written; reply names both lenses |
| co-identical | "need a 200x light, any of them is fine" | one of the two identical lights out; no question |
| co-unknown | "taking the RED Komodo" | nothing written; no false confirmation |
| ci-return | "returning the gimbal, all good" | gimbal back in |
| ci-not-out | "dropping off the c70" | nothing written; reply does not claim a check-in |
| who-has-one | "who has the shotgun mic?" | names the holder |
| who-has-all | "what's out right now?" | names everyone holding gear |
| double-checkout | "taking the fx6" (already out) | stays with Ana; reply says so |
| shoot-log | "log a shoot ... tomorrow, Bronx" | resolves the date, creates the folder |
| res-friday | "I want a tripod on Friday" | tripod reserved for Fri; nothing checked out |
| res-multi-day | "hold the FX6 for me from next tuesday to thursday" | reserved for those days |
| res-cancel | "cancel my fx6 reservation" | reservation gone |
| co-due | "taking the fx3, I'll bring it back thursday" | out, due Thursday |
| keep-longer | "can I keep the fx3 until monday?" | due date moved to Monday |
| kit-out | "grabbing the fx6 kit for the shoot" | all four kit pieces out |
| kit-blocked | "taking the fx6 kit" (batteries out with Ben) | nothing written; names the batteries, offers "without" |
| kit-missing | "returning the audio kit, but the wireless pro didn't come back" | rest checked in; wireless kit still out and flagged |
| damaged-return | "returning the fx3, the battery door is loose" | checked in and marked for repair |
| damage-shelf | "the c70 on the shelf won't power on" | marked for repair |
| fixed | "the c70 is fixed, it's back from the shop" | back in service |
| photo-checkout | "I want to check out this" + photo of GD-0015's barcode | monitor out to the sender |
| followup-pick | "the 70-200" (after the bot asked which lens) | 70-200 out, 24-70 untouched |
| followup-date | "actually cancel that" (after a tripod reservation) | reservation gone |
| shoot-gear | "log a shoot: chef profile on Thursday in the Bronx, we need the lighting kit" | shoot logged; kit reserved for Thursday |
| desk-summary | "what does the gear desk look like today?" | overview, nothing written |

**What the evals caught on the way there** (first run was 8/11): the model sent a list as a string (`"['fx6']"`), passed `"log_shoot"` as a shoot ID, and once told a user two available lights were "already out." The fixes were in code (argument cleanup, word matching, code-written confirmations), and one eval was tightened after a run passed on database state while the reply said something false. When reservations were added, the first run read "next Tuesday to Thursday" as ending *this* Thursday; the fix was in the date code, not the prompt. Adding kits, photos and damage reports, the new evals caught three more: an old prompt rule had the model turn "Thursday" into a date itself (it picked Wednesday), the model sometimes upgraded "the FX6" to "the FX6 kit", and "what's out?" went to the new overview instead of who-has. Dates are now only read by code, a kit only counts if the person said "kit", and the overview lists who has what.

## Roadmap

- Confirmation buttons in Slack before multi-item check-outs
- Optional adapters for Snipe-IT and other asset systems (AssetTiger is done)
- Camera report and call sheet drafts from the shoot log

## License

MIT


Built with an AI coding agent at my direction.
