# Training dashboard

A personal running dashboard built from my Garmin watch. The races on the calendar
come from the training plan: right now an 800 m in mid-February 2027 and the Tuffman
6 Hours stadium run on 20 March 2027.

**Live page:** https://assembly00111.github.io/Training/

It updates itself every 3 hours. The footer says when the data was last updated. To
update right away (owner only), click **↻ Refresh now** there, or open **Actions →
Update dashboard → Run workflow**, then reload the page after about 3 minutes.

## What's on it

- **This week:** running distance against the 8-week average, runs, time and pace
- **The next two races,** each with a card that suits it:
  - a short track race (800 m): countdown, fastest 1 km, a rough race-time estimate, peak speed, goal and stretch
  - a timed race (6 hours): countdown, longest time on your feet against the longest run in the plan,
    goal and fallback distance in km and laps, and the average pace the goal needs
  - a road race (10 km and up): countdown, longest recent run against the plan's longest, predicted finish
  When fewer than two races are coming up, general speed and endurance cards fill the space.
- **Growth:** distance, time, number of runs and typical run pace for the last 90 days against the 90
  before. The pace is a median that leaves out runs far slower than usual (hikes, walks,
  a collapsed race), so one odd run can't skew it.
- **Plan vs actual:** every session of the training plan beside what was actually run, with
  easy-pace and cadence targets, key sessions and weekly planned-vs-actual distance
- **Trends:** weekly distance, pace, fastest 1 km, cadence, stride and year-on-year distance
- **Records:** best efforts, biggest weeks and months, longest runs, recent activities

Four looks (Watch, Log, Race day, Trail), hover or tap for exact numbers, and it
works on a phone.

## Editing the training plan

Click **✎ Edit plan** in the Plan vs actual section. You can change:

- **Races:** any number, each either a set distance (goal and stretch time) or a set
  time like 6 hours (goal and fallback distance, lap length). Tick *cancelled* to
  hide one without deleting it.
- **Paces:** one range each for easy, long, steady and tempo runs. A block can have
  its own ranges, and so can a single session.
- **Sessions:** date, type, description, distance, optional, milestone, and planned
  minutes for runs planned by time (those are then checked by time; the km is an estimate).
- **Blocks** (the plan's phases), the cadence target, coach notes and gym days.

A box with a mistake in it turns red and the line at the top says what's wrong;
nothing saves until it's fixed. Changes show on the page straight away.

Plans saved in the older format (a half marathon and an 800 m goal, paces "before and
after the checkpoint") still open and show correctly; saving turns them into the new format.

**Save to GitHub** writes `plan.json` to this repository, and the live page
rebuilds itself about 2 minutes later. Saving needs a fine-grained GitHub token
that can only edit this repository's contents. It's kept in that browser's
storage and is only ever sent to GitHub. Without the token, anyone can open the
editor but nobody can save. **Download** saves a copy of `plan.json` instead.

## Importing a whole new plan from Markdown

Instead of editing session by session, you can import the plan's `.md` file. It's
read twice, independently, and the two readings are compared:

1. **Code** reads the schedule tables, works out the dates, estimates each session's
   distance, and picks up rules written as sentences. It reads two kinds of plan:
   - **Phase plans** (the half-marathon plan): a table per phase with a `Week` column
     and weekday columns, plus sentences such as "Weekly layout: Mon easy 5 km…",
     "Tue, Wed and Sat are optional" and "Add 6 × 60 m hill sprints at the end of
     Tuesday in weeks 1–5".
   - **Block plans** (the 800 m → Tuffman plan), with `## Block N: name, 19 Dec – 5 Jan`
     sections and any of: a Timeline table (`Block | Dates`) that names the blocks;
     day-by-day tables (`Date | Run | Strength`); week tables with weekday columns
     (`Week | Tue speed | Thu specific | Sat long`); and week tables with a `Mid-week`
     cell that lists several days ("Tue 5 km easy, Wed 6 km easy, Thu–Fri rest").
     Runs planned by time ("2 h 30 run-walk", "45 min easy") keep their minutes, and
     their distance is estimated from the pace they'll be run at (the plan's run-walk
     average, or easy pace). Each race comes from its block's heading and goal line:
     an 800 m gets its goal and stretch times; a 6-hour race gets its goal and
     fallback distances and lap length. Paces come from the `Session | Pace` table.
     Whatever the current plan has before the new plan's first day is kept as history.

   Types are worked out from the wording: reps or a time trial are speed work;
   strides, pickups and accelerations don't change a run's type; a faster section
   inside a run makes it a tempo; a whole run at one pace slower than tempo pace is
   steady. The code's reading is the one that gets used.
2. **An AI** reads each week again on its own, plus the race goals (or, for phase
   plans, the goals and checkpoint result) and the cadence target. It's there to catch
   anything the code misread.

Then come the checks: where the two readers disagree, the plan's own weekly total
column (`Total` or `~km`) doesn't add up, two sessions land on one day, a session falls
outside its week, a long run jumps more than 3 km, a cell reads like a note rather than
a run, or a cell names a weekday that doesn't match its date ("Sat 14" when the 14th is
a Sunday). You see every change and anything to check before anything is saved.

Gym exercise details and the diet section aren't imported. Gym days are kept from the
current plan. Only a brand-new plan with no gym days takes them from a day-by-day table's
`Strength` column.

**Any other layout.** You don't have to teach the importer a new layout. There are two
ways it copes, and neither puts a guess into your plan:

- **A schedule table (best).** If the plan has a table with `Date`, `Type` and `Run`
  columns, the importer takes every session from it and ignores how the rest is laid out:

  ```
  | Date | Type | Run | Km | Min | Gym |
  | --- | --- | --- | --- | --- | --- |
  | 2027-01-12 | intervals | 6 × 300 m @ 50 s, 3 min | 6 | | Push A |
  | 2027-03-20 | race | Spring 6 Hours, goal 50 km, fallback 42.2 km | 50 | 360 | |
  ```

  Code reads it exactly, so no AI is asked and nothing is sent to one. `Km`, `Min` and
  `Gym` are optional, and so are `Pace`, `Key` and `Optional`. With a `Gym` column, gym
  days are replaced from the table's first day on. The import screen has ready wording to
  give whoever writes your plan. A row that can't be read is listed. If the plan's other
  tables can also be read, runs missing from the schedule table are listed too, and
  distances more than 3 km apart are flagged.
- **AI reading, for you to accept.** Otherwise, schedule-like rows, columns and bullet
  lists that code can't read go to the AI. It only points at the words that are a run and
  the day they're on. Code then checks that those words are in that row and that the day
  fits its dates and weekday, and works out the type, distance and time itself. (The AI's
  type is used where the wording doesn't settle it, and that's flagged.) Runs that pass
  are listed next to your plan's words, unticked. Only the ones you tick are loaded.

Anything still unread is listed under **Not read**, and you have to confirm you've seen
the list before loading. The import is refused only when no runs could be read at all.

A fuelling table (`When | Long runs | Carbs per hour`) is treated as notes, but only if
the long runs on its dates were already read. A week row longer than 7 days is read as a
break if every cell says there's no training.

Run `python tests/test_import.py` after changing the importer. It uses made-up plans and
a fake AI that makes mistakes on purpose, and sends nothing anywhere.

If the AI reader fails (a model is down, or a week gets no answer), the result says
**Read by code only** and lists the weeks nobody double-checked. It only says both
readers agree when the AI really read every week. If the chosen NVIDIA model is down,
retired or unknown, the importer tries the fallbacks listed in `plan_import.py`
(checked against NVIDIA's model list on 19 Dec 2026) before giving up.

### Which AI

| | NVIDIA (cloud) | My laptop (local) |
|---|---|---|
| Model | `nvidia/nemotron-3-ultra-550b-a55b` via build.nvidia.com (free), or the first fallback that answers | `qwen3:8b` via [Ollama](https://ollama.com) |
| Time for a full plan | a few minutes (about 4 for the 800 m → Tuffman plan) | about an hour, using the laptop's processor |
| Privacy | The text it needs is sent to NVIDIA (see Privacy) | Nothing leaves the laptop |
| Needs | `NVIDIA_API_KEY` | Ollama with `qwen3:8b`, Node.js |

Both found the same thing on the current plan, so pick by time and privacy. Use
NVIDIA when the laptop is busy (simulations, model training).

### On the site (any device)

1. In the editor, click **⇪ Import .md** and pick the file. Paste the GitHub token first
   if that device doesn't remember it.
2. Choose **NVIDIA (cloud)** or **My laptop (local qwen3)**. The site remembers your
   choice for next time.
3. Wait. You can close the page; the result waits in the editor until you open it again.
   - **NVIDIA:** a GitHub job reads it.
   - **My laptop:** on the laptop, the browser asks to open the **Plan worker** (tick
     "always allow" to stop it asking). A window opens, reads that one plan and closes
     itself. Nothing runs in the background. If Ollama isn't running, the worker starts
     it for the job and stops it afterwards. From another device, the laptop must be on
     and you run `start_worker.bat` there. If the laptop hasn't picked the plan up after 2
     minutes, the editor says so and offers **Use NVIDIA instead**.
4. Read what changed and anything to check, click **Load into editor**, look it over,
   then **Save to GitHub**. Nothing changes until you save.

### On the laptop

Drag the `.md` file onto **`import_plan.bat`**. It asks which AI to use (Enter means the
default), opens a preview page in the browser, and saves only if you type **y**. The
previous plan is backed up to `data/plan_backups/`, and saving publishes it like the
editor does.

From a terminal: `python plan_import.py <plan.md>` with `--local` or `--nvidia` to skip
the question, `--no-ai` for code only, and `--dry-run` to save nothing.

### How site imports work

GitHub is the job queue and storage; there are two workers.

```
browser ── encrypts .md ──► imports/request.json ──┬─ engine "nvidia" ─► Import plan workflow (GitHub)
           (public key for                         │
            the chosen worker)                     └─ engine "local" ──► plan_worker.py (laptop)
                                                                              │
editor ◄── polls ── imports/result.json ◄── {status: "running"}, then the result ┘
```

- The file is encrypted in the browser (AES-256-GCM, with that key wrapped by RSA),
  so this public repo only ever holds ciphertext. Each worker has its own key pair.
  The public keys are in `config.json`. The GitHub job's private key is the
  `PLAN_IMPORT_PRIVATE_KEY` secret, and the laptop's is `PLAN_IMPORT_LOCAL_PRIVATE_KEY`
  in `.env.local`.
- Only the result (the new plan, the changes and anything to check) is committed, as
  `imports/result.json`. The decrypted file is deleted as soon as it's read.
- The site opens the laptop worker with a `training-worker://` link. Run
  `python setup_worker_link.py` once to register it for your Windows user (no admin
  needed), and `--remove` to undo it. Run it again if this folder moves.
- The worker checks GitHub every 30 seconds, works in its own copy of the repo
  (`data/worker-repo`, so it never touches this folder), posts a "running" status when
  it starts, and exits after one plan, or after 10 minutes if none arrives. If a newer
  upload replaced its plan meanwhile, it doesn't send its result, so a late laptop
  result can't overwrite NVIDIA's.

## How it works

```
Garmin Personal API ──► pull.py ──► data/*.json ──► build.py ──► one HTML page
   (read-only key)                 (never committed)            (charts in plain SVG)
```

| File | What it does |
|---|---|
| `garmin.py` | Tiny client for Garmin's Personal API. Swaps the key for a 24-hour token. Python standard library only. |
| `test_connection.py` | Checks the Garmin key works by listing the 5 latest activities. |
| `pull.py` | Downloads activities, daily summaries, sleep, HRV and weight. Re-runs only fetch what's new; `--full` fetches all history. |
| `build.py` | Turns the data into a single self-contained `dashboard.html`. `--public` builds the copy for this site, with place names removed. |
| `template.html` | The dashboard's layout, styles and charts, the plan editor and the import screens. |
| `refresh.bat` | Fetches plan changes from GitHub, pulls new Garmin data and rebuilds the local dashboard. |
| `config.json` | Title, a fallback subtitle, units, default look, the repository, and the two public keys for imports. Races live in `plan.json`. |
| `og.png` | The picture shown when the page's link is shared (copied into the site by `build.py --public`). |
| `plan.json` | The training plan, session by session, used by the plan vs actual panel. |
| `plan_import.py`, `import_plan.bat` | Reads a Markdown plan (code reader + AI reader + checks + preview). |
| `tests/test_import.py` | Offline checks for the importer. |
| `plan_worker.py`, `start_worker.bat` | The laptop worker for imports sent to "My laptop". |
| `setup_worker_link.py` | Lets the site open the laptop worker (`training-worker://`). |
| `imports/` | `request.json` (the latest encrypted upload) and `result.json` (its result). |
| `.github/workflows/update.yml` | The scheduled job that pulls, builds and publishes. |
| `.github/workflows/import-plan.yml`, `.github/scripts/decrypt_plan.mjs` | Imports a plan uploaded from the site for NVIDIA. |

### Keys and secrets

| Name | Where | What for |
|---|---|---|
| `GARMIN_PERSONAL_API_KEY` | `.env.local` and a repository secret | Reading Garmin data |
| `NVIDIA_API_KEY` | `.env.local` and a repository secret | The NVIDIA reader (optional) |
| `PLAN_IMPORT_PRIVATE_KEY` | Repository secret only | Decrypting uploads sent to NVIDIA |
| `PLAN_IMPORT_LOCAL_PRIVATE_KEY` | `.env.local` only | Decrypting uploads sent to the laptop |
| GitHub token (fine-grained, this repo's contents) | The browser's storage | Saving the plan and uploading imports from the site |

`.env.local` and `data/` are git-ignored, so none of these can be committed by accident.

## Privacy

- The Garmin key is **read-only**: it can't change anything in the Garmin account.
- On GitHub, keys live only in encrypted repository secrets. They're never printed or committed.
- Raw Garmin data is never committed. It exists only on the GitHub runner while the
  job runs, and only the finished page is published.
- The public page has place names removed from activity names, and it asks search
  engines not to list it.
- Plan files uploaded from the site are encrypted before they leave the browser; the
  repo never holds the readable file (it has notes on weight, injuries and diet).
- The import result (`imports/result.json`) is public, like the plan itself. It quotes
  the schedule rows that need checking, so keep place names out of the plan's tables.
- Only the NVIDIA reader sends anything to an outside AI. It sends the week tables, any
  schedule rows or lines code couldn't read, and the goal, checkpoint and cadence lines,
  with the runner's name replaced. A plan with a schedule table sends nothing. The
  diet section and Garmin data are never sent. NVIDIA's free trial terms allow it to
  use what's sent to improve its products. For a plan that should stay completely
  private, choose **My laptop**.

## Running it locally

Needs Python 3.10 or newer. Plan imports with the local AI also need
[Ollama](https://ollama.com) with `ollama pull qwen3:8b`, and Node.js.

1. Put the key in a file called `.env.local`: `GARMIN_PERSONAL_API_KEY=<key>` (it's git-ignored).
2. Run `refresh.bat` on Windows. It fetches plan changes, pulls data, builds and opens `dashboard.html`.
3. For site imports with the local AI, run `python setup_worker_link.py` once.

Optional settings in `config.json`: `"import_model"` (local model, default `qwen3:8b`),
`"import_think"` (let qwen think first: slower but more reliable, default on),
`"import_nvidia_model"`, and `"import_ai"` (`"local"` or `"nvidia"`, the laptop
importer's default).

## Renewing things

- **Garmin key:** expires after a year. Make a new one at
  https://connect.garmin.com/app/settings/personalApiToken and update `.env.local`
  and the repository secret.
- **GitHub token:** fine-grained tokens expire. Make a new one (this repository only,
  Contents read and write) and paste it into the editor.
- **NVIDIA model:** NVIDIA retires models. If imports fail with "doesn't offer the
  model", pick a current one from build.nvidia.com and set `"import_nvidia_model"`.
- **Import keys:** if a private key is lost, make a new key pair and replace both halves:
  the public key in `config.json`, and the private key in the secret or `.env.local`.

## Notes

- GitHub pauses scheduled workflows after 60 days without commits to the repo. If
  that happens, it sends an email; re-enable the workflow under Actions.
- The 800 m estimate comes from the fastest 1 km split and is only a guide.
- Sharing the link shows a preview card (title, a short description and `og.png`).
  The page still asks search engines not to index it.
