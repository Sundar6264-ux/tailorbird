# Tailorbird

AI resume tailoring: pick a resume, paste or upload job descriptions, and
Claude tailors a fit-scored PDF for each one, delivered by email.

Every account gets a dashboard: an application tracker (status, real
outcomes, which resume lands interviews), a billing ledger with spend and
outcome trends, multiple saved resumes with AI auto-fill, on-demand cover
letters and interview prep, and bring-your-own-key API billing. A public
landing page, privacy policy, and terms of service are the only pages
visible without signing in; everything else requires a login, including on
a direct URL. Sessions use a sliding 5-hour inactivity timeout.

## Stack

FastAPI + HTMX + Alpine.js, SQLite, arq/Redis for background runs. No
frontend build step - vanilla CSS and two CDN scripts (htmx.org, alpinejs).

## Running it

```bash
./manage.sh {start|stop|restart|status} [web|worker]
```

No target affects both the web server and the worker. Requires Redis
running. Logs land in `logs/web.log` and `logs/worker.log`.

Copy `.env.example` to `.env` and fill in real values before starting -
an Anthropic API key at minimum, SMTP credentials for email delivery, and
optionally Google Drive OAuth credentials for Drive-based result delivery.

## Documentation

**`CLAUDE.md`** is the living reference for how this app actually works -
architecture, database schema, every feature's own reasoning (including
the tradeoffs and bugs found along the way), known gaps versus the
original app, and operational runbooks. Start there for anything beyond
a quick orientation.

**`MIGRATION_SOP.md`** covers moving this app to a new server, alongside
`scripts/backup_data.sh` (daily data backups) and
`scripts/migrate_to_new_server.sh` (one-shot new-server setup).

**`START_HERE.md`** is the original migration brief from when this app was
ported from a Streamlit predecessor - historical context, not maintained.

## Structure

```
app/
  legacy/        vendored code from the original app - never edited
  templates/     Jinja2 templates
  static/        the whole design system in one style.css
  *.py           app-owned routes, business logic, and background worker
scripts/         operational scripts (backups, migration, Drive OAuth)
```

See `CLAUDE.md` for the full breakdown of every file.
