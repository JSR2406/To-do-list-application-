# Vercel deployment is held

The previous implementation stored SQLite data under `/tmp`, which is ephemeral on serverless infrastructure. This draft intentionally fails closed in a Vercel environment instead of pretending tasks are durably saved. Do not deploy or attempt to recover/migrate existing ephemeral files through this app.

See README for private loopback-only testing with a persistent local SQLite file. Shared/cloud release needs persistent storage with migrations and tenant constraints, secure session setup, HTTPS, abuse controls, backups and restore, concurrency/load and security verification. Existing deployments are unchanged and have not been probed.
