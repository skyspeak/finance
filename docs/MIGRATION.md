# Railway → GitHub Actions + Supabase

The weekday job used to run as a Railway cron service (`fortunate-healing` → `finance`) with an
attached Railway Postgres. It now runs from `.github/workflows/daily.yml` against Supabase.
Nothing about the pipeline itself changed. This is the one-time move.

## 1. Supabase

1. Create a project (Free). **Connect → Session pooler** URI
   (`postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres`).
   Use the Session pooler: GitHub runners have no IPv6, so the direct `db.<ref>.supabase.co` host fails there.
2. Copy the snapshots across so week-over-week diffs and carried research survive
   (`pg_dump`/`pg_restore` 17: `brew install libpq && brew link --force libpq`):

```bash
cd ~/Documents/Cursor/ten-themes
OLD=$(railway variables --service Postgres --kv | sed -n 's/^DATABASE_PUBLIC_URL=//p')
NEW='postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres'
pg_dump "$OLD" --format=custom --no-owner --no-privileges --schema=public -t snapshots -t ratings -f tenthemes.dump
pg_restore --no-owner --no-privileges --dbname "$NEW" tenthemes.dump
psql "$NEW" -c "select max(asof), count(*) from snapshots; select count(*) from ratings;"
rm tenthemes.dump
```

Skipping the copy works too: run the workflow once in `seed` mode to load `data/` instead.
You lose the history since the committed snapshot.

## 2. GitHub secrets (skyspeak/finance → Settings → Secrets and variables → Actions)

| Name | Kind | Value |
|---|---|---|
| `DATABASE_URL` | secret | Session pooler URI from step 1 |
| `PUBLISH_TOKEN` | secret | The `GITHUB_TOKEN` value from Railway: fine-grained PAT, Contents read & write on `skyspeak/industry` |
| `GMAIL_APP_PASSWORD` | secret | App Password for stuymusty@gmail.com |
| `MAIL_TO`, `MAIL_FROM`, `PUBLIC_URL` | variables | Optional; same as on Railway |

The HTTPS mail relay (`MAIL_RELAY_URL`/`MAIL_RELAY_SECRET`) existed only because Railway blocked
SMTP. Actions doesn't, so it's no longer wired into the workflow.

## 3. First runs

Actions → **Daily job** → Run workflow:

1. mode `mailtest` → an email arrives.
2. mode `run` → the site at ten-themes.vercel.app updates and the digest arrives.

The repo is public, so job logs are public. They print tickers and counts, not secrets (GitHub masks those).

## 4. Turn off Railway

After one clean scheduled run on Actions:

1. Railway → `fortunate-healing` → `finance` → Settings → remove the cron schedule (stops double runs).
2. Delete the service and the Postgres once you're happy with the copy.
3. `railway unlink` in this folder.
