---
name: rotki-live-check
description: Verify a change or reproduce a bug in an isolated, running rotki instance, in the browser or in Electron. Use for live checks, smoke tests and end-to-end verification of a PR, branch or diff.
---

# rotki live check

Tests and gates prove the code compiles and the specs pass. A live check proves the change does
what it claims in the running app. `pnpm run live-check` (from `frontend/`) owns the mechanics:
a fresh instance that shares nothing, and a teardown that removes only what it created. This skill
is about what to verify. For a UI polish pass on top, follow `.agents/skills/rotki-ui-polish/SKILL.md`.

## 1. Scope

Read the diff first and write down:

- what should change for the user, in their terms ("the export button shows an inline error when
  the backend fails"), not file names;
- the surfaces: a backend-only change is often checked with `curl` alone;
- web or Electron: web unless the change touches Electron-only code (see
  [references/electron.md](references/electron.md));
- the states to reach: success, empty, loading, failure, and the edge each change introduces (a
  count of 1, a missing optional field, a long name), and how to reach each one.

## 2. Start

```bash
pnpm run live-check start --mode web        # or --mode electron
```

It prints JSON: `session`, `urls` (`app`, `core`, `starling`, `colibri`, and `cdp` for Electron),
`logs`, and the `stop` command. Use those values; never assume ports. The first run compiles Rust
services and can take minutes. On failure it prints `{ "error" }` with the launcher log's tail and
has already cleaned up: see [references/troubleshooting.md](references/troubleshooting.md). If
`start` itself is interrupted, the stack keeps running: find it with `pnpm run live-check list` and
stop it.

Never start the app any other way for a check, and never stop, reuse or log into a stack you did
not start: other agents and the developer run their own on this machine.

## 3. Profile

The instance is empty. Create a throwaway user and log in **through the app**. For data to work
with, use the repo's e2e fixtures or a test fixture DB. A real or copied profile is for when the
user asks for one, with premium sync turned off first. All three are in
[references/profiles.md](references/profiles.md).

## 4. Verify

- **Backend**: `curl <core>/api/1/...` needs no cookie. Poll `GET /api/1/tasks/<id>` only for
  tasks you started: reading a result removes it, and the app then waits forever.
- **UI**: a Chrome DevTools MCP server, `new_page` on `urls.app` (web) or attached to `urls.cdp`
  (Electron). Snapshot before and after each action, and read the network list.
- **Failure paths**: fake responses at the network layer, never in Pinia stores:
  [references/mocking.md](references/mocking.md).
- Measure layout with `getBoundingClientRect` in the page, at a known `window.innerWidth`.
- Account, balance and task-orchestrator changes count as checked only after a log out and log in.
- When something looks broken, rule out the usual false alarms first:
  [references/troubleshooting.md](references/troubleshooting.md).

## 5. Stop

```bash
pnpm run live-check stop <session>          # --dry-run shows what it would do
```

It refuses a session another checkout started, stops the stack, and removes the instance, its
port slot and its session files. The launcher log stays in `frontend/logs/live-check/`. Revert
any throwaway edits so `git status` shows only the change under review.

## Report

```
Live check: <branch or PR>, <web|electron>, session <name>, commit <sha>

Checked
- <state>: <what was done> → <what was seen> (snapshot / request / curl output) [real | faked]

Problems
- [blocker|should fix|nit] <what is wrong>, <how to reproduce>, <file:line if known>

Not checked
- <state or surface>: <why>
```

Report what was observed, not what the code implies. Mark each result as from the real backend or
from a fake. A state that could not be reached goes under "Not checked", never under "Checked".
