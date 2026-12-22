# Troubleshooting a live check

## The CLI fails to start

`pnpm run live-check start` prints `{ "error": ... }` with the last lines of the launcher log and
has already stopped what it started. The full log is in `frontend/logs/live-check/<session>.log`.

- `No module named 'sqlcipher3'` or a backend that dies at once: the venv is on the GIL build.
  Run `uv sync --python 3.14t` at the repo root and check
  `.venv/bin/python -c "import sys; print(sys._is_gil_enabled())"` prints `False`
  (`.venv\Scripts\python.exe` on Windows).
- A timeout on the first run: colibri and starling compile cold; pass `--timeout 30`.
- The launcher runs `uv sync --locked`, which drops the `lint` group. Restore it with
  `uv sync --python 3.14t --group lint` before running Python gates.

## The CLI refuses to stop

It only stops sessions started from the same checkout whose recorded launcher still runs that
session. If it refuses, or reports ports still held after SIGKILL, it keeps the session files and
changes nothing else. Find who holds the ports before removing anything, and never stop a process
that is not this session's:

| Purpose | Linux | macOS | Windows (PowerShell) |
| --- | --- | --- | --- |
| Who listens on a port | `ss -ltnp 'sport = :<port>'` | `lsof -nP -iTCP:<port> -sTCP:LISTEN` | `Get-NetTCPConnection -LocalPort <port> -State Listen` |
| A process's command line | `ps -o args= -p <pid>` | `ps -o args= -p <pid>` | `(Get-CimInstance Win32_Process -Filter "ProcessId=<pid>").CommandLine` |
| A process's binary | `readlink /proc/<pid>/exe` | `ps -o comm= -p <pid>` | `(Get-Process -Id <pid>).Path` |

Never `pkill -f` a script name or signal a bare process name: other agents run stacks on the same
machine. Never delete `.starling.lock` in a data dir.

## The backend

- `curl <core>/api/1/...` needs no session cookie and is the cheapest oracle for what is
  persisted. A page-context `fetch('/api/1/...')` against the Vite port returns `index.html`; use
  `<starling>` or read the app's own calls in the network list.
- Poll `GET /api/1/tasks/<id>` only for tasks you started: reading a finished task's result
  removes it, so polling one the app waits on makes the UI wait forever. `GET /api/1/tasks` only
  lists ids and is safe.
- Service logs, one file per session, are in `frontend/logs/`: `<date>_<time>_rotkehlchen.log`,
  `..._colibri.log` and `..._rotki_web.log` or `..._rotki_electron.log`.
- To check a Rust change is running, check the binary of the pid listening on its port (table
  above), not the build line.

## Things that read as product bugs

- rotki allows one active tab per backend; a second tab pauses the first.
- Dev builds persist Pinia stores to `sessionStorage`: clear `pinia.store.<id>` when state looks
  stale.
- Vite can serve a stale module after rapid edits: `touch` the file and fetch
  `http://localhost:<dev>/src/<path>` to check.
- A scripted `.click()` does not open a Rui autocomplete or menu: dispatch `pointerdown`,
  `mousedown`, `mouseup`, `click`, or click by snapshot uid. Drive an input with the native value
  setter plus a bubbling `input` event.
- A browser pane that is not visible runs no animation frames: transitions freeze and screenshots
  crop. Judge motion and layout only with the page on screen.
- The a11y snapshot lists nav links inside collapsed sidebar groups, and clicking one times out.
  Expand the group first, or set `location.hash = '#/route'` from `evaluate_script` (same
  document, so a fetch wrapper stays installed).
- A resize can no-op: read `window.innerWidth` back. A narrow window turns the nav rail into a
  drawer that closes on any outside click.
- A quiet console is not evidence that a request happened. Assert it in the network list or the
  fetch wrapper.

## Without the CLI

If the CLI cannot run here, start the stack by hand with the same isolation:
`pnpm run dev:web --instance <fresh-name> --no-seed --managed-env-file <scratch file>` from
`frontend/`, using a name no instance has used (`pnpm run dev:web --list`). Do not pass
`--accept-managed-env`. Stop it by the pid you started (Ctrl+C on Windows) and remove the instance
with `pnpm run dev:web --clean <fresh-name> --yes`.
