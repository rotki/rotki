import type { Router } from 'vue-router';

/** The vue-router position of the current history entry, `undefined` when it carries none. */
export function historyPosition(router: Router): number | undefined {
  const { history } = router.options;
  // The router types leave `state` out of its history since vue-router 5.7, but the web history still has it.
  if (!('state' in history) || typeof history.state !== 'object' || history.state === null || !('position' in history.state))
    return undefined;
  const { position } = history.state;
  return typeof position === 'number' ? position : undefined;
}
