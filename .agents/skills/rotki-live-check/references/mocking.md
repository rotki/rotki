# Faking backend responses

Fake at the network layer, never by writing Pinia stores: that skips login, task polling, schema
parsing and the failure path. Two ways, by scope:

| Way | Scope | Use for |
| --- | --- | --- |
| A `window.fetch` wrapper in the page | one tab of your session | most checks: failures, edge-case payloads, held requests |
| `frontend/dev-proxy/async-mock.json` | every stack started from this checkout after the file exists | async queries that need realistic task timing. The file also switches the dev-proxy on for every run in the checkout, so create it only when no one else runs a stack here, and delete it after |

## The fetch wrapper

Install it as the `initScript` of a chrome-devtools `navigate_page` call with `type: "url"` to the
login page (`new_page` takes no init script). It then runs before any app script and survives
login and route changes, which stay on the same document. A hash-only change is not a document
load: force one with a throwaway query (`http://localhost:<dev>/?probe=1#/route`). A reload drops a
wrapper that was added later.

Match exact paths, never substrings (`/api/1/exchanges` must not catch
`/api/1/exchanges/supported`), and add to the real task list instead of replacing it, or
unrelated backend tasks vanish from the app:

```js
(() => {
  const realFetch = window.fetch.bind(window);
  const json = (body, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  });
  const FAKE_TASK = 990001;
  window.__hits = [];

  window.fetch = async (input, init) => {
    const url = new URL(typeof input === 'string' ? input : input.url, location.href);
    const method = (init?.method ?? (typeof input === 'string' ? 'GET' : input.method)).toUpperCase();
    const route = `${method} ${url.pathname}`;

    if (route === 'GET /api/1/exchanges') {
      window.__hits.push(route);
      return json({ result: [], message: '' });
    }
    if (route === 'GET /api/1/tasks') {
      const real = await (await realFetch(input, init)).json();
      real.result.completed = [...(real.result.completed ?? []), FAKE_TASK];
      return json(real);
    }
    if (route === `GET /api/1/tasks/${FAKE_TASK}`) {
      window.__hits.push(route);
      return json({
        result: { status: 'completed', outcome: { result: null, message: 'boom', cause: 'network' }, status_code: 502 },
        message: '',
      });
    }
    return realFetch(input, init);
  };
})();
```

## Response shapes

- Every body is `{ result, message }`, snake_case. The frontend unwraps `result` and camelCases it.
- A failure is a non-2xx status with `{ result: null, message: '<text>', cause: '<cause>' }`.
  `cause` is one of `FailureCause` in `rotkehlchen/errors/cause.py` (for example `network`,
  `auth`). The frontend reads it to choose between offering a retry and naming a fix, so a fake
  without it can take a different path than a real failure.
- An async query needs three answers:
  - the call: `{ result: { task_id: <id> }, message: '' }`;
  - `GET /api/1/tasks`: `{ result: { pending: [...], completed: [..., <id>] }, message: '' }`;
  - `GET /api/1/tasks/<id>`: `{ result: { status: 'completed', outcome: { result, message }, status_code }, message: '' }`.
    `status_code` sits next to `outcome`. A failed task puts `message` and `cause` inside
    `outcome` and a non-2xx `status_code` next to it.
- To hold a request mid-flight (loading states, a background query still running), have the
  wrapper `await` a promise you resolve later from another `evaluate_script` call.

## Proof

- Read `window.__hits` before trusting what the screen shows. An empty table with no hit means
  the stub never ran.
- A failed task or refresh shows as a failed row in the background-work dock (bottom right), not
  as a toast or an inline message, and the data already on screen stays. Look there before
  reporting that a failure is swallowed.
- To switch fakes on and off without a reload, have the wrapper read a `window.__fail` set of
  `METHOD /path` routes and change it with `evaluate_script`.
- Shape the fixture to the cases under review: an added and a removed item, a count of 1, an
  empty list, a missing optional field. A happy-path fixture reviews nothing.
- In the report, say which results came from fakes and which from the real backend.
