import { afterEach, beforeEach, describe, expect, it, type MockInstance, vi } from 'vitest';
import { defineComponent, nextTick } from 'vue';
import { createRouter, createWebHashHistory, type Router, type RouterHistory } from 'vue-router';
import { createBackNavigationTracker } from '@/modules/shell/overlay/use-back-navigation';
import { createBodyScrollRestoration } from './body-scroll-restoration';

vi.mock('vue-router', async () => vi.importActual<typeof import('vue-router')>('vue-router'));

const RESTORE_TIMEOUT_MS = 1000;

const Page = defineComponent({ render: () => null });

/** How far the body can scroll right now; happy-dom does no layout, so nothing clamps it. */
let scrollableHeight = 0;
let clock = 0;
let frames = new Map<number, FrameRequestCallback>();
let nextFrame = 0;

let history: RouterHistory;
let router: Router;
let bodyScrollTo: MockInstance<HTMLElement['scrollTo']>;

/**
 * Builds a router wired the way `@/router` wires it, against the real hash history, so a back
 * gesture arrives as a genuine `popstate` with the browser's entry state swapped in.
 */
async function setupRouter(): Promise<void> {
  history = createWebHashHistory();
  const tracker = createBackNavigationTracker();
  const restoration = createBodyScrollRestoration(tracker, RESTORE_TIMEOUT_MS);
  router = createRouter({
    history,
    routes: [
      { component: Page, path: '/list' },
      { component: Page, path: '/details' },
      { component: Page, path: '/other' },
    ],
    scrollBehavior: restoration.scrollBehavior,
  });
  router.beforeEach(restoration.remember);
  router.afterEach((_to, _from, failure) => {
    tracker.settle(Boolean(failure));
  });
  await router.push('/list');
  await settleScroll();
}

/** `scrollBehavior` runs a tick after the navigation resolves. */
async function settleScroll(): Promise<void> {
  await nextTick();
  await nextTick();
}

async function pop(move: () => void): Promise<void> {
  const landed = new Promise<void>((resolve) => {
    const remove = router.afterEach(() => {
      remove();
      resolve();
    });
  });
  move();
  await landed;
  await settleScroll();
}

function scrollBodyTo(top: number): void {
  document.body.scrollTop = Math.min(top, scrollableHeight);
}

function runFrames(count: number): void {
  for (let i = 0; i < count; i++) {
    const pending = [...frames.values()];
    frames = new Map();
    for (const callback of pending)
      callback(clock);
  }
}

describe('modules/shell/layout/body-scroll-restoration', () => {
  beforeEach(async () => {
    scrollableHeight = 5000;
    clock = 0;
    frames = new Map();
    vi.spyOn(Date, 'now').mockImplementation(() => clock);
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback): number => {
      frames.set(++nextFrame, callback);
      return nextFrame;
    });
    vi.stubGlobal('cancelAnimationFrame', (handle: number): void => {
      frames.delete(handle);
    });
    bodyScrollTo = vi.spyOn(document.body, 'scrollTo').mockImplementation((left?: ScrollToOptions | number, top?: number) => {
      scrollBodyTo(typeof left === 'number' ? (top ?? 0) : (left?.top ?? 0));
    });
    document.body.scrollTop = 0;
    await setupRouter();
  });

  afterEach(() => {
    history.destroy();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('should restore the body offset of the page Back returns to', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();

    expect(document.body.scrollTop).toBe(0);

    await pop(() => router.back());

    expect(document.body.scrollTop).toBe(800);
    // The body scrolls smoothly; a smooth scroll restarted every frame never arrives.
    expect(bodyScrollTo).toHaveBeenLastCalledWith({ behavior: 'instant', top: 800 });
  });

  it('should restore the offset Forward returns to', async () => {
    await router.push('/details');
    await settleScroll();
    scrollBodyTo(300);
    await pop(() => router.back());
    scrollBodyTo(50);

    await pop(() => router.forward());

    expect(document.body.scrollTop).toBe(300);
  });

  it('should keep trying while the page renders the content the offset needs', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();
    scrollableHeight = 200;

    await pop(() => router.back());

    expect(document.body.scrollTop).toBe(200);

    scrollableHeight = 5000;
    runFrames(1);

    expect(document.body.scrollTop).toBe(800);
    expect(frames.size).toBe(0);
  });

  it('should let go once the user scrolls', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();
    scrollableHeight = 200;
    await pop(() => router.back());

    window.dispatchEvent(new Event('wheel'));
    scrollableHeight = 5000;
    runFrames(1);

    expect(document.body.scrollTop).toBe(200);
    expect(frames.size).toBe(0);
  });

  it('should give up when the content never grows tall enough', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();
    scrollableHeight = 200;
    await pop(() => router.back());

    clock = RESTORE_TIMEOUT_MS;
    runFrames(1);

    expect(frames.size).toBe(0);
    expect(document.body.scrollTop).toBe(200);
  });

  it('should stop a pending restore when another navigation starts', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();
    scrollableHeight = 200;
    await pop(() => router.back());

    await router.push('/other');
    await settleScroll();
    scrollableHeight = 5000;
    runFrames(1);

    expect(document.body.scrollTop).toBe(0);
  });

  it('should keep restoring through a same-page query replace', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();
    scrollableHeight = 200;
    await pop(() => router.back());

    await router.replace({ path: '/list', query: { page: '1' } });
    await settleScroll();
    scrollableHeight = 5000;
    runFrames(1);

    expect(document.body.scrollTop).toBe(800);
  });

  it('should open a newly pushed page at the top', async () => {
    scrollBodyTo(800);
    await router.push('/details');
    await settleScroll();
    await pop(() => router.back());

    await router.push('/other');
    await settleScroll();

    expect(document.body.scrollTop).toBe(0);
  });

  it('should not restore a remembered offset on a replace', async () => {
    scrollBodyTo(800);
    await router.replace('/other');
    await settleScroll();

    expect(document.body.scrollTop).toBe(0);
  });
});
