---
name: rotki-live-check
description: Live check a rotki change in the running app on an isolated dev instance, in the browser (dev:web) or in Electron (pnpm dev), driven through a Chrome DevTools MCP server or CDP, with the backend probed directly over HTTP. Use when asked to live check, smoke test, verify or try a PR, branch or diff in the real app, to reproduce a bug end to end, or to confirm a backend endpoint and the screen that uses it work together. Needs no rwt; works from any checkout or worktree.
---

# rotki live check

Unit tests and gates prove the code compiles and the specs pass. A live check proves the change
does what it claims in the app a user runs: the screen renders, the request goes out, the backend
answers, the failure reaches the user. This skill is the procedure for that on a dev instance that
shares nothing with anyone else's stack or real profiles.

`AGENTS.md` stays the source of the project rules (Commands, Before handoff, Frontend
development). This skill owns the live-check mechanics that section points here for. For a UI
polish pass on top, follow `.agents/skills/rotki-ui-polish/SKILL.md`.

## 0. Scope the check

Read the diff (`git diff <base>...HEAD`, or the PR) before starting anything and write down:

- **What changed and what it should do**, in user terms: "the export button now shows an inline
  error when the backend fails", not "edited `ExportButton.vue`".
- **Which surfaces**: frontend only, backend only, or both. A backend-only change is often checked
  with `curl` alone (step 4); start the UI only when a screen uses the endpoint.
- **Web or Electron**: use `dev:web` unless the change touches `frontend/app/electron/`,
  `window.interop`, the starling launch path, native dialogs, tray, auto-update, or anything gated on
  `isPackaged` (which means "running under Electron", not "production build").
- **The states to reach**: success, empty, loading, the failure path, and the edge each change
  introduces (a count of 1, a missing optional field, a long name). List how to reach each: real
  data, a setting, a seeded row, or a faked response (step 5).

## 1. Preflight

Run these from the root of the checkout you are checking. rwt is not needed.

```bash
git status --short                       # know what you are running
uv sync --python 3.14t                   # backend venv, free-threaded build on develop
.venv/bin/python -c "import sys; print(sys._is_gil_enabled())"   # expect False on develop
(cd frontend && pnpm install --frozen-lockfile)
```

- The venv's Python is `.venv/bin/python` on Linux and macOS, `.venv\Scripts\python.exe` on
  Windows. A GIL venv can break `rotki-pysqlcipher3` and core dies at startup with
  `No module named 'sqlcipher3'`; re-run the `uv sync` above.
- Colibri and starling are built by the dev launcher (`cargo` into `<checkout>/target`). A cold
  build takes minutes; a warm start is about 15 s.
- **See who is already running and leave them alone.** Other agents and the developer run their
  own stacks: the listening ports (table below) and `pnpm run dev:web --list` (from `frontend/`)
  show the ports and instances in use. Never stop, reuse or log into a stack you did not start.

The steps below give Linux commands. Use these forms on macOS and Windows (Windows forms are
PowerShell):

| Purpose | Linux | macOS | Windows |
| --- | --- | --- | --- |
| All listening ports with pids | `ss -ltnp` | `lsof -nP -iTCP -sTCP:LISTEN` | `Get-NetTCPConnection -State Listen` (or `netstat -ano`) |
| Who listens on one port | `ss -ltnp 'sport = :<port>'` | `lsof -nP -iTCP:<port> -sTCP:LISTEN` | `Get-NetTCPConnection -LocalPort <port> -State Listen` |
| A process's binary | `readlink /proc/<pid>/exe` | `ps -o comm= -p <pid>` | `(Get-Process -Id <pid>).Path` |
| A process's full command line | `ps -o args= -p <pid>` | `ps -o args= -p <pid>` | `(Get-CimInstance Win32_Process -Filter "ProcessId=<pid>").CommandLine` |
| Start the launcher | `setsid pnpm run ...` | `pnpm run ...` (no `setsid`) | `pnpm run ...` (no `setsid`) |
| Stop the launcher | `kill -INT <pid>` | `kill -INT <pid>` | Ctrl+C in its terminal; else `taskkill /pid <pid> /T /F` |
| The real rotki data dir | `~/.local/share/rotki/data` | `~/Library/Application Support/rotki/data` | `%LOCALAPPDATA%\rotki\data` |
| Instance data dirs | `~/.local/share/rotki-dev/<name>` | `~/Library/Application Support/rotki-dev/<name>` | `%LOCALAPPDATA%\rotki-dev\<name>` |
| Dev Electron `userData` | `~/.config/rotki/develop_userdata` | `~/Library/Application Support/rotki/develop_userdata` | `%APPDATA%\rotki\develop_userdata` |

- On macOS the launcher still spawns its children detached in their own process groups, so
  stopping it by its pid works as on Linux.
- Windows has no process groups or POSIX signals. Run the launcher in a terminal of its own and
  stop it with Ctrl+C there: that is the graceful path, and the launcher then stops its children
  itself. A plain `taskkill` (without `/F`) is refused for a process with no window, which the
  launcher is, so the fallback is `taskkill /pid <pid> /T /F`, which kills the whole tree with no
  graceful shutdown. Use it only when Ctrl+C is not possible. The pid is the launcher's (the
  `node` process running `start-dev.ts`, found by command line), not the pid listening on a port.
  Use `$env:LOCALAPPDATA` and `$env:APPDATA` for the paths in PowerShell.
- `ROTKI_DEV_INSTANCES_DIR` overrides the instance parent dir on every platform.
- The macOS and Windows forms come from the platforms' documentation and the dev scripts' path
  handling, not from a run. Correct this table if a run shows otherwise.

## 2. Start an isolated instance

Always pass `--instance <name>`. Without it the stack runs on the default ports and the shared
default data dir, which holds the developer's real profiles. Pick a name unique to this check (the
branch slug is a good one). `--no-seed` gives an empty data dir in seconds; without it the instance
is seeded with a copy of the real data dir, real accounts included.

Run the launcher in the background, in its own session, with output to a file, and record its pid
(on macOS, drop `setsid`; on Windows, run it in a terminal of its own instead, see the platform
notes above):

```bash
# from frontend/: browser mode
setsid pnpm run dev:web --instance <name> --no-seed > /tmp/<name>-dev.log 2>&1 &
echo $!
```

```bash
# from frontend/: Electron, with CDP on a free port below 13000 and away from 9229
DEBUGGER_PORT=9333 setsid pnpm run dev --instance <name> --no-seed > /tmp/<name>-dev.log 2>&1 &
echo $!
```

(In an agent harness, use its background-command option instead of `&`, and its timeout instead of
the `timeout` binary.)

- Confirm the log line `Instance "<name>" → slot N` and read the ports from the line after it:
  `backend` (core), `colibri`, `dev` (Vite), `starling` (the reverse proxy the app talks to), `mcp`.
  **Never assume slot 1**: another instance may hold it. The log wraps numbers in ANSI codes, so
  the listening-ports command is the cleaner source.
- Slot ports are a contiguous block from 13000, 10 per slot: `dev=base`, `backend=+1`,
  `dev-proxy=+2`, `colibri=+3`, `starling=+4`, `mcp=+5`.
- `mcp` is rotki's own MCP server, a product feature that starling serves. It is not a tool for
  driving the check: leave it alone unless the change under review is that server.
- Vite binds `localhost` (often IPv6 only): open `http://localhost:<dev>/`. Core, colibri and
  starling answer on `127.0.0.1`.
- If the launcher refuses because `frontend/app/.env.development.local` holds customised managed
  keys, re-run with `--accept-managed-env`.
- Feature flags are read from the launching shell: export `ROTKI_ACCOUNTING_UPDATE=True` before
  starting for accounting-update features (backend endpoints and the Vite flag both follow it).
- Electron extras: dev Electron keeps its `userData` (saved passwords, app config, localStorage) in
  one develop folder shared by every dev instance (table above). For a check that touches saved
  passwords or app config, isolate it: on Linux set `XDG_CONFIG_HOME=<scratch dir>` when starting.
  Electron ignores that variable on macOS and Windows, and no isolation method has been verified
  there, so on those platforms read and save what the check touches before it and restore it
  after, or ask the user first.
  Verify CDP is up with `curl -s http://127.0.0.1:<DEBUGGER_PORT>/json/version`.

## 3. Get a throwaway user

Never log into a real profile. On a `--no-seed` instance the app opens on "Set up rotki": choose
"Create a new profile", fill the name and both passwords under "Create your profile" (leave "I
have rotki premium" off), continue to "Preferences", then press "Create profile". The labels come
from `create_account.*` in `frontend/app/src/locales/en.json` and the step order from
`modules/auth/create-account/use-create-account-steps.ts`; check there if the screens differ.
Alternatively create it over the API, then **log in through the app** (a login on the backend port
alone leaves Colibri without the user DB):

```bash
curl -s -X PUT http://127.0.0.1:<backend>/api/1/users \
  -H 'Content-Type: application/json' \
  -d '{"name":"livecheck","password":"livecheck","sync_database":false}'
curl -s -X PATCH http://127.0.0.1:<backend>/api/1/users/livecheck \
  -H 'Content-Type: application/json' -d '{"action":"logout"}'
```

The profile field on the login page is an autocomplete: type the name with real key events and
submit with Enter, or a programmatic fill reverts on blur and reads as "Wrong password".

### When an empty profile is not enough

Some changes only show with real volume (many chains, hundreds of assets, years of history) or with
state that is slow to build by hand. Pick the lightest option that reaches it:

1. **Build the state over the API** on the throwaway user: add accounts, manual balances and
   history events with the same endpoints the app uses, on the instance's core port. Repeatable
   and shares nothing.
2. **Seed the instance from a data dir.** Leaving out `--no-seed` copies the real rotki data dir
   (see the platform table) into the instance, or the dir named by
   `ROTKI_SEED_SOURCE`. To copy only one profile, point `ROTKI_SEED_SOURCE` at a scratch dir laid
   out like the real one. The copy skips `logs/`, `*.log`, SQLite WAL/SHM files and, unless
   `--include-backups`, `*.backup` files. Seeding runs only when the instance dir is missing or
   empty: to re-seed, `--clean` the instance first.
3. **Write rows into a profile from a script**, for states no endpoint creates. Log the profile out
   over the API first, open the user DB with the backend's own `DBHandler` from the repo venv, and
   log in again through the app afterwards. Background tasks on login can supersede seeded rows.

Rules for any copied or real profile:

- **Use a real profile only when the user asks for it**, and name the profile in the report. The
  seeded copy holds the user's real accounts, and its password is theirs to give or type, never
  guessed.
- **A premium profile syncs for real.** Logging into one can upload the copied DB to the user's
  premium account or pull a remote one over it. Before the first login through the app, turn sync
  off on the copy over the API:

  ```bash
  curl -s -X POST http://127.0.0.1:<backend>/api/1/users/<profile> \
    -H 'Content-Type: application/json' \
    -d '{"password":"<password>","sync_approval":"no"}'
  curl -s -X PUT http://127.0.0.1:<backend>/api/1/settings \
    -H 'Content-Type: application/json' \
    -d '{"settings":{"premium_should_sync":false}}'
  curl -s -X PATCH http://127.0.0.1:<backend>/api/1/users/<profile> \
    -H 'Content-Type: application/json' -d '{"action":"logout"}'
  ```

  `"sync_approval": "no"` refuses pulling a remote DB at login. Whether that first login can still
  upload before the setting changes has not been verified, so for a profile whose remote backup
  matters, ask the user first.
- Logging in also runs real network queries (balances, history, prices) against the user's
  addresses and API keys. That is fine on the user's machine, but it is slow and it changes the
  copy: expect the first load to differ from the second.
- Never use a real profile for a screenshot that leaves the machine. Make a fake profile instead.

## 4. Check the backend directly

`curl` against the instance's core port needs no cookie and is the cheapest oracle for what is
persisted and what an endpoint returns:

```bash
curl -s http://127.0.0.1:<backend>/api/1/settings | jq .
curl -s http://127.0.0.1:<starling>/api/1/ping       # the same API through the app's origin
```

- A page-context `fetch('/api/1/...')` against the Vite port returns `index.html` (Vite does not
  proxy `/api`); fetch the starling origin instead, or read the app's own calls in the network list.
- Async endpoints (`async_query: true`) return a `task_id`; poll `GET /api/1/tasks/<id>` for
  tasks **you** started. Reading a finished task's result removes it from the backend, so polling
  a task the app is waiting on steals its result and the UI waits forever. `GET /api/1/tasks`
  (no id) lists ids as `pending` and `completed` and is safe to read: the only results it drops
  are ones nobody read within the backend's TTL, which the app's own polling drops too.
- Logs, one file per session: `frontend/logs/<date>_<time>_rotkehlchen.log`, `..._colibri.log` and
  `..._rotki_web.log` (renderer and starling) for `dev:web`. `pnpm dev` writes to `develop_logs`
  next to a release's `logs` folder, with `rotki_electron.log` in place of `rotki_web.log`; a
  non-empty `VITE_DEV_LOGS` sends those to `frontend/logs/` too. Read them whenever the UI is silent about a failure.
- To check a Rust change is really running, check the listener's binary, not the build line:
  the binary of the pid listening on the port (platform table).

## 5. Drive the UI

### Tools

- **Web (`dev:web`)**: a Chrome DevTools MCP server that launches its own browser
  (`chrome-devtools-mcp`, ideally with `--isolated` so parallel sessions do not fight over one
  profile). `new_page` with `http://localhost:<dev>/`, then `take_snapshot`, `click`, `fill`,
  `evaluate_script`, `list_network_requests`, `list_console_messages`, `take_screenshot`. A built-in
  browser pane in the agent's app works too, but only while it is visible: a hidden pane runs no
  animation frames, crops screenshots and offsets clicks.
- **Electron (`pnpm dev`)**: a DevTools MCP server started with
  `--browserUrl http://127.0.0.1:<DEBUGGER_PORT>`, which attaches to the running app instead of
  launching a browser. MCP servers read their arguments when the session starts, so the port must
  match what that server was configured with; keep that configuration in user or local settings,
  never in the repo. Without such a server, `curl .../json/list` gives the page's
  `webSocketDebuggerUrl` and a short CDP script can evaluate and screenshot.
- Size the viewport before judging layout: read `window.innerWidth` first, since an MCP browser
  can open narrow enough for the nav rail to become a temporary drawer that closes on any outside
  click. Resize and read `window.innerWidth` back, since a resize can no-op.
  Measure layout with `getBoundingClientRect` in the page; happy-dom in unit specs cannot.

### Faking backend responses

Fake at the network layer, never by writing Pinia stores (that skips login, task polling, schema
parsing and the failure path). Install the wrapper as the `initScript` of a `navigate_page` call
with `type: "url"` to the login page (`new_page` takes no init script), so it runs before the app
and survives login and route changes:

```js
const realFetch = window.fetch;
window.__hits = [];
window.fetch = async (input, init) => {
  const url = typeof input === 'string' ? input : input.url;
  if (url.includes('/api/1/exchanges') && (init?.method ?? 'GET') === 'GET') {
    window.__hits.push(url);
    return new Response(JSON.stringify({ result: [], message: '' }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    });
  }
  return realFetch(input, init);
};
```

- Bodies are backend-shaped: `{ result, message }`, snake_case. A failure is a non-2xx status with
  `{ result: null, message: '<text>', cause: '<cause>' }`. Real failures carry `cause` (for
  example `network` or `auth`; the full list is `FailureCause` in `rotkehlchen/errors/cause.py`)
  and the frontend reads it to decide between offering a retry and naming a fix, so a fake that
  leaves it out can take a different path than a real failure.
- An async query needs three fakes, each wrapped in the usual `{ result, message }`:
  - the call returns `{ result: { task_id: <id> }, message: '' }`;
  - `GET /tasks` returns `{ result: { pending: [], completed: [<id>] }, message: '' }`;
  - `GET /tasks/<id>` returns `{ result: { status: 'completed', outcome: { result: <payload>,
    message: '' }, status_code: 200 }, message: '' }`. `status_code` sits next to `outcome`, not
    inside it; a faked failure puts its `message` and `cause` inside `outcome` and a non-2xx
    `status_code` next to it.
- Prove the stub was hit (`window.__hits`) before trusting an empty table.
- An `initScript` runs only on a document load; a hash change is not one. Force one with a
  throwaway query string (`/?probe=1#/route`). A reload drops a patch added later.

### Traps that read as product bugs

- **Under Electron, reloading the page logs the user out.** Navigate instead; reload only on the
  login page.
- rotki allows one active tab. A second tab on the same instance pauses the first.
- Dev builds persist Pinia stores to `sessionStorage`: clear `pinia.store.<id>` when state looks
  stale. Vite can serve a stale module after rapid edits: `touch` the file and fetch
  `http://localhost:<dev>/src/<path>` to check.
- A scripted `.click()` does not open a Rui autocomplete or menu: dispatch `pointerdown`,
  `mousedown`, `mouseup`, `click`, or click by snapshot uid. Drive an input with the native value
  setter plus a bubbling `input` event.
- Never click anything that opens a native dialog (directory picker, native menu): CDP cannot see
  or dismiss it and the session blocks.
- Seeding `localStorage` is not inert: `rotki.backend_url` makes Electron stop spawning its own
  backend, and it survives restarts. Read a key before changing it and restore it after.
- A quiet console is not evidence that a request happened. Assert the request in the network list
  or the fetch wrapper.
- Account, balance and task-orchestrator changes count as checked only after a log out and log in.

## 6. Tear down

Stop only what you started, by the pid you recorded (Linux shown; the platform table has the
macOS and Windows forms):

```bash
kill -INT <launcher pid>
ss -ltnp | grep -E ':(<dev>|<backend>|<colibri>|<starling>)\b'   # expect nothing
```

- If ports are still held, find the owner by port, confirm its command line contains this
  checkout's absolute path, and stop it the same way (Electron and starling may run in a separate
  session from the launcher). Never `pkill -f` a script name or signal a bare
  process name: that reaches other agents' stacks.
- Then remove the instance, from `frontend/`: `pnpm run dev:web --clean <name> --yes`. It refuses
  while the instance is live. Never `rm -rf` the data dir or delete `.starling.lock`.
- The dev launcher runs `uv sync --locked`, which drops the `lint` group. Restore it with
  `uv sync --python 3.14t --group lint` before running Python gates.
- Revert any throwaway edits (`git status` clean apart from the change under review).

## Report

```
Live check: <branch or PR>, <web|electron>, instance <name> (slot N), commit <sha>

Checked
- <state>: <what was done> → <what was seen> (screenshot / request / curl output)

Problems
- [blocker|should fix|nit] <what is wrong>, <how to reproduce>, <file:line if known>

Not checked
- <state or surface>: <why> (needs premium, needs a real exchange key, native dialog, ...)
```

Report what was observed, not what the code implies. A state that could not be reached is listed
under "Not checked", never folded into "Checked".
