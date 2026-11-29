# calendar-sync

Two-way sync between a Google Calendar and a self-hosted Synology Calendar,
with no third-party service in the middle. It talks to the **Google Calendar
API v3** on one side and your NAS's **CalDAV server** on the other, and keeps a
small SQLite file as sync state.

```
Google Calendar  <-- REST API v3 -->  calendar-sync  <-- CalDAV -->  Synology Calendar
                                          |
                                    calendar-sync.sqlite3
```

Synology's built-in Google integration is one-way and import-only; this tool is
not. Events created, edited, or deleted on either side are propagated on the
next run.

## Features

- **Two-way** event create/update/delete propagation.
- **Incremental**: Google `syncToken` and CalDAV sync-collection deltas are used
  when the servers support them; full listings otherwise.
- **Recurring events**: the master plus modified instances are synced as one
  unit. Deleted instances are normalized between Google's cancelled exceptions
  and iCalendar `EXDATE`s.
- **All-day events and timezones** are preserved (IANA `TZID`s).
- **Crash-safe**: the event mapping and sync tokens are committed only after a
  fully successful run, in one transaction. A failed run retries from the same
  point and re-adopts already-created events by UID — no duplicates.
- **Dry run** to preview everything that would change.
- **No attendees, reminders, or other fields are guessed at**: only the fields
  that both systems model well are synchronized (see
  [What is synchronized](#what-is-synchronized)).

## Requirements

- Python **3.10+**
- A Synology NAS running the **Calendar** package with CalDAV access
- A Google account and a (free) Google Cloud project for OAuth credentials

## Setup

### 1. Google Cloud OAuth client

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and
   create (or select) a project.
2. **APIs & Services → Library** → enable **Google Calendar API**.
3. **APIs & Services → OAuth consent screen**: choose *External* (or *Internal*
   for Google Workspace), fill in the app name and support email, and — while
   the app is in *Testing* — add your own Google account as a **test user**.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID**,
   application type **Desktop app**. Download the JSON and save it in the
   project root as `client_secret.json`.

The tool requests only the `calendar.events` scope (read/write of events in the
chosen calendar).

> **Use a dedicated calendar.** `GOOGLE_CALENDAR_ID=primary` works, but then
> *every* event of your main calendar is merged into one Synology calendar.
> Create a secondary Google calendar for the sync and use its **Calendar ID**
> (Google Calendar → Settings → *Integrate calendar* → Calendar ID). Create a
> dedicated Synology calendar too — see the first-run behavior below.

### 2. Synology Calendar and CalDAV URL

1. Install the **Calendar** package in DSM Package Center.
2. In Synology Calendar, open **Settings → CalDAV Account** and copy the URL it
   shows (typically `https://NAS:5001/caldav/yourusername/`; the port/path differ
   between DSM versions — always copy the actual value).
3. **QuickConnect does not work for CalDAV.** Use a LAN address or DDNS with a
   valid certificate.
4. Note the **display name** of the calendar to sync (e.g. `Personal`).

### 3. Install

```bash
cd calendar-sync
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

This installs the `calendar-sync` console command. Plain
`pip install -r requirements.txt` also works if you prefer `python sync.py`.

### 4. Configure

```bash
cp .env.example .env
$EDITOR .env
```

| Variable | Meaning |
| --- | --- |
| `GOOGLE_CLIENT_SECRETS_FILE` | Path to the OAuth client JSON (`client_secret.json`) |
| `GOOGLE_TOKEN_FILE` | Where the refresh token is stored after `auth` (`token.json`) |
| `GOOGLE_CALENDAR_ID` | Calendar to sync; `primary` or a secondary calendar's ID |
| `SYNOLOGY_URL` | CalDAV account URL copied from Synology Calendar |
| `SYNOLOGY_USERNAME` / `SYNOLOGY_PASSWORD` | NAS credentials (a dedicated user is recommended) |
| `SYNOLOGY_CALENDAR` | Calendar **display name** on the NAS |
| `SYNOLOGY_VERIFY_SSL` | Keep `true` unless the NAS uses a self-signed certificate |
| `CALENDAR_SYNC_DB` | SQLite state file (default `calendar-sync.sqlite3`) |

### 5. Authorize and first sync

```bash
python sync.py auth          # opens a browser; writes token.json
python sync.py sync --dry-run   # preview the first merge
python sync.py sync
python sync.py sync             # should now print "no changes"
```

**Back up both calendars before the first live run.** The first run performs a
merge: events that exist on only one side are copied to the other, and events
that share a UID on both sides are adopted (or resolved last-write-wins if
their content differs). Point the tool at a dedicated pair of calendars to keep
that merge predictable.

## Usage

```bash
python sync.py [--env-file PATH] [-v] sync [--dry-run] [--full]
python sync.py auth
python sync.py status
```

- `sync` — one synchronization pass. Safe to run repeatedly; exits `0` when
  there is nothing to do.
- `--dry-run` — print every action that would be taken without writing to
  either calendar and without advancing the state.
- `--full` — ignore the stored sync tokens and read both calendars completely.
  This also happens automatically when Google reports an expired token (HTTP
  410) or when the Synology server rejects a sync token.
- `-v` — debug logging (also shows every individual decision).
- `status` — show how many events are tracked and whether sync tokens are
  stored.

Exit codes: `0` success, `1` runtime/auth/server error (nothing was committed),
`2` configuration error, `130` interrupted.

## Sync semantics

- **Identity** is the event UID: Google's `iCalUID` on one side, the CalDAV
  `UID` on the other. New events are created with the *same* UID on the other
  side, so later runs never create duplicates.
- **Change detection** is semantic, not textual: each event is normalized
  (UTC instants, sorted `RRULE` parts, sorted `EXDATE` instants) and hashed.
  Format round-trips therefore do not cause update loops.
- **Recurring events** are synchronized as a group: the master plus modified
  instances live in one CalDAV resource. A deleted instance in Google (a
  cancelled exception) becomes an `EXDATE` on the master in CalDAV, and a
  `CANCELLED` override in iCalendar is normalized the same way.
- **Conflicts**:
  - A deletion on either side **wins** over a concurrent edit on the other side
    (the surviving copy is deleted too).
  - Two concurrent edits are resolved **last-write-wins** by the event's
    `updated` / `LAST-MODIFIED` timestamp. Ties favor Google.
- **Crash safety**: the mapping rows and both new sync tokens are written in a
  single SQLite transaction at the end of a successful run. Any failed
  operation aborts the commit; the next run replays the same deltas, adopts
  events that already exist on both sides, and retries.
- **Deletions** are detected from Google tombstones and CalDAV deleted `href`s.
  When a server cannot report deltas, absence from a full listing is used.

### What is synchronized

| Synchronized | Not synchronized |
| --- | --- |
| Summary, description, location | Attendees / invitations / RSVP |
| Start/end, all-day flag, time zone | Reminders / alarms |
| Status (confirmed/tentative) | Attachments, conference data, Meet links |
| Busy/free (`TRANSP`) | Colors, categories, visibility |
| `RRULE`, `EXDATE`, `RDATE` | Custom iCalendar properties |
| Modified instances (`RECURRENCE-ID`) | Google Tasks, working-location, birthdays, focus time |

Only Google events of type `default` are synced. Fields outside the modeled set
are ignored when detecting changes, and are **not preserved** when the tool
writes an iCalendar resource: a Synology event that is updated *from* Google is
rewritten from the normalized data, so e.g. client-specific `VALARM`s on that
resource are dropped. Google patches, by contrast, keep unrelated fields
(attendees, reminders) intact.

## Limitations

- **Recurrence exceptions are best effort on Google.** The API has no "create
  exception" call; the tool patches the deterministic instance ID derived from
  the exception's `originalStartTime`. If Google rejects it (e.g. the instance
  no longer exists), a warning is logged and the exception is not applied.
  Check the log after syncing complex recurring series.
- Series that no longer recur have their leftover exceptions removed on Google
  during the next push.
- Servers without RFC 6578 sync-collection support (and the CalDAV fallback)
  cause a full calendar transfer each run. This is correct but slower.
- A CalDAV resource containing several different UIDs, or a calendar with
  duplicate UIDs, is only partially synced; the tool logs a warning and leaves
  the extra objects alone.
- There is no locking: do not run two syncs for the same calendar pair at the
  same time (e.g. cron overlapping a manual run).
- Moving a series between calendars, changing an event's UID/providers, or
  "resetting" a Google event's identity is not detected.
- Google occasionally purges old cancelled events; a deleted instance whose
  cancelled exception has been purged before a **full** resync may reappear on
  the Synology side.
- An event with neither summary nor description is imported to Google with the
  placeholder summary `(untitled)` so that Google does not silently drop it.
- Floating times (an iCalendar time with neither `TZID` nor a `Z` suffix) are
  interpreted as UTC, because Google requires a time zone. Give events an
  explicit time zone on the Synology side to avoid drift around DST changes.

## Scheduling

`calendar-sync` is a one-shot command; schedule it however you like. Every 15
minutes is a reasonable starting point.

**cron**

```cron
*/15 * * * * cd /opt/calendar-sync && .venv/bin/python sync.py sync >> sync.log 2>&1
```

**systemd** (user units shown; put them in `~/.config/systemd/user/`)

`calendar-sync.service`:

```ini
[Unit]
Description=Sync Google Calendar with Synology Calendar

[Service]
Type=oneshot
WorkingDirectory=/opt/calendar-sync
ExecStart=/opt/calendar-sync/.venv/bin/python sync.py sync
```

`calendar-sync.timer`:

```ini
[Unit]
Description=Run calendar-sync every 15 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
Persistent=true

[Install]
WantedBy=timers.target
```

Enable with `systemctl --user enable --now calendar-sync.timer` (use
`loginctl enable-linger` if the timer must run without an active session, and
hardware keyring unlocking must not be required for `token.json`).

**Docker** — a minimal image:

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir .
ENTRYPOINT ["calendar-sync"]
CMD ["sync"]
```

Run the interactive `auth` step on a machine with a browser, then mount a config
directory containing `.env`, `client_secret.json`, `token.json` and the SQLite
file at `/app`. The container needs network access to both Google and the NAS.

## Security notes

- `.env`, `token.json`, `client_secret*.json` and the SQLite state file are
  ignored by git (see `.gitignore`). Keep it that way: the token grants
  read/write access to your calendar.
- Use a NAS user that only has access to the calendar(s) you sync.
- Prefer HTTPS with a valid certificate. `SYNOLOGY_VERIFY_SSL=false` accepts
  self-signed certificates and weakens transport security; use it only on a
  trusted network.
- The Google token is a long-lived refresh token stored on disk; protect the
  machine and the file's permissions (`chmod 600`).

## Troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `403 accessNotConfigured` from Google | Enable **Google Calendar API** in your Cloud project |
| `invalid_grant` / `invalid_client` | Token revoked or client secrets changed; delete `token.json` and re-run `auth` |
| `Calendar 'X' was not found on the NAS` | Match the display name exactly; the error lists available calendars |
| 401/404 from Synology | Re-copy the CalDAV URL from Calendar → Settings; check user/password; QuickConnect URLs don't work |
| SSL certificate verify failed | Install a proper certificate or install the NAS CA; as a last resort set `SYNOLOGY_VERIFY_SSL=false` |
| Recurrence exceptions keep warning | Google rejected the instance patch; edit that occurrence in the Google UI manually, then resync |
| Nothing happens on a second run | Correct — the tool reports `no changes` when both sides are in sync |

Use `-v` to see individual decisions, and `sync --dry-run -v` to preview without
writing. If you ever need a hard reset, stop the scheduler, make backups, then
delete the SQLite file: the next run does a full merge and adopts identical
events by UID.

## Development

```bash
pip install -e ".[dev]"
pytest -q
```

The test suite uses in-memory fakes for both servers (including incremental
tokens and tombstones), so it runs offline. Layout:

```
calendar_sync/
├── config.py          # .env / environment configuration
├── models.py          # normalized event model + semantic content hashing
├── converter.py       # Google JSON <-> normalized model <-> iCalendar
├── google_client.py   # Google Calendar API v3 adapter (syncToken, import, patch)
├── synology_client.py # CalDAV adapter (python-caldav)
├── engine.py          # diff, conflict resolution, propagation, dry-run
├── store.py           # SQLite event map + sync tokens (atomic commit)
└── cli.py             # sync / auth / status commands
sync.py                # convenience entry point
tests/
```
