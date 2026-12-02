import { startPromise } from '@shared/utils';
import { nextTick } from 'vue';
import { type RouteLocationNormalized, type RouterScrollBehavior, START_LOCATION } from 'vue-router';
import { type BackNavigationTracker, readSequence } from '@/modules/shell/overlay/use-back-navigation';

/** Input that means the user has taken over scrolling, so a pending restore must let go. */
const USER_SCROLL_EVENTS = ['keydown', 'pointerdown', 'touchstart', 'wheel'] as const;

/** How long a restore keeps retrying while the page renders the content it scrolls to. */
const DEFAULT_RESTORE_TIMEOUT_MS = 3000;

export interface BodyScrollRestoration {
  /** A `beforeEach` guard recording the offset of the entry being left. */
  remember: (to: RouteLocationNormalized, from: RouteLocationNormalized) => void;
  scrollBehavior: RouterScrollBehavior;
}

function scrollToHash(hash: string): void {
  const element = document.getElementById(hash.replace(/#/, ''));
  if (!element)
    return;

  setTimeout(() => {
    startPromise(nextTick(() => {
      document.body.scrollTo({
        behavior: 'smooth',
        left: 0,
        top: element.offsetTop - 80,
      });
    }));
  }, 200);
}

/**
 * Brings back the vertical scroll offset each history entry had when it was left. The body
 * never scrolls horizontally (`overflow-x: hidden`).
 *
 * @remarks
 * The app scrolls `document.body`, not the window, so the `savedPosition` vue-router records is
 * always the origin. Offsets are instead kept per entry under the back-navigation tracker's
 * stamp, which unlike vue-router's `position` never repeats across live entries.
 *
 * A page usually renders its content after mount (the report checklist loads its rows then), so
 * a single scroll at navigation time gets clamped to a page too short to hold it. The restore
 * retries every frame until the offset sticks, the timeout passes, the user scrolls, or a
 * navigation leaves the page. A same-page navigation does not stop it, since tables write their
 * remembered filters into the query on mount. Each attempt jumps rather than following the
 * body's smooth `scroll-behavior`: a smooth scroll has not arrived by the next frame, so
 * retrying would restart it every frame.
 *
 * Offsets live in memory: a reload starts at the top, as it did before.
 */
export function createBodyScrollRestoration(
  tracker: Pick<BackNavigationTracker, 'currentEntry'>,
  restoreTimeoutMs: number = DEFAULT_RESTORE_TIMEOUT_MS,
): BodyScrollRestoration {
  const offsets = new Map<number, number>();
  let cancelRestore: (() => void) | undefined;

  function restore(top: number): void {
    cancelRestore?.();
    const body = document.body;
    const deadline = Date.now() + restoreTimeoutMs;
    let frame: number | undefined;

    const stop = (): void => {
      if (frame !== undefined)
        cancelAnimationFrame(frame);
      for (const event of USER_SCROLL_EVENTS)
        window.removeEventListener(event, stop, { capture: true });
      cancelRestore = undefined;
    };

    const attempt = (): void => {
      frame = undefined;
      body.scrollTo({ behavior: 'instant', top });
      if (Math.abs(body.scrollTop - top) < 1 || Date.now() >= deadline)
        stop();
      else
        frame = requestAnimationFrame(attempt);
    };

    for (const event of USER_SCROLL_EVENTS)
      window.addEventListener(event, stop, { capture: true, passive: true });
    cancelRestore = stop;
    attempt();
  }

  return {
    remember(to, from): void {
      if (from === START_LOCATION)
        return;
      if (to.path !== from.path)
        cancelRestore?.();
      offsets.set(tracker.currentEntry(), document.body.scrollTop);
    },
    scrollBehavior(to, from, savedPosition): ReturnType<RouterScrollBehavior> {
      if (to.hash) {
        scrollToHash(to.hash);
        return { el: to.hash };
      }

      // vue-router hands a saved position over only on a history pop or the first navigation.
      const entry = savedPosition ? readSequence() : undefined;
      const top = entry === undefined ? undefined : offsets.get(entry);
      if (top !== undefined) {
        restore(top);
        return false;
      }

      if (from.path !== to.path && !to.query.keepScrollPosition) {
        document.body.scrollTo(0, 0);
        return { left: 0, top: 0 };
      }
      return false;
    },
  };
}
