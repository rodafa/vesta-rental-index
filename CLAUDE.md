# CLAUDE.md — Vesta Dashboard

Operating rules for Claude Code in this repo. Read `ARCHITECTURE.md` for the full plan and target structure. This file is the working discipline — follow it every session.

## Golden rules
- **Build forward in small, testable steps.** Never refactor or "match" the whole codebase in one operation. One concern per step.
- **No code changes without explicit approval.** Propose the plan with reasoning first, wait for go-ahead, then implement.
- **Every step ends green:** migrations apply, tests pass, the app runs. Don't start the next step until the current one is clean.
- **Logic lives in `services.py` / `selectors.py`.** Views, webhooks, and management commands are thin orchestrators with no business logic in them.

## `_salvage/` — read-only reference
- `_salvage/` holds proven code from the previous build: core models, integration clients, and sync/reconciliation logic.
- It is **reference to port FROM, never to import.** Do not add it to `INSTALLED_APPS`, do not wire it into the running app, and keep it out of test collection. Its code contains intentional broken imports.
- Port code out of it into clean apps as each step calls for it. It gets deleted once everything worth keeping has been ported.

## Standards
- **Dependencies:** `uv` + `pyproject.toml`. Never create `requirements.txt`.
- **Logging:** structured JSON via `python-json-logger`.
- **Secrets:** environment variables only — `.env` locally, Railway env in prod. Never hardcode, never commit `.env`, never overwrite the existing `.env`.
- **Webhooks:** HMAC-verified.
- **Email sends:** staff-authenticated and role-gated. Nothing sends without a human triggering it — every email is draft → human review → send.
- **Async:** no Celery yet. Scheduling via GitHub Actions cron. Keep service functions pure and callable so they are Celery-ready later.

## Roles
- **ADMIN** (Rodrigo) — everything.
- **LEASING** (Bill) — leasing only.
- **MAINTENANCE** (Zach, Camilo) — maintenance only.
- Owners never log in; they only receive email.

## Build order (detail in ARCHITECTURE.md)
1. Scaffold + standards
2. Port `core` models (from `_salvage/`)
3. Port `integrations` — PropertyMeld first
4. Comms engine against **maintenance** (the pilot product)
5. Owner report (second product)
6. Leasing (last — hardest data: three-system reconciliation)
7. Dashboard + role-scoping

## Hard rules (added after the Nov 2026 monthly notes build)
- NEVER run `python manage.py migrate`. Rodrigo runs all migrations himself after reviewing the migration file.
- NEVER run `generate_*` management commands or anything that calls the Anthropic API unless explicitly asked in that message.
- When a prompt says PROPOSE-BEFORE-BUILD or "stop after the plan," present the plan and STOP. Do not write or edit any files until Rodrigo explicitly approves.
- When asked to diagnose before fixing, report the evidence first (actual values, not hypotheses), then stop.
- After editing any file, re-read it and paste raw `findstr` output proving the old text is gone. "Applied" or "Done" without that output is not an answer. A diff proposed in an earlier message is not evidence that the write happened.
- Run verification commands directly, not wrapped in `powershell.exe -Command`. The nested quoting silently mangles the search pattern, the command reports no hits, and the check never actually ran.
- Never design against a docstring, a comment, or an assumption about an API payload. Print the raw payload and design against what it actually contains. Three separate builds in Nov 2026 failed this way: a unit-matching rule requiring a prefix the source never sends, an owner filter on a `contactTypeID` field that does not exist, and test fixtures inventing an underscore format where the real data uses colons.