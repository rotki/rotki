# Users and profiles

## A throwaway user (the default)

A session starts with an empty data dir and the app opens on "Set up rotki". Either:

- In the UI: "Create a new profile", fill the name and both passwords under "Create your profile"
  (leave "I have rotki premium" off), continue to "Preferences", then "Create profile". Labels come
  from `create_account.*` in `frontend/app/src/locales/en.json`, the step order from
  `modules/auth/create-account/use-create-account-steps.ts`.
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
   through the same endpoints the app uses. Repeatable and shares nothing.
2. **Write rows from a script**, for states no endpoint creates: log the profile out over the API,
   open its DB with the backend's own `DBHandler` from the repo venv, then log in through the app.
   Background tasks on login can supersede seeded rows.
3. **Seed from real data**, only when the user asks for it: `pnpm run live-check start --seed`
   copies the real rotki data dir (real profiles included) into the new instance, minus logs,
   SQLite WAL/SHM files and `*.backup` files. Set `ROTKI_SEED_SOURCE` to a scratch dir laid out
   like the real one to copy a single profile.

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
