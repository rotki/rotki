---
name: rotki-ui-polish
description: Polish and audit rotki frontend UI before it ships. Checks spacing, typography, color and contrast, layout and layout shift, loading, empty and error states, state transitions, motion, accessibility, in-place confirmations and inline errors (popovers over modals), and copy, then verifies them in the running app. Use when asked to polish, tidy, review or audit a rotki screen, component, dialog or table, when adding a confirmation or error message, when a UI change is ready for review, or when something "looks off", jumps, flickers or feels unfinished.
---

# rotki UI polish

Polishing is finding and fixing the gaps between "it works" and "it feels finished": the
inconsistent gap, the spinner that flashes for 80 ms, the table that jumps when data lands, the
error that never reaches the user. This skill is a process and a checklist for that, tied to how
rotki is built (`@rotki/ui-library` 3, Tailwind 4, Vue 3, Electron).

`AGENTS.md` stays the source of the project rules (Frontend development, Behavior rules, Checking
frontend work in the running app). This skill does not restate them; it applies them to a screen.

## Inputs

Settle the scope first: which route, component, dialog or diff. With a diff, polish what it
touches plus the states it can put the screen in, not the whole app. Read the changed `.vue` files
and the composables that feed them before forming opinions.

## Process

1. **Map the states.** List every state the scope can be in before looking at pixels. Use the
   state matrix in [references/checklist.md](references/checklist.md#1-state-matrix). For each one
   note how to reach it (real data, a `window.fetch` patch, a setting). States nobody can reach in
   the running app are the ones that ship broken.
2. **Read the code against the checklist.** Go through
   [references/checklist.md](references/checklist.md) section by section. Record findings as
   `file:line`, the rule, and the visible effect. Skip sections that cannot apply and say so.
3. **Check it live.** Code reading misses spacing, contrast, overflow and shift. Start an isolated
   instance as `.agents/skills/rotki-live-check/SKILL.md` describes
   (`pnpm run dev:web --instance <name> --no-seed`), walk each
   state from step 1, and measure with the snippets in
   [references/measure.md](references/measure.md). Check light and dark, privacy mode on, and at
   least two widths (a narrow window around 1024px and a wide one around 1600px). Throttle the
   network or delay faked responses to see loading and transitions at human speed. For a screen
   that shows balances or long lists, also run it on a large profile (many chains, a hundred or
   more assets) copied into the instance: a small seeded profile hides slow first loads and rows
   reordering. Record the first load timeline from `measure.md` there. A browser
   pane or tab that is not visible never fires `requestAnimationFrame`, so transitions freeze
   mid-way and timings are wrong: judge motion only with the page on screen.
4. **Fix in the right layer.** A problem in a `Rui*` component is fixed in
   [rotki/ui-library](https://github.com/rotki/ui-library), never with overrides here (see
   `AGENTS.md`). A problem shared by many screens is fixed in the shared component or composable
   (`modules/core/`, `modules/shell/`), not per page. Prefer removing a one-off style over adding
   one.
5. **Re-verify and report.** Re-run the live check for every fixed item, then report in the
   format below.

## Severity

- **Blocker**: wrong or hidden information, a failure the user cannot see, a control that cannot be
  reached by keyboard, text below contrast minimums, a layout that breaks at a supported width.
- **Should fix**: visible inconsistency (spacing, type scale, alignment), layout shift, loading
  flash, a transition that snaps or stalls, missing empty state.
- **Nit**: taste. Report it once, do not churn code for it.

## Report

```
## <scope>
States checked: <list>, not checked: <list and why>
Widths / themes: <what was looked at>

### Fixed
- [severity] file:line. What was wrong, what changed, how it was verified, and the measured
  number before and after (contrast ratio, shift score, loader ms, seconds to the first number).

### Left open
- [severity] file:line. What is wrong and why it is not fixed here (library fix, out of scope,
  needs a decision).
```

Say plainly what was only read in code and never seen running. Do not mark an item verified from a
unit test: happy-dom has no layout, so spacing, overflow and shift claims need the live app.

## Rules of thumb

- Polish does not stop at looks. A screen that looks finished but deletes the wrong row is not
  finished: while reading the code, also follow what each action does to which record (row keys,
  selections, stale closures, double submits). Report those as blockers.
- Consistency beats local perfection. Match the nearest existing pattern before inventing one.
- Every async region answers four questions: what shows while loading, when nothing came back,
  when it failed, and when it is stale.
- Space is reserved before content arrives. Nothing that loads later may push what the user is
  reading or about to click.
- Motion explains a change; it never delays the user. Respect the app's animation setting and
  `prefers-reduced-motion`.
- Ask and report where the user acted: a popover beside a button, a question inside its menu,
  row or dialog footer, errors on their field or in a strip above their list. A modal only when
  there is nothing to anchor to. See
  [section 10 of the checklist](references/checklist.md#10-questions-and-feedback-in-place).
- Color is never the only carrier of meaning (status, gain/loss, errors).
