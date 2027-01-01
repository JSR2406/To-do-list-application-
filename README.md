# Local To-do List

A local browser-based task organizer with account-scoped tasks, categories, status, priority, tags and CSV/JSON export. Dates are interpreted in UTC by this version; a reminder is a queryable upcoming record, not a delivered notification.

## Local use only
Install pinned requirements in a virtual environment. Choose an absolute persistent database path outside temporary directories; keep it private. Set:
```sh
export TODO_LOCAL_ONLY=1
export TODO_DB_PATH="$HOME/.local/share/todo/todo.db"
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python app.py
```
Use loopback http://127.0.0.1:5000 only; keep the same database path between restarts. Keep the session secret in a private environment, not source. App fails closed (503) if unset, insecure default secret, Vercel, or non-loopback requests. Do not proxy/host publicly, use a shared file service, or expose to LAN. Existing Vercel configuration is retained for review only, not a durable store.

Tasks and categories are validated and bounded (500 tasks and 50 categories per account; local single-process only, not a concurrent quota guarantee). All writes require POST and a per-session form token. Tasks, category association, export, and reminders are owner scoped. Invalid dates are rejected, legacy mismatched categories are hidden, formula-like CSV text is escaped. Never use existing production files to test. 

Backup: stop the app and copy the SQLite file to a private location (or use SQLite's backup API while running); verify restore on a separate local copy with `PRAGMA integrity_check`. JSON/CSV exports are user-readable records, not full DB backups. Existing ephemeral Vercel data is not migrated or assumed recoverable. 

Not production-ready. Shared access needs persistent managed database, migrations, HTTPS/session lifecycle, rate limits, database-level tenant constraints/concurrency, dependency fixes, operational backups, and load/security tests. No cloud deployment performed.

## Offline verification
`python -m unittest discover -s tests -v` runs five synthetic tests in a disposable local database, including owner CRUD/CSRF, invalid values, legacy category isolation, CSV export, quota enforcement, process restart, SQLite backup integrity, and default/remote/serverless denial. Tests passed with Flask 3.0.0, Flask-SQLAlchemy 3.1.1 and Werkzeug 3.0.1. No real task data used.
