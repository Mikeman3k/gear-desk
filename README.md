# Gear Desk

A Slack bot that runs the equipment desk for a small video production team. Crews check gear in and out, ask who has what, and log shoots in plain language. A local model reads the message and picks the action; the database rules decide whether it actually happens.

```
Ana:  @geardesk I'm taking the FX3, the 24-70 and the ace xl tripod
Bot:  Checked out to Ana: GD-0002 Sony FX3, GD-0004 Sony FE 24-70mm f/2.8 GM II, GD-0013 Sachtler Ace XL tripod.

Ana:  @geardesk need a 200x light
Bot:  Which Aputure Amaran 200x do you want, GD-0010 or GD-0011?

Ben:  @geardesk taking the fx6
Bot:  GD-0001 Sony FX6 is out with Ana.

Ana:  @geardesk dropping off the c70
Bot:  GD-0003 Canon C70 is not checked out; it is already on the shelf, so nothing was checked in.
```

These are real replies from the eval run below (llama3.1:8b on an M1 MacBook Pro, 16GB).

This is a personal open-source rebuild of a tool I designed and ran at a previous job. It is written from scratch and contains no code, data or configuration from that employer. The sample inventory is generic gear.

## Why it is built this way

- **Crews already live in Slack.** Nobody opens an asset-management app in the middle of a shoot, so the desk comes to the chat they already use.
- **The model proposes, the code decides.** Every write goes through `gear_desk/tools.py`. The model cannot check out gear that is already out, check in gear that is already in, or work out dates. When several identical units match ("a crucial ssd"), the code picks a free one; when different models match, the request comes back as a question.
- **Confirmations come from the database, not the model.** After a check-out or check-in, the reply is built from what the database actually recorded. In early runs the model sometimes misread a tool result and confirmed the wrong thing; this removes that failure entirely.
- **Local and private.** It runs on a laptop with [Ollama](https://ollama.com) (default `llama3.1:8b`), and Slack connects over Socket Mode, so there is no public server and no message text leaves the machine except to Slack.
- **Measured, not assumed.** `evals/` replays scripted requests and scores what the bot *did* to the database, not how its reply sounded.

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
4. `cp .env.example .env` and put both tokens in `.env` (it is git-ignored).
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
| `gear_desk/schedule.py` | Reserve, cancel, list reservations, keep longer, and the reminder rules |
| `gear_desk/bookings.py` | Date parsing ("next friday", "dec 4"), reservation overlaps, loans with due dates |
| `gear_desk/agent.py` | Tool-calling loop over Ollama's chat API, standard library only; code-written confirmations for writes |
| `gear_desk/slack_app.py` | Slack Bolt app in Socket Mode; replies in threads; sends reminder DMs |
| `gear_desk/db.py` | SQLite schema: assets, transactions, shoots, bookings, loans, reminders sent |
| `gear_desk/inventory.py` | Inventory backends: local SQLite (default) and AssetTiger REST API |
| `evals/` | Scripted requests with expected end states, and the runner |
| `tests/` | Unit tests for the database rules |

## Eval results

17 scripted requests, `llama3.1:8b` via Ollama on an M1 MacBook Pro (16GB), run 2026-12-01: **17/17 passed**, about 14 seconds per request on average (6 to 24 s). Unit tests: 35/35 (including the AssetTiger backend against a fake API).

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

**What the evals caught on the way there** (first run was 8/11): the model sent a list as a string (`"['fx6']"`), passed `"log_shoot"` as a shoot ID, and once told a user two available lights were "already out." The fixes were in code (argument cleanup, word matching, code-written confirmations), and one eval was tightened after a run passed on database state while the reply said something false.

## Roadmap

- Confirmation buttons in Slack before multi-item check-outs
- Optional adapters for Snipe-IT and other asset systems (AssetTiger is done)
- Camera report and call sheet drafts from the shoot log

## License

MIT


Built with an AI coding agent at my direction.
