import { get, set } from '@vueuse/shared';
import { type ComponentPublicInstance, onScopeDispose, readonly, type Ref, shallowRef, watch } from 'vue';

type RowRef = (element: Element | ComponentPublicInstance | null) => void;

interface UseRowWindowReturn {
  /** The rows scrolled far enough away to stand in for with a placeholder. */
  far: Readonly<Ref<ReadonlySet<string>>>;
  /** A stable template ref for the row, or its placeholder, with this key. */
  rowRef: (key: string) => RowRef;
  /** The height the row had when it was last on the page, which its placeholder keeps. */
  heightOf: (key: string) => number | undefined;
  /** Mounts every row again, for when the list itself changes. */
  reset: () => void;
}

function toElement(target: Element | ComponentPublicInstance | null): Element | undefined {
  if (!target)
    return undefined;
  if (target instanceof Element)
    return target;
  return target.$el instanceof Element ? target.$el : undefined;
}

/**
 * Unmounts the rows of a scrolling list once they are far outside its viewport, leaving a placeholder
 * of the height each row rendered at, and mounts them again as they come back near.
 *
 * @remarks
 * A batched list only ever grows, so a long one scrolled to the end keeps every row in the page. The
 * rows here vary in height with their content and wrap with the width, which rules out a virtual list
 * that needs heights up front; a row that has rendered once has a measured height instead, so the
 * scroll position holds. A row holding focus stays mounted, so keyboard users never lose their place.
 * The rows must not use `content-visibility: auto`, whose stand-in size would be recorded in place
 * of the height a row really renders at.
 *
 * @param root - the scrolling element the rows sit in
 * @param margin - how far outside the viewport a row stays mounted
 */
export function useRowWindow(root: Readonly<Ref<HTMLElement | null | undefined>>, margin: string): UseRowWindowReturn {
  const far = shallowRef<ReadonlySet<string>>(new Set());
  const heights = new Map<string, number>();
  const elements = new Map<string, Element>();
  const keys = new WeakMap<Element, string>();
  const refs = new Map<string, RowRef>();

  let observer: IntersectionObserver | undefined;

  function onEntries(entries: IntersectionObserverEntry[]): void {
    const next = new Set(get(far));
    for (const entry of entries) {
      const key = keys.get(entry.target);
      // An entry queued for an element the row has since swapped out says nothing about the row now.
      if (key === undefined || elements.get(key) !== entry.target)
        continue;
      if (entry.isIntersecting) {
        next.delete(key);
      }
      else if (!entry.target.contains(entry.target.ownerDocument.activeElement)) {
        if (!next.has(key))
          heights.set(key, entry.boundingClientRect.height);
        next.add(key);
      }
    }
    const current = get(far);
    if (next.size !== current.size || [...next].some(key => !current.has(key)))
      set(far, next);
  }

  function track(key: string, target: Element | ComponentPublicInstance | null): void {
    const element = toElement(target);
    const previous = elements.get(key);
    if (previous === element)
      return;
    if (previous) {
      observer?.unobserve(previous);
      elements.delete(key);
    }
    if (element) {
      elements.set(key, element);
      keys.set(element, key);
      observer?.observe(element);
    }
  }

  function rowRef(key: string): RowRef {
    let ref = refs.get(key);
    if (!ref) {
      ref = (target): void => track(key, target);
      refs.set(key, ref);
    }
    return ref;
  }

  function reset(): void {
    set(far, new Set());
  }

  watch(root, (element) => {
    observer?.disconnect();
    observer = undefined;
    if (!element)
      return;
    observer = new IntersectionObserver(onEntries, { root: element, rootMargin: margin });
    for (const tracked of elements.values())
      observer.observe(tracked);
  }, { immediate: true, flush: 'post' });

  onScopeDispose(() => observer?.disconnect());

  return {
    far: readonly(far),
    heightOf: key => heights.get(key),
    reset,
    rowRef,
  };
}
