# Checking in Electron

Use Electron only when the change touches `frontend/app/electron/`, `window.interop`, the starling
launch path, native dialogs, tray, auto-update, or anything gated on `isPackaged` (which means
"running under Electron", not "production build"). Everything else is faster to check in web mode.

## Start and attach

`pnpm run live-check start --mode electron` reserves a free CDP port in 9300-9399 (or
`--debugger-port <port>`) and returns it as `urls.cdp`. It refuses a second Electron session from
the same checkout: the dev main build in `app/dist` is shared per checkout and bakes in the Vite
URL, so both windows would load one app. Electron sessions from different checkouts are fine.

- Attach with a DevTools MCP server started with `--browserUrl <urls.cdp>`. MCP servers read their
  arguments when the agent session starts, so either pass `--debugger-port` with the port the
  server was configured for, or drive the window with a short CDP script (below). Keep MCP
  configuration in user or local settings, never in the repo.
- Dev Electron opens a DevTools window too, and it is often the **first** page in
  `<urls.cdp>/json/list`. Pick the target whose `url` starts with `urls.app`; `window.interop`
  being defined confirms it is the app.
- A CDP script needs no dependency: Node 24 has a global `WebSocket`. Fetch `/json/list`, open
  the app target's `webSocketDebuggerUrl`, and send
  `{ id, method: 'Runtime.evaluate', params: { expression, awaitPromise: true, returnByValue: true } }`.
  The create-profile wizard works from there with buttons clicked by text and fields set with the
  native value setter plus a bubbling `input` event.
- A relaunched window can come up tiny (around 160x90 CSS px). Read `innerWidth` and
  `innerHeight` before calling a layout broken.

## userData

Dev Electron keeps saved passwords, app config and localStorage in one `develop_userdata` folder
shared by every dev instance. On Linux the CLI gives each electron session a throwaway one
(`XDG_CONFIG_HOME` under the temp dir) unless `--no-isolate-userdata` is passed, and removes it on
stop. On macOS and Windows Electron ignores that variable: the JSON says
`"userData": "shared with every dev instance"`. There, read and save anything the check touches
(a localStorage key, a saved password) before it and restore it after, or ask the user first.

| Platform | Shared dev userData |
| --- | --- |
| Linux | `~/.config/rotki/develop_userdata` |
| macOS | `~/Library/Application Support/rotki/develop_userdata` |
| Windows | `%APPDATA%\rotki\develop_userdata` |

## Traps

- **Reloading the page logs the user out.** Navigate instead; reload only on the login page.
- Never click anything that opens a native dialog (directory picker, native menu): CDP cannot
  see or dismiss it and the session blocks.
- `localStorage` key `rotki.backend_url` makes Electron treat the backend as external and stop
  spawning its own; it survives restarts. Never set it in a check.
- Every dev Electron start re-registers itself as the system `rotki://` handler
  (`registerProtocolClient` in `electron/main/application.ts`). On Linux the session's throwaway
  config dir keeps that contained; on macOS and Windows, and with `--no-isolate-userdata`, it
  re-points `rotki://` links at the dev binary like any `pnpm dev` run. Say so in the report if
  the check touched deep links or OAuth.
- `pnpm dev` skips main-process guards gated on `import.meta.env.DEV` (the `openUrl` allow-list,
  for example), so a production-only bug does not show there.
- Editing `electron/main/**` needs a restart of the session (stop, start) to take effect.
