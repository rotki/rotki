# Users and profiles

## A throwaway user (the default)

A session starts with an empty data dir and the app opens on "Set up rotki". Either:

- In the UI: "Create a new profile". Under "Create your profile", fill the name and both
  passwords, tick "I have stored this password safely", then "Continue". Under "Preferences",
  untick "Send anonymous usage analytics" (a check is not usage), leave "I have rotki premium"
  closed, then "Create profile": the app lands on the dashboard logged in. Labels come from
  `create_account.*` in `frontend/app/src/locales/en.json`, the step order from
  `modules/auth/create-account/use-create-account-steps.ts`; read them there if these drift.
- Over the API, then **log in through the app**, because a login on the core port alone leaves
  Colibri without the user DB:

  ```bash
  curl -s -X PUT <core>/api/1/users -H 'Content-Type: application/json' \
    -d '{"name":"livecheck","password":"livecheck","sync_database":false}'
  curl -s -X PATCH <core>/api/1/users/livecheck -H 'Content-Type: application/json' \
    -d '{"action":"logout"}'
  ```

The profile field on the login page is an autocomplete: type the name with real key events and
submit with Enter, or a programmatic fill reverts on blur and reads as "Wrong password".

## When an empty profile is not enough

Pick the lightest option that reaches the state:

1. **Build it over the API** on the throwaway user: accounts, manual balances and history events
   through the same endpoints the app uses. Repeatable and shares nothing. The e2e suite already
   has data and calls for this: `frontend/app/tests/e2e/fixtures/account-balances/*.json` (two
   accounts, a few manual balances), and the request bodies in
   `frontend/app/tests/e2e/helpers/*-api.ts` (`apiAddBlockchainAccount`, `apiAddEvmEvent`, ...).
2. **Write rows from a script**, for states no endpoint creates: log the profile out over the API,
   then either pipe JSON inserts to `frontend/app/tests/e2e/scripts/seed-db.py <db> <password>`
   (`uv run python ...`; its docstring has the format) or open the DB with the backend's own
   `DBHandler` from the repo venv. `rotkehlchen/tests/utils/reconciliation.py` builds the
   reconciliation states. Log in through the app after. Background tasks on login can supersede
   seeded rows.
3. **Seed a test fixture DB** as a ready-made profile. The backend tests keep user DBs at old
   schema versions in `rotkehlchen/tests/data/v<N>_rotkehlchen.db`, all with password `123`.
   Logging in upgrades them, which is also a live check of the upgrade path. Lay one out as a data
   dir and seed from it:

   ```bash
   mkdir -p <scratch>/seed/users/fixture
   cp rotkehlchen/tests/data/v51_rotkehlchen.db <scratch>/seed/users/fixture/rotkehlchen.db
   ROTKI_SEED_SOURCE=<scratch>/seed pnpm run live-check start --seed
   ```

   Log in as `fixture` / `123`. `v51` opens on develop and holds 4 ETH accounts and 12 history
   events. Its addresses are real, so logging in queries chain data for them.
4. **Seed from real data**, only when the user asks for it: `pnpm run live-check start --seed`
   without `ROTKI_SEED_SOURCE` copies the real rotki data dir (real profiles included) into the new
   instance, minus logs, SQLite WAL/SHM files and `*.backup` files. To copy a single profile, lay
   it out in a scratch dir as above.

## Rules for a copied or real profile

- Use one only when the user asks, name it in the report, and never guess its password.
- **A premium profile syncs for real**: logging in can upload the copy to the user's premium
  account or pull a remote DB over it. Before the first login through the app, turn sync off over
  the API:

  ```bash
  curl -s -X POST <core>/api/1/users/<profile> -H 'Content-Type: application/json' \
    -d '{"password":"<password>","sync_approval":"no"}'
  curl -s -X PUT <core>/api/1/settings -H 'Content-Type: application/json' \
    -d '{"settings":{"premium_should_sync":false}}'
  curl -s -X PATCH <core>/api/1/users/<profile> -H 'Content-Type: application/json' \
    -d '{"action":"logout"}'
  ```

  `"sync_approval": "no"` refuses pulling a remote DB. Whether that first login can still upload
  before the setting changes is not verified, so for a profile whose remote backup matters, ask
  the user first.
- Logging in runs real network queries against the user's addresses and keys: slow, and it changes
  the copy, so the first load differs from the second.
- Never use a real profile for a screenshot that leaves the machine.
