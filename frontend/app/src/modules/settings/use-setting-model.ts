import type { ActionStatus } from '@/modules/core/common/action';
import { startPromise } from '@shared/utils';
import { tryOnScopeDispose, until } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { isEqual } from 'es-toolkit';
import { readonly, type Ref, shallowRef, watch } from 'vue';
import { useDebounceFn } from '@/modules/core/common/async/scoped-timers';
import { onPendingWrite } from '@/modules/core/session/session-lifecycle';
import { useSettingsWriter, type WritableSettingKey } from '@/modules/settings/settings-writer';
import { type SettingValue, useSetting } from '@/modules/settings/use-setting';

/** Numbers each debounced model's pending-write registration, so two models never share one. */
let modelSequence = 0;

interface UseSettingModelOptions {
  /** Debounce persistence by this many ms (e.g. text inputs). Omit or 0 to persist immediately. */
  readonly debounce?: number;
}

interface UseSettingModelReturn<K extends WritableSettingKey> {
  /** Local writable draft. Binds to an input; assigning it persists through the writer. */
  readonly model: Ref<SettingValue<K>>;
  readonly pending: Readonly<Ref<boolean>>;
  readonly error: Readonly<Ref<string>>;
  readonly success: Readonly<Ref<boolean>>;
  /** Wait for any active write, save the latest draft now and report whether it succeeded. */
  readonly flush: () => Promise<boolean>;
}

/**
 * Form-facing write model for a single setting. Returns a local draft ref that the input binds to;
 * changing it persists through `useSettingsWriter` (debounced when configured) and reports
 * `{ pending, error, success }`. The draft stays in sync when the persisted value changes elsewhere.
 * Keeps the reactive setter side-effect-free: the input only mutates the local draft, and all network
 * I/O runs in the watcher via the writer.
 *
 * A debounced draft is also written before a logout ends the session, so a change made just before
 * logging out is not lost to a write the ended session would refuse.
 */
export function useSettingModel<K extends WritableSettingKey>(
  key: K,
  options: UseSettingModelOptions = {},
): UseSettingModelReturn<K> {
  const { debounce = 0 } = options;
  const { write } = useSettingsWriter();
  const source = useSetting(key);

  // eslint-disable-next-line @typescript-eslint/consistent-type-assertions -- shallowRef's value type mirrors the source value type; the draft is replaced wholesale, never deep-mutated
  const model = shallowRef(get(source)) as Ref<SettingValue<K>>;
  const pending = shallowRef<boolean>(false);
  const error = shallowRef<string>('');
  const success = shallowRef<boolean>(false);

  /** A save echoed through the store must not overwrite edits made while it was in flight. */
  let submitted: SettingValue<K>;
  watch(source, (value) => {
    if (!isEqual(value, get(model)) && !(get(pending) && isEqual(value, submitted)))
      set(model, value);
  });

  /**
   * Writes the draft, if it still differs from what is stored.
   *
   * @remarks
   * The draft is read at fire time, not when the write was scheduled: a debounced fire can arrive
   * after the draft moved again, and in particular after it was reverted to the persisted value, in
   * which case there is nothing to write.
   *
   * A rejected write puts the draft back, so the UI stops showing a value the backend refused, but
   * only when nothing changed it again while the write was in flight.
   */
  const persist = async (): Promise<void> => {
    const value = get(model);
    if (isEqual(value, get(source)))
      return;
    submitted = value;
    set(pending, true);
    set(error, '');
    set(success, false);
    const result: ActionStatus = await write(key, value);
    set(pending, false);
    if (result.success) {
      set(success, true);
    }
    else {
      if (isEqual(get(model), value))
        set(model, get(source));
      set(error, result.message ?? '');
    }
  };

  const debounced = debounce > 0 ? useDebounceFn(persist, debounce) : undefined;
  const schedule = debounced ?? persist;

  if (debounce > 0)
    tryOnScopeDispose(onPendingWrite(`setting-model-${++modelSequence}`, persist));

  watch(model, (value) => {
    if (isEqual(value, get(source)))
      return;
    startPromise(schedule());
  });

  const flush = async (): Promise<boolean> => {
    debounced?.cancel();
    if (!get(pending) && isEqual(get(model), get(source)))
      return true;

    if (get(pending))
      await until(pending).toBe(false);
    await persist();
    return get(success);
  };

  return {
    error: readonly(error),
    flush,
    model,
    pending: readonly(pending),
    success: readonly(success),
  };
}
