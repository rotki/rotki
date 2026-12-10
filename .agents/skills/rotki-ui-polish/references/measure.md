# Measuring in the running app

Run these in the dev app's page context (browser devtools console, or an agent's in-page
JavaScript tool). They read the page and change nothing. Unit tests cannot replace them: happy-dom
has no layout.

Use Chrome, Edge or the Electron app: the layout-shift API exists only in Chromium. Each snippet is
one expression that declares nothing at the top level, so it runs the same in a REPL console, a
script tag or a tool that evaluates without REPL mode, and running them one after another never
collides. Snippets that start an observer replace the previous one when run again.

## Setup (run once per page load)

Sets the scope root and the helpers the other snippets use. A reload drops them; run it again.

```js
// The section you are polishing. Popovers, menus, dialogs and drawers are teleported to <body>,
// outside <main>: when checking one, open it and point the root at it (pick it in devtools, or
// use document.body).
window.__root = document.querySelector('main')

window.__ui = (() => {
  const ctx = Object.assign(document.createElement('canvas'), { height: 1, width: 1 })
    .getContext('2d', { willReadFrequently: true })
  // Any CSS color (rgb, oklch, oklab, color(), color-mix results) to sRGB bytes plus alpha 0..1.
  function rgba(color) {
    ctx.clearRect(0, 0, 1, 1)
    ctx.fillStyle = '#000'
    ctx.fillStyle = color
    ctx.fillRect(0, 0, 1, 1)
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data
    return [r, g, b, a / 255]
  }
  function over([r, g, b, a], base) {
    return [r * a + base[0] * (1 - a), g * a + base[1] * (1 - a), b * a + base[2] * (1 - a)]
  }
  // Composites translucent backgrounds (tinted fills such as bg-rui-primary/10) over the first
  // opaque one behind the element.
  function background(el) {
    const layers = []
    for (let node = el; node; node = node.parentElement) {
      const c = rgba(getComputedStyle(node).backgroundColor)
      if (c[3] > 0)
        layers.push(c)
      if (c[3] === 1)
        break
    }
    let base = layers.at(-1)?.[3] === 1 ? layers.pop().slice(0, 3) : [255, 255, 255]
    for (const layer of layers.reverse())
      base = over(layer, base)
    return base
  }
  function luminance(rgb) {
    const [r, g, b] = rgb.map((v) => {
      v /= 255
      return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
    })
    return 0.2126 * r + 0.7152 * g + 0.0722 * b
  }
  // Ratio of a text color painted on what is behind `el`.
  function ratio(color, el) {
    const bg = background(el)
    const fg = over(rgba(color), bg)
    const [hi, lo] = [luminance(fg), luminance(bg)].sort((x, y) => y - x)
    return Number(((hi + 0.05) / (lo + 0.05)).toFixed(2))
  }
  function contrast(el) {
    return ratio(getComputedStyle(el).color, el)
  }
  // Rendered and not hidden. Unlike offsetParent, this works inside position: fixed containers
  // (app bar, drawers, dialogs).
  function visible(el) {
    if (el.checkVisibility)
      return el.checkVisibility({ checkVisibilityCSS: true, visibilityProperty: true })
    return el.getClientRects().length > 0
  }
  // Close to the browser's computed name for the cases rotki has. When a result looks wrong,
  // read the name in the devtools accessibility pane.
  function accessibleName(el) {
    const by = el.getAttribute('aria-labelledby')
    const labelled = by
      ? by.split(/\s+/).map(id => document.getElementById(id)?.textContent ?? '').join(' ').trim()
      : ''
    return (el.getAttribute('aria-label')
      || labelled
      || el.labels?.[0]?.textContent
      || el.textContent
      || el.querySelector?.('img[alt]')?.alt
      || el.title
      || el.placeholder
      || '').trim()
  }
  function nearbyText(el) {
    for (let node = el.parentElement, i = 0; node && i < 6; node = node.parentElement, i++) {
      const text = node.textContent.trim()
      if (text)
        return text.slice(0, 40)
    }
    return ''
  }
  function describe(el) {
    return (el.className?.toString?.() || el.tagName).slice(0, 50)
  }
  // Where an element is: the nearest data-testid, then its class prefix.
  function label(el) {
    const id = el.closest?.('[data-testid], [data-cy]')
    const where = id ? (id.dataset.testid || id.dataset.cy) : ''
    return where ? `${where} > ${describe(el).slice(0, 30)}` : describe(el)
  }
  // Visually hidden helpers (sr-only, clipped 1px boxes) that only assistive tech sees.
  function srOnly(el) {
    const s = getComputedStyle(el)
    return el.classList?.contains('sr-only')
      || (s.position === 'absolute' && el.clientWidth <= 1 && el.clientHeight <= 1)
      || /rect\(0(px)?,? 0(px)?,? 0(px)?,? 0(px)?\)/.test(s.clip)
      || s.clipPath === 'inset(50%)'
  }
  return { accessibleName, background, contrast, describe, label, nearbyText, ratio, rgba, srOnly, visible }
})()
```

Before trusting a result, keep in mind:

- A page that is not visible (hidden browser pane, background tab) never fires
  `requestAnimationFrame`: transitions freeze and timings are wrong. Keep the page on screen.
- `el.click()` from a script is not user input, so layout shifts after it count as unexpected
  (`hadRecentInput` is false). Use a real click when you need that distinction.
- Navigating with `$router.push` keeps your observers alive; a reload drops them.
- An empty result means nothing matched inside `__root`. If the thing you are checking is an
  overlay, check that the root contains it before calling it clean.

## Layout shift during a state change

Start this, trigger the state change (refresh, filter, expand), then read `window.__shifts`. It
watches the whole page.

```js
(() => {
  if (!PerformanceObserver.supportedEntryTypes?.includes('layout-shift'))
    throw new Error('layout-shift is Chromium only: an empty result here would not mean "no shift"')
  window.__shiftObs?.disconnect()
  window.__shifts = []
  window.__shiftObs = new PerformanceObserver((list) => {
    for (const entry of list.getEntries()) {
      const nodes = (entry.sources ?? []).map(s => s.node).filter(Boolean)
      window.__shifts.push({
        atMs: Math.round(entry.startTime),
        value: Number(entry.value.toFixed(4)),
        byInput: entry.hadRecentInput,
        // false when every moved node is outside the scope (the task dock, a toast). Chrome
        // sometimes reports an ancestor such as BODY for content that moved inside the scope.
        inRoot: nodes.some(n => window.__root.contains(n) || n.contains(window.__root)),
        nodes: nodes.map(n => n.nodeType === 1 ? window.__ui.label(n) : n.nodeName),
      })
    }
  })
  window.__shiftObs.observe({ type: 'layout-shift', buffered: false })
  return 'recording into window.__shifts'
})()
```

An entry with `inRoot: true` and `byInput: false` is a finding unless the content change was the
user's own doing (a row they created appearing). Entries with `inRoot: false` are fixed overlays
such as the task dock moving on their own; ignore them for this scope. A total above 0.1 is a
blocker. `atMs` is page time, so it lines up with the first-load timeline below.

For a single element, take its box before and after:

```js
window.__before = document.querySelector('<selector>').getBoundingClientRect().toJSON()
// trigger the change, then:
window.__after = document.querySelector('<selector>').getBoundingClientRect().toJSON()
```

## Loader timing (flashes)

Records how long each spinner, busy region and skeleton inside `__root` stayed on screen. Start
it, trigger the action, then read the grouped summary below. A loader shown for under ~300ms is
a flash.

```js
(() => {
  window.__loaderObs?.disconnect()
  window.__loaders = []
  // RuiProgress renders role=progressbar, RuiButton and RuiDataTable set aria-busy while
  // loading, RuiSkeletonLoader pulses with animate-pulse
  const selector = '[role="progressbar"], [aria-busy="true"], .animate-pulse'
  const shown = new Map()
  const t0 = performance.now()
  const tick = () => {
    const now = new Set(window.__root.querySelectorAll(selector))
    for (const el of now) {
      if (!shown.has(el))
        shown.set(el, performance.now())
    }
    for (const [el, start] of shown) {
      if (!now.has(el) || !el.isConnected) {
        window.__loaders.push({
          what: el.getAttribute('aria-label') || window.__ui.label(el),
          atMs: Math.round(start - t0),
          shownMs: Math.round(performance.now() - start),
        })
        shown.delete(el)
      }
    }
  }
  window.__loaderObs = new MutationObserver(tick)
  window.__loaderObs.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['aria-busy', 'class'] })
  tick()
  return 'recording into window.__loaders'
})()
```

Read it grouped, one row per kind of loader and moment with how many there were (a table of
skeleton rows otherwise prints one line each):

```js
Object.values(Object.groupBy(window.__loaders, l => `${l.what}@${Math.round(l.atMs / 100)}`))
  .map(group => ({ ...group[0], count: group.length }))
```

`animate-pulse` also matches status dots that pulse on purpose; ignore those. To check that a
refetch keeps rows on screen, also watch `window.__root.querySelectorAll('tbody tr').length` and
look for a dip to zero.

## Contrast

Lists text below 4.5:1 against what is actually painted behind it, translucent tints included.
Typed values and placeholders of inputs are measured too. Disabled controls are skipped (WCAG
exempts them). Run it in both themes.

```js
(() => {
  const { ratio, visible } = window.__ui
  const enabled = el => visible(el) && !el.closest(':disabled, [aria-disabled="true"]')
  const style = el => getComputedStyle(el)
  const { label, srOnly } = window.__ui
  const text = [...window.__root.querySelectorAll('*')]
    .filter(el => enabled(el) && !srOnly(el) && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()))
    .map(el => ({ text: el.textContent.trim().slice(0, 40), where: label(el), ratio: ratio(style(el).color, el), size: style(el).fontSize, weight: style(el).fontWeight }))
  const fields = [...window.__root.querySelectorAll('input, textarea')]
    .filter(el => enabled(el) && (el.value || el.placeholder))
    .map(el => el.value
      ? { text: `value: ${el.value.slice(0, 30)}`, ratio: ratio(style(el).color, el), size: style(el).fontSize, weight: style(el).fontWeight }
      : { text: `placeholder: ${el.placeholder.slice(0, 30)}`, ratio: ratio(getComputedStyle(el, '::placeholder').color, el), size: style(el).fontSize, weight: style(el).fontWeight })
  return [...text, ...fields].filter(x => x.ratio < 4.5)
})()
```

Large text (24px, or 18.66px at weight 700) passes at 3:1, so drop those rows by hand. On a
long page, group the result by `ratio` to see each failing color once. The snippet does not see
text drawn in a canvas (ECharts axis labels and legends), background images, gradients or an
ancestor's `opacity`; check chart text by eye or with the devtools picker, and confirm results
near the threshold with the devtools contrast picker. Switch themes with the app's own theme
setting or by emulating `prefers-color-scheme`.

## Overflow and clipping

Two lists. `spill`: content that pokes more than 8px out of a box that does not clip it (focus
rings and badges spill 1 to 8px by design). `clipped`: content cut off by a box that hides its
overflow without an ellipsis. Both are horizontal; for vertical clipping look for a card or cell
whose text ends mid-line.

```js
(() => {
  const { label, srOnly, visible } = window.__ui
  // sr-only helpers are clipped on purpose
  const els = [...window.__root.querySelectorAll('*')].filter(el => visible(el) && el.clientWidth > 1 && !srOnly(el))
  const row = el => ({ el: label(el), text: el.textContent.trim().slice(0, 30), px: el.scrollWidth - el.clientWidth })
  return {
    spill: els
      .filter(el => getComputedStyle(el).overflowX === 'visible' && el.scrollWidth - el.clientWidth > 8)
      .map(row),
    clipped: els
      .filter((el) => {
        const s = getComputedStyle(el)
        return ['hidden', 'clip'].includes(s.overflowX)
          && s.textOverflow !== 'ellipsis'
          && el.scrollWidth - el.clientWidth > 1
      })
      .map(row),
  }
})()
```

A `clipped` row inside a deliberate scroller or carousel is fine; anything holding user data
(names, addresses, notes) is a finding. Also check
`document.documentElement.scrollWidth > window.innerWidth` for page-level horizontal scroll, at
both widths.

## Alignment

Prints the left edge of a set of elements that should share a start line.

```js
[...window.__root.querySelectorAll('<selector list>')]
  .map(el => [el.textContent.trim().slice(0, 30), Math.round(el.getBoundingClientRect().left)])
```

## Spacing inventory

Collects the gaps between consecutive siblings in a container, to spot the odd one out.

```js
(rects => rects.slice(1).map((r, i) => Math.round(r.top - rects[i].bottom)))(
  [...document.querySelector('<selector>').children].map(el => el.getBoundingClientRect()),
)
```

## Focus order and focus ring

Tab through the scope and log what receives focus and whether it shows a ring. The library's
`focus-ring` utility draws with an outline on some controls and a `box-shadow` on others, so both
are logged; a focused control with outline `none` and shadow `none` has no visible ring. Running
it again replaces the previous logger; `document.removeEventListener('focusin', window.__focusLog)`
stops it.

```js
(() => {
  if (window.__focusLog)
    document.removeEventListener('focusin', window.__focusLog)
  window.__focusLog = (e) => {
    const el = e.target
    const s = getComputedStyle(el)
    console.log(window.__ui.label(el), window.__ui.accessibleName(el).slice(0, 30), `outline: ${s.outlineStyle} ${s.outlineWidth}`, `shadow: ${s.boxShadow}`)
  }
  document.addEventListener('focusin', window.__focusLog)
  return 'logging focus to the console'
})()
```

## Unlabelled controls and small targets

Visible controls with no accessible name, or smaller than 24 by 24 px. Names come from
`aria-label`, `aria-labelledby` (ids that do not resolve count as no name), a `<label>`, text
content, an image's `alt`, `title` or a placeholder.

```js
(() => {
  const { accessibleName, label, nearbyText, srOnly, visible } = window.__ui
  // A visually hidden native input inside a <label> that draws the visible control (the library
  // checkbox and radio): the label is the target, not the 1px input.
  const drawnByLabel = el => el.matches('input') && srOnly(el) && el.closest('label')
  // Exempt from the size rule: text fields (the target is the field box the library draws, not
  // the bare <input>), and text links or buttons inside a sentence (WCAG 2.5.8 inline
  // exception): words of their own, laid out inline, sharing a line with text next to them.
  // Icon-only controls are never exempt.
  const sizeExempt = (el) => {
    if (el.matches('input:not([type="checkbox"], [type="radio"]), select, textarea'))
      return true
    if (!el.textContent.trim() || !getComputedStyle(el).display.startsWith('inline'))
      return false
    const r = el.getBoundingClientRect()
    return [...el.parentElement.childNodes].some((n) => {
      if (n.nodeType !== 3 || !n.textContent.trim())
        return false
      const range = document.createRange()
      range.selectNodeContents(n)
      return [...range.getClientRects()].some(t => t.top < r.bottom && t.bottom > r.top)
    })
  }
  return [...window.__root.querySelectorAll('button, a[href], [role="button"], input, select, textarea')]
    .filter(el => visible(el) && el.getBoundingClientRect().width > 0 && !drawnByLabel(el))
    .map((el) => {
      const r = el.getBoundingClientRect()
      return {
        name: accessibleName(el).slice(0, 30),
        where: label(el),
        near: nearbyText(el),
        small: !sizeExempt(el) && (r.width < 24 || r.height < 24),
        w: Math.round(r.width),
        h: Math.round(r.height),
      }
    })
    .filter(x => !x.name || x.small)
})()
```

A wrapping tooltip does not count as a name: icon-only buttons need an `aria-label`. A switch or
checkbox under 24px passes when the spacing around it reaches 24px (WCAG 2.5.8); check by eye.

## Getting the screen into a state

**Data states** (many assets, long names, many locations, big and tiny amounts): seed real data
through the instance backend rather than faking responses. Examples are `PUT /api/1/balances/manual`
and `PUT /api/1/assets/custom` (payloads in `docs/api.rst`), then log out and back in through the
app. Real data goes through the same parsing and tasks the user's would.

**Timing and failure states** (slow, failed, partial): patch `window.fetch` in the page, as
`AGENTS.md` describes, never by writing Pinia stores. rotki's client reads `globalThis.fetch` on
every call, so a patch applies without a reload; a reload drops it. This patch logs every URL (so
you can confirm it is live: read `window.__fetchLog` after a few seconds) and delays the requests
you choose:

```js
(() => {
  window.__realFetch ??= window.fetch
  window.__fetchLog = []
  // edit while it runs: which requests to hold back, and for how long
  window.__delay = { pattern: /\/api\/1\/tasks\/\d+/, ms: 2500 }
  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.url
    window.__fetchLog.push(url)
    if (window.__delay?.pattern.test(url))
      await new Promise(resolve => setTimeout(resolve, window.__delay.ms))
    return window.__realFetch(input, init)
  }
  return 'patched: see window.__fetchLog'
})()
```

To fail a request instead, return
`new Response(JSON.stringify({ result: null, message: 'boom' }), { status: 502 })` for the URLs
you pick. An async query needs three fakes: the call returns `{task_id}`, `GET /tasks` lists it,
and `GET /tasks/<id>` returns the outcome. Restore with `window.fetch = window.__realFetch`.

## First load timeline

The most useful single check for a data screen. Many bugs exist only for the seconds after login,
while some sources have answered and others have not: a false empty state, a 0 total, a gate that
opened on the first source. Delay the task polls with the fetch patch above (2 to 3 s), define
what to watch, start the sampler, then log out and back in in the same page.

```js
(() => {
  // what to record: edit the selectors for the screen you are checking
  window.__probe = () => ({
    total: document.querySelector('[data-testid="<total>"]')?.textContent.trim(),
    empty: !!document.querySelector('[data-testid="<empty-state>"]'),
    loaders: window.__root?.querySelectorAll('[role="progressbar"], [aria-busy="true"], .animate-pulse').length ?? 0,
  })
  clearInterval(window.__sampler)
  window.__timeline = []
  let last = ''
  window.__sampler = setInterval(() => {
    const snapshot = window.__probe()
    const key = JSON.stringify(snapshot)
    if (key !== last) {
      window.__timeline.push({ atMs: Math.round(performance.now()), ...snapshot })
      last = key
    }
  }, 50)
  return 'sampling into window.__timeline'
})()
```

`window.__timeline` lists only the moments something changed. Any moment that shows a state the
data does not support (empty while sources are pending, 0 before the total is known) is a
blocker. From the same timeline read three numbers and report them before and after a fix: the
time to the first number shown, the time to the final number, and the layout shift total from
the layout-shift snippet started alongside it. Fixing a false empty state by waiting longer moves
the first number later; compare both so the fix does not trade one problem for another. Stop with `clearInterval(window.__sampler)`. Timers slow down in a hidden pane, so keep
the page on screen.

## Slowing things down

- Throttle the network in devtools, or delay responses with the fetch patch, to watch loading and
  transitions at human speed.
- To catch a flash by eye, record a performance trace or screencast and step through frames; the
  loader timing snippet above gives the numbers.
- To check reduced motion, emulate `prefers-reduced-motion: reduce` in devtools rendering settings
  and also turn on the app's own animation setting.
- Screenshots of a scaled-down browser pane are too small to judge spacing by eye. Trust the
  numbers from the snippets, or emulate the exact viewport size.
