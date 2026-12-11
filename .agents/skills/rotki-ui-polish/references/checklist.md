# Polish checklist

Work through the sections in order. Each item names what to look for and, where rotki has one, the
primitive to use. Findings go in the report format from `SKILL.md`.

## 1. State matrix

List which of these the scope can reach, and how to reach each one in the running app:

| State | What to check |
|---|---|
| First load | Placeholder keeps the final layout's size; no blank flash before it |
| Refetch with data on screen | Old data stays visible with a light busy cue, it is not replaced by a skeleton |
| Empty | Says why it is empty and what to do next (add, change filters, sync); not a bare "No data" |
| Filtered to empty | Distinct from truly empty: offers to clear the filters |
| Error | Message reaches the user inline, with a retry when retrying can help |
| Partial | Some sources failed or are still loading: the rest renders and the gap is labelled |
| Stale | Data from an earlier sync is marked as such if it matters for decisions |
| Not queried yet | Distinct from zero. A failed or missing count never renders as 0 |
| Long and extreme values | Long names, addresses, 18-decimal amounts, huge and tiny numbers, many rows, one row |
| Disabled / premium-gated | The reason is visible (tooltip or text), not just a greyed control |
| Privacy and scramble | Amounts hide everywhere, including tooltips, edit forms and exports. The app-bar eye cycles normal, semi-private and private (`PrivacyMode`); scramble is a separate setting that replaces every number with random values. Check which is on before reading numbers: scrambled totals look like a bug |
| Sources finish at different times | Blockchain, exchanges, banks and manual balances load separately, and some read in their own step (eth2 staking, exchanges never queried). Until every source has answered, nothing reads as final: no empty state, no 0 total, no "add a source" prompt because one source is done. The fix is not a longer skeleton: on a large profile waiting for the network took 76 s. Show what is already known (the cached total) muted and `aria-busy`, as `NetWorthHeadline.vue` does, and keep the skeleton only when nothing complete is known. Check with the first load timeline in `measure.md` |
| Logged out and back in | State resets; nothing from the last session leaks or sticks |
| Selection mode | Selection survives a refresh only for rows that still exist; it ends when the last row goes; a bulk action in flight shows busy and blocks a second run |
| List changes under the user | After a delete, insert or refetch, every row key, selection and open menu still points at the same record. A table sorted by a value that is still loading (balances, prices) holds its row order until the load ends and re-sorts once: use `useHeldRowOrder` (`modules/dashboard/use-held-row-order.ts`) |
| Bulk action partly failed | A destructive bulk call that fails midway reloads the list, so rows already removed do not linger |
| Next page / end of list | Infinite scroll or "load more" shows a busy row while fetching and a clear end, never a silent stall |
| Reopen or tab switch | A drawer, tab or dialog that remounts its content (`v-if`, a changing `:key`) does not throw away cached data, typed search, or flash a skeleton each time |
| Debounced input | Text that depends on a debounced value (empty-state wording, result counts) reads the applied value, not the keystroke-by-keystroke one |

Row identity is a correctness check, not a style one, and it hides inside UI code: keys built from
the array index (`index + 1`, `v-for` index) move when the list changes, so selections and row
actions land on the wrong record. Keys come from the record itself.

For empty and failed tables use the table primitives: `useTableEmptyState`
(`modules/core/table/use-table-empty-state.ts`) and `TableEmptyNotice`, which already tell a
failure from "no rows" and "no rows after filtering". A server table injects its fetch failure;
a client-side list passes it with the `error` option. Card lists and drawers use the same
`TableEmptyNotice` instead of a hand-built empty block, so empty and error states look alike
everywhere.

## 2. Spacing and alignment

- Prefer Tailwind's scale over arbitrary values for spacing and sizing (`gap-*`, `p-*`, `m-*`,
  `space-*`, `w-*`, `h-*`, `size-*`, `min-*`, `max-*`). Tailwind 4's spacing scale is dynamic:
  the number is a multiple of `--spacing` (0.25rem in rotki) in steps of 0.25, so every whole
  pixel value has a class. Divide the pixels by 4: `p-[12px]` is `p-3`, `w-[200px]` is `w-50`,
  `mt-[6px]` is `mt-1.5`, `mt-[13px]` is `mt-3.25`. Rewrite those as the exact class; do not
  round, since that moves the layout. Separately, an odd value (`3.25`, `0.75`) next to
  neighbours on the usual rhythm is worth a look in the live app: if it was not deliberate
  (aligning to an icon or a library control), move it to the rhythm. Keep an arbitrary value
  only when it makes sense: something the scale cannot express (a `calc()`, a viewport
  fraction, a non-pixel unit, a width a library component requires), and say why in a comment
  when it is not obvious.
- Siblings of the same kind share one gap. A card body, a dialog body and a page section each use
  the spacing their neighbours already use.
- Prefer `gap` on the parent over margins on children; a stray `mt-*` on the first child or `mb-*`
  on the last is a smell.
- Left edges line up: headings, field labels, table first columns and action rows share a start
  line. Check with the "Alignment" snippet in `measure.md`.
- Icons align optically with their text (same line box, centred); icon-plus-label buttons use the
  library's slots, not hand margins.
- Numeric columns right-align; text columns left-align; actions sit at the row end.
- Dense areas (tables, task dock, pill bar) keep the density of their neighbours.

## 3. Typography

- Use the ui-library type utilities (`text-h1`..`text-h6`, `text-subtitle-1/2`, `text-body-1/2`,
  `text-caption`, `text-caption-2`, `text-overline`) for semantic roles. Raw Tailwind sizes
  (`text-sm`, `text-xs`) are fine for small adjustments but should not invent a new hierarchy.
- One heading level per region; heading tags follow document order (no `h5` straight after `h2`).
- Secondary text uses `text-rui-text-secondary`, disabled `text-rui-text-disabled`. No ad hoc
  greys or opacity tricks for hierarchy.
- Classes that generate no CSS are silent bugs (`font-italic` is not Tailwind; it is `italic`).
  When a class looks unfamiliar, check it renders: compare the computed style live, or grep the
  codebase for other uses.
- Information hidden until hover (`opacity-0 group-hover:opacity-100`) is invisible to keyboard
  and touch users; add `group-focus-within:` or show it muted.
- Library components are sized with their props (`size`, `variant`), not `!` overrides such as
  `p-2!`.
- Amounts and changing numbers use `tabular-nums` so digits do not shift as values update.
- Addresses and hashes use the mono stack and truncate in the middle, with the full value
  available (copy, tooltip).
- Long text truncates on purpose (`truncate`, `line-clamp-*`) with the full text reachable; no
  overflow and no wrapping that breaks a row's height in a table.
- Sentence case for labels and buttons, consistent verbs ("Save", not "Save" in one dialog and
  "Apply" in its twin). Locale keys alphabetized, no dynamic keys.

## 4. Color and contrast

- Colors come from theme tokens (`rui-primary`, `rui-error`, `rui-text-secondary`,
  `rui-surface*`, `rui-divider`), never hex or Tailwind palette colors that ignore dark mode.
- Text contrast: 4.5:1 for body text, 3:1 for large text (18.66px bold / 24px). Non-text UI
  (borders of inputs, icons that carry meaning, focus ring): 3:1 against the adjacent color.
  Measure in both themes with `measure.md`.
- Text on tinted fills (`*-soft`, `*-subtle`, chips, badges, alerts) is the most common failure;
  check those first.
- A theme token is not proof of contrast. `text-rui-primary` as text fails on dark surfaces; use
  `dark:text-rui-primary-lighter` (the pattern the library's own links use) or a library button.
  `rui-grey-*` shades used as text need the same check in both themes.
- Status and gain/loss are never color only: pair with an icon, sign or label.
- Surfaces separate with borders and surface tokens; there is no elevation. Do not add
  `shadow-*` to fake depth (role shadows for menu, drawer, tooltip, control already exist).

## 5. Layout and layout shift

- Nothing that arrives later moves content the user is reading or about to click. Reserve space:
  skeleton or placeholder with the final height, fixed row heights, `min-h-*` on regions that fill
  asynchronously, fixed-size image and icon boxes.
- Toggling a state (loading, error, expanded) does not resize the surrounding layout unless the
  user asked for it.
- Badges, counters and spinners that appear inside buttons or tabs do not change their width:
  reserve the slot or overlay it.
- Scrollbars appearing must not shift the page horizontally (`scrollbar-gutter: stable` where a
  container's height changes).
- Tables are an `outlined` `RuiDataTable`, not one in a `RuiCard`, so sticky headers and
  pagination bind to the right scroll box. That includes tables inside settings sections; a
  selection bar or toolbar goes in the table's `toolbar` slot and an alert or failure strip in its
  `status` slot. `modules/core/table/TableFrame.vue` frames content that is not one
  `RuiDataTable` (a calendar, a skeleton swap, a table that collapses away).
- A section matches its siblings' chrome (on settings pages: `SettingCategory`, the
  `pt-5 border-t border-default` separator, the header rule). When the shared component cannot
  express what the section needs (for example header actions), extend the shared component
  instead of hand-copying its markup. Shared components such as `SettingCategoryHeader` are the
  reference for their own pages: a mismatch with the type scale there is one finding against the
  shared component, not one per page.
- A toolbar or alert placed above an `outlined` `RuiDataTable`, outside its outline, is a finding:
  move it into the `toolbar` or `status` slot. A section component that is already the table's
  frame (a collapsible card such as the dashboard's `DashboardExpandableTable`) is fine when it has
  no scroll box of its own, so sticky headers and pagination bind to the page. The empty, filtered
  and failed states still go through `TableEmptyNotice`.
- Summary rows (totals, counts) render only when there is something to sum; "Total 0 B" under an
  empty state is a finding.
- Check at a narrow (~1024px) and a wide (~1600px) window: no horizontal page scroll, no clipped
  controls, no orphaned single-word lines in headers, grids reflow sensibly.
- Dialogs keep their actions visible when the body scrolls; their width does not jump between
  steps.
- Measure shift with the `layout-shift` snippet in `measure.md`; any shift during a state change
  the user did not trigger is a finding.

## 6. Loading states

- Pick by duration: under ~300ms show nothing; up to a few seconds a skeleton
  (`RuiSkeletonLoader`) shaped like the content or an inline `RuiProgress`; long or unknown work
  goes to a task in the task dock with progress.
- Avoid the flash: a loader that may finish quickly should appear after a short delay and, once
  shown, stay long enough to read (roughly 300ms minimum) so it does not blink.
- A refetch keeps existing data on screen; replacing it with a skeleton on every refresh is a
  finding. When a value would be misleading while it moves (a delta mid-recalculation), keep the
  last value with an "updating" cue (dimmed, `aria-busy`) instead of a skeleton. The net worth
  and its delta in `NetWorthHeadline.vue` are the reference: `text-rui-text-secondary` and
  `aria-busy` while provisional, plain once settled. A skeleton is for when there is no previous
  value. If code comments defend the skeleton, report it as a
  decision for the maintainer, not a fix.
- A comparison with no baseline says so ("no earlier snapshot"); it does not render "0 %".
- The control that started the work shows it is busy (`loading` prop) and blocks double submits;
  other controls stay usable unless they conflict.
- Loading is announced to assistive tech where it matters (`aria-busy` on the region, or an
  `aria-live` status) and focus is not lost when content swaps in.
- Cancelling is possible for long work, and a user cancel is not reported as a failure
  (`isRequestCancellation`).

## 7. State transitions

Treat each async region as a small state machine and check every edge, not just the end states.

- idle to loading to success, to empty, to error, and error to retry to success all render
  correctly; the retry path is the one most often broken.
- Rapid repeat actions (double click, typing in a filter, switching tabs mid-load) do not show
  stale results: the last request wins, earlier ones are cancelled or ignored.
- Filter and pagination changes reset scroll and page sensibly and keep the selection rule
  consistent.
- Optimistic updates roll back visibly on failure.
- Navigating away and back restores what the user would expect (filters, scroll, expanded rows)
  or deliberately resets; it does not half-restore.
- Background updates (task completion, websocket messages, balance refresh) do not reorder or
  move rows under the cursor or steal focus.
- A watcher in a composable used by many components registers once per caller; check the network
  tab for duplicate requests on a state change.

## 8. Motion and transitions

- Motion explains where something came from or went (expand, enter, reorder). Decorative motion
  is a nit to remove.
- Durations: small UI changes 100 to 200ms, larger panels 200 to 300ms. Nothing blocks input while
  animating.
- Enter and leave are symmetrical in feel; `v-if` swaps that cause a one-frame collapse use a
  `Transition` with `mode="out-in"` or reserve the space.
- `TransitionGroup` lists move rows instead of jumping (scoped CSS modules are allowed for these,
  per `AGENTS.md`).
- The app has a global animation setting (`.animations-disabled`); new animation must still be
  correct when it is on, and respect `prefers-reduced-motion` (`motion-reduce:*`).
- No flicker between states: check by recording or stepping frames with the throttled network.

## 9. Accessibility

- Every interactive element is reachable and operable by keyboard, in a sensible order, with the
  visible focus ring kept (no `outline-0` or `outline-hidden`).
- Icon-only buttons have an `aria-label`; decorative icons are hidden from assistive tech.
- Inputs have labels (the ui-library label above, or `labelPlacement: 'hidden'` with a label still
  set), and errors are tied to their field.
- Dialogs trap focus, restore it to the opener on close, and close on Escape unless that loses
  work.
- Menus, tabs and expandable rows expose their state (`aria-expanded`, `aria-selected`).
- Dynamic results (save confirmations, inline errors, filter result counts) are announced with an
  `aria-live` region when they appear away from focus.
- Targets are at least 24 by 24 CSS px, with spacing so a click does not land on the neighbouring target.
- Tooltips are not the only place essential information lives, and they work on keyboard focus.
  A shared wrapper that labels a button only through its tooltip (check `MenuTooltipButton`)
  leaves every caller unlabelled: fix it once in the wrapper.

## 10. Questions and feedback in place

Ask and report where the user acted. A modal stacked over the page is the last resort, kept only
when there is nothing to anchor to. Every new `useConfirm().ask()` call
(`modules/core/common/use-confirm.ts`, backed by `useConfirmStore` in `use-confirm-store.ts`;
search for both) or message dialog is a finding unless it is one of those cases.

### Asking: pick the placement by where the action lives

All placements share `ConfirmQuestion { title?, message, confirmLabel, tone? }`
(`modules/shell/components/confirm-question.ts`) and render `InlineConfirm`.

| The action is... | Ask with | Behaviour to check |
|---|---|---|
| A standalone button | `ConfirmPopover` | Anchored beside the button; focus on Cancel while open, back on the trigger after an answer |
| An entry in a menu | `ConfirmMenu` (`ask(question, onAccept)` from the slot, or `useConfirmMenuAsk()` in a child component) | The menu stays open through the click; focus returns to the entry on cancel |
| A button that can become its own question | `ConfirmInPlace` | The button turns into the question and back; focus returns to it |
| A table row action | `RowActions` with a `delete-confirm` question, `useTableRowDeletion` | The row asks; "Delete" label and error tone filled in. A row that wires its own `ConfirmPopover` or a hand-built yes/no is a should-fix: move it to `RowActions` |
| Inside a dialog | The dialog footer (`BigDialog` discard question) | No second dialog on top of the first |
| Nothing to anchor to (route guard, session teardown, multi-choice bulk delete) | Modal via `ask()` | It settles on every way out (Escape, overlay, back) |

- `tone` is warning by default and `error` for anything that destroys data. The confirm label
  names the action ("Delete backup"), not "OK" or "Yes".
- Reversible actions need no confirmation at all; offer undo or just do it.
- The question names the object and what will be lost.

### Reporting failures

- A failed save keeps its dialog open with what the user typed. Field errors go to their fields
  (`useSaveFailure` in `modules/core/form/use-save-failure.ts`, server messages through
  `setServerErrors`, never a schema rule); anything else goes to the dialog's `failure` /
  `failure-title` strip.
- A failed load or row action shows a `FailureStrip` (`modules/shell/components/FailureStrip.vue`)
  above its list. Bind `@retry` only when retrying can help; keep the failure in a
  `useFailureSlot()` (`modules/shell/components/named-failure.ts`) and bind the `NamedFailure`
  whole.
- A `catch` that only logs (`logger.error`) or an awaited action with no `catch` at all is a
  silent failure: the spinner stops and nothing explains why.
- A failed task's error lives in its task dock row. No toast, no drawer entry on top.
- Toasts are for light outcomes with no place of their own: finished exports, warnings, an empty
  selection. Never for an error the user must act on.
- A `notify()` call (`useNotificationDispatcher`, `modules/core/notifications/`) with
  `Severity.ERROR` for something that happened on the current screen is the most common way a
  failure ends up away from where the user acted. Treat it like a new `ask()`: a finding unless
  there is nowhere on screen to put the failure.
- Success that is already visible (the row appeared or disappeared, the task dock shows it) gets
  no extra message.
- Silence is a decision: every failure path reaches the user, user cancels are filtered with
  `isRequestCancellation`, and a failure never looks like "no data" or 0.
- Specs for an error path assert the message content, not only that something was shown.

## 11. Copy and content

- Labels say what the control does, buttons start with a verb, and the same action uses the same
  word everywhere. Dialog footers name the action ("Save note"), not the `BigDialog` default
  "Confirm".
- A label or placeholder promises only what the control does: a search that matches titles only
  says "Search by title".
- Cite locale findings by key (`notes_menu.tabs.in_this_page`), not by line in `en.json`.
- Empty and error text is specific and actionable, no jargon the user did not choose.
- Units, currencies and timestamps follow the user's settings (display currency, date format,
  decimal places); nothing hard-codes a format.
- Pluralization goes through i18n, never string concatenation.
