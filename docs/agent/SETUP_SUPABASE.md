# Setting up Supabase (the Postgres database)

For a developer doing this for the first time, on the CLIENT's accounts. Read it all once first.

Part of the go-live path: [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md). Related: [DEPLOY.md](DEPLOY.md),
[SETUP_WHATSAPP.md](SETUP_WHATSAPP.md), [SETUP_PAYSTACK.md](SETUP_PAYSTACK.md).

## What the database is for

With `STORE=memory` (the Phase 1 default) conversations live in the web machine's memory and are lost on
every deploy. WhatsApp, reminders and payments need `STORE=postgres`: sessions, customers, consent,
orders, the job queue, planned reminders and webhook de-duplication all live in Postgres, so the `web`
and `worker` machines share them and nothing is lost on a restart (ARCHITECTURE_PHASE2_3.md section 4).

The code talks to Postgres directly (`asyncpg`, one connection string in `DATABASE_URL`). It does NOT
use Supabase's API keys (anon, service-role or publishable keys), its REST API, Auth or Storage. You only
need one thing from Supabase: the database connection string.

## Whose account

- **IJOMS owns the Supabase organisation and project.** IJOMS signs up with an IJOMS email, turns on
  2-factor authentication, adds the billing method, then invites you to the organisation as a member.
- You sign in with your own login. Never ask for or share the IJOMS password.
- The database password is a secret. It goes from the Supabase dashboard straight into `fly secrets set`
  (and, if needed, your local `agent/.env`, which git ignores). Never in git, chat, email or `fly.toml`.
- Tick row 6 of the ownership checklist in [HANDOVER.md](HANDOVER.md) when this is true.

---

## Step 1: Create the project

1. **Do:** IJOMS (or you, once invited with enough rights) opens the Supabase dashboard, chooses the IJOMS
   organisation and creates a new project. Name it e.g. `ijoms-agent`. Choose a region in or near
   London (the Fly app runs in `lhr`, London; a nearby database keeps every query fast). Let Supabase
   generate a strong database password and store it in IJOMS's password manager.
   **You should see:** the project dashboard after a short provisioning wait.
   **If it fails:** a free organisation may be limited in how many projects it can have; check the
   organisation's plan. Region names change over time: check Supabase's current region list.
2. **Decide the plan.** A production client project should not rely on a free project that can be
   paused when idle (Supabase has paused idle free projects in the past). **Check Supabase's current
   pricing and pause rules**, and record the plan chosen in [COSTS.md](COSTS.md) and HANDOVER.md.

## Step 2: Get the DIRECT connection string (port 5432)

1. **Do:** in the project, open the database connection settings (at the time of writing there is a
   **Connect** button at the top of the project; Supabase moves this around, so check their current
   docs if you cannot find it). Choose the **Direct connection** string. It looks like
   `postgresql://postgres:[YOUR-PASSWORD]@db.<project-ref>.supabase.co:5432/postgres`.
   **You should see:** a URI ending in `:5432/postgres`.
2. Replace `[YOUR-PASSWORD]` with the database password. If the password contains characters such as
   `@ : / ? # %`, they must be URL-encoded inside the URI (for example `@` becomes `%40`), or reset the
   password to one made of letters and digits only.

**Why port 5432 and not the 6543 pooler.** Supabase offers a "transaction pooler" on port 6543. It hands
each transaction to a different server connection. This code holds Postgres *advisory locks* for the
length of a session (one conversation turn at a time per session; and the migration lock in `db.py`),
and those locks belong to one server connection. Through a transaction pooler the lock and the unlock
can land on different connections, so locks are silently lost or never released. The code therefore
needs either the **direct connection** or a **session-mode** connection (Supabase's "session pooler",
which also uses port 5432). Never use the 6543 string. (`agent/ijoms_agent/db.py`, `agent/.env.example`.)

**If Fly cannot reach the direct connection.** Supabase's direct host has been IPv6-only on some plans.
Fly machines normally have outbound IPv6, but if `migrate` (Step 3) fails with a DNS or "network is
unreachable" error, use the **Session pooler** connection string instead (also port 5432; the user name
then has the form `postgres.<project-ref>`). Check Supabase's current docs on IPv4/IPv6 and the
"IPv4 add-on" before paying for anything.

## Step 3: Apply the migrations

The schema is in `agent/migrations/001_multi_business.sql`, `002_channels_payments.sql` and
`003_customer_phone.sql`. The command applies, in number order, every file not applied yet and records
it in a `schema_migrations` table. It is safe to run again (it prints "nothing (up to date)") and safe
if two machines run it at once (it takes a lock first). Do NOT paste the files into the Supabase SQL
editor: then `schema_migrations` does not know about them and the command would try to apply them again.

Pick ONE of these two ways.

**A. From your computer (simplest the first time).** From the `agent/` folder with the venv active:

```powershell
$env:DATABASE_URL = "postgresql://postgres:...@db.<ref>.supabase.co:5432/postgres"
python -m ijoms_agent.db migrate
Remove-Item Env:DATABASE_URL           # do not leave the secret in the shell
```

**You should see:** `applied: 001_multi_business, 002_channels_payments, 003_customer_phone` the first
time, then `applied: nothing (up to date)`.

**B. On Fly (no secret on your computer).** First set the secret (Step 4, `DATABASE_URL` only), wait for
the deploy, then:

```powershell
fly ssh console -a ijoms-agent -C "python -m ijoms_agent.db migrate"
```

**If it fails:**

| Message | Fix |
|---|---|
| `DATABASE_URL is not set` | The variable is missing in that shell or on that machine. |
| password authentication failed | Wrong password, or a special character not URL-encoded (Step 2). |
| could not translate host name / network unreachable | IPv6 problem: use the Session pooler string (Step 2). |
| prepared statement ... already exists / lock errors | You used the 6543 transaction pooler. Use a 5432 string. |
| a SQL error in one file | Nothing from that file was kept (each file runs in its own transaction). Report the exact error to the lead; do not edit the SQL yourself. |

Optional later: Fly can run migrations before every release (`release_command` in `fly.toml`, commented
out there). Until the lead turns it on, run the command by hand after any deploy that adds a new
`migrations/NNN_*.sql` file.

**Row Level Security.** The migrations enable RLS on every table and add no policy for Supabase's public
roles, so Supabase's REST API (anon/publishable key) cannot read any row. The service connects as the
database owner, which RLS does not restrict. Do not add RLS policies or turn on Supabase's "expose
tables" features for these tables without the lead.

## Step 4: Set DATABASE_URL and STORE=postgres on Fly

Order matters: the database must exist and be migrated before the app is told to use it.

```powershell
fly secrets set DATABASE_URL="postgresql://postgres:...@db.<ref>.supabase.co:5432/postgres" -a ijoms-agent
# (Step 3 B here, if you chose it)
fly secrets set STORE=postgres -a ijoms-agent
```

- `STORE` is not secret, but this project sets it as a Fly secret next to `DATABASE_URL` so the two
  change together. Do not also put `STORE` in `fly.toml [env]`: one place only, to avoid confusion.
- Each `fly secrets set` restarts all machines (web and worker). Open chats are lost once (they were in
  memory anyway). Prefer a quiet hour.
- `fly secrets list -a ijoms-agent` shows names and dates only.

**You should see** in `fly logs -a ijoms-agent`:
- web: `startup`, then `store_ready` with `"store": "PostgresSessionStore"`;
- worker: `worker_plugins` and `worker_started` (instead of `worker_idle`).

**If it fails:** `worker_refused` with "needs STORE=postgres and DATABASE_URL" means one of the two
secrets is missing. `startup_refused` is a business config problem, not the database:
see [GO_LIVE_CHECKLIST.md](GO_LIVE_CHECKLIST.md), rollback. Web machines crash-looping right after
`STORE=postgres`: run `fly secrets set STORE=memory -a ijoms-agent` to get back to Phase 1 behaviour,
then fix the connection string.

**Check it end to end:** chat on the website, run `fly apps restart ijoms-agent`, send another message
in the same chat: the assistant still remembers the conversation.

**Local development** can use the same database only if IJOMS agrees; better, run a local Postgres
(`docker run -e POSTGRES_PASSWORD=dev -p 5432:5432 postgres:17`), put its URL in `agent/.env`, set
`STORE=postgres` there and run `python -m ijoms_agent.db migrate` against it.

## Step 5: Backups

1. **Supabase's own backups.** What is backed up, how often, for how long, and whether point-in-time
   recovery is available depends on the plan. **Check Supabase's current backup docs for the plan
   IJOMS chose**, write the answer in HANDOVER.md, and do not assume a free project is backed up.
2. **Your own copy (recommended before every go-live step and monthly).** With the Postgres client tools
   installed (`pg_dump` of the same or newer major version as the server):

   ```powershell
   pg_dump "postgresql://postgres:...@db.<ref>.supabase.co:5432/postgres" --format=custom --no-owner --file ijoms-YYYY-MM-DD.dump
   ```

   The file holds customer names and phone numbers: store it only where IJOMS says (an IJOMS-owned
   encrypted drive), never in git or a personal cloud folder, and delete old copies on IJOMS's schedule.
3. **Restore** (only with the lead; it overwrites data): `pg_restore --clean --no-owner --dbname "<url>"
   ijoms-YYYY-MM-DD.dump`. Practise once on a scratch project so it is not the first time in an emergency.

## Step 6: Day-to-day

- `python -m ijoms_agent.admin export-orders`, `optout`, `delete-customer` and `payments-status` need
  the database: run them on Fly (`fly ssh console -a ijoms-agent -C "python -m ijoms_agent.admin ..."`),
  where `STORE` and `DATABASE_URL` are set.
- If the database password is ever exposed: reset it in Supabase, `fly secrets set DATABASE_URL=<new>`,
  and update anyone's local `.env`.
- When a developer leaves: remove them from the Supabase organisation the same day.
