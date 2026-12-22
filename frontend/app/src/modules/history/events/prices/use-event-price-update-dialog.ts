import type { BigNumber } from '@rotki/common';
import type { OraclePriceEntry } from '@/modules/assets/prices/price-types';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, readonly, type Ref, ref, shallowReadonly, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { parseNumericInput } from '@/modules/core/common/data/bignumbers';
import { logger } from '@/modules/core/common/logging/logging';
import { useNotifications } from '@/modules/core/notifications/use-notifications';
import { type EventPriceUpdateMode, useEventPriceUpdate } from '@/modules/history/events/prices/use-event-price-update';
import { PriceOracle } from '@/modules/settings/types/price-oracle';
import { useSetting } from '@/modules/settings/use-setting';

interface UseEventPriceUpdateDialogReturn {
  /** Closes the dialog without writing anything. */
  close: () => void;
  /** The price already recorded for this asset and moment, when one exists. */
  existingEntry: Readonly<Ref<OraclePriceEntry | undefined>>;
  /** True when the recorded price is one the user set by hand rather than an oracle's. */
  existingIsManual: ComputedRef<boolean>;
  /** True while the existing price is being read. */
  loading: Readonly<Ref<boolean>>;
  /**
   * Why the existing price could not be read.
   *
   * @remarks
   * Saving stays blocked while it is set: without the existing entry a save cannot tell an edit from
   * an addition, and would add a second manual price next to the one it failed to read.
   */
  loadError: Readonly<Ref<unknown>>;
  /** Reads the existing price again after a failed read. */
  retryLoad: () => Promise<void>;
  /** Why the last save failed; cleared when the next save starts. The dialog stays open with the typed price. */
  saveError: Readonly<Ref<unknown>>;
  /** Whether the dialog is showing, derived from the payload it was handed. */
  open: ComputedRef<boolean>;
  /** Whether the new price is written as a manual entry or against the oracle. */
  modelMode: Ref<EventPriceUpdateMode>;
  /** The price as typed, before parsing. */
  modelPrice: Ref<string>;
  /** Validation messages for the price field; empty while it is untouched. */
  priceErrors: ComputedRef<string[]>;
  /** True when the typed price parses and is above zero. */
  priceValid: ComputedRef<boolean>;
  quoteCurrency: ComputedRef<string>;
  /**
   * Writes the price, then closes.
   *
   * @remarks
   * Writes nothing when the price has not actually changed, so re-opening a dialog and pressing
   * save cannot create a duplicate manual entry.
   */
  save: () => Promise<void>;
  /** True while the price is being written. */
  saving: Readonly<Ref<boolean>>;
  /** True when the user gets to choose between overwriting the oracle or adding a manual price. */
  showModeChoice: ComputedRef<boolean>;
}

/**
 * Drives the dialog that sets a historical price for one event's asset.
 *
 * @remarks
 * Reads whatever price is already recorded whenever the payload changes, so the field opens
 * pre-filled and the mode defaults to whichever kind that entry was.
 *
 * @param modelValue - the event being priced; undefined closes the dialog
 * @returns the dialog's bindings; only {@link UseEventPriceUpdateDialogReturn.save} writes
 */
export function useEventPriceUpdateDialog(
  modelValue: Ref<EventPriceUpdatePayload | undefined>,
  options?: { onSaved?: () => void },
): UseEventPriceUpdateDialogReturn {
  const modelPrice = shallowRef<string>('');
  const modelMode = shallowRef<EventPriceUpdateMode>('manual');
  const existingEntry = ref<OraclePriceEntry>();
  const loading = shallowRef<boolean>(false);
  const loadError = shallowRef<unknown>();
  const saving = shallowRef<boolean>(false);
  const saveError = shallowRef<unknown>();

  const { t } = useI18n({ useScope: 'global' });
  const { notifyInfo } = useNotifications();
  const currencySymbol = useSetting('currencySymbol');
  const { fetchExistingEntry, updatePrice } = useEventPriceUpdate();

  const quoteCurrency = computed<string>(() => get(modelValue)?.toAsset ?? get(currencySymbol));
  const open = computed<boolean>(() => get(modelValue) !== undefined);

  function close(): void {
    if (!get(saving))
      set(modelValue, undefined);
  }

  const existingIsManual = computed<boolean>(() => get(existingEntry)?.sourceType === PriceOracle.MANUAL);
  const showModeChoice = computed<boolean>(() => Boolean(get(existingEntry)) && !get(existingIsManual));

  const parsedPrice = computed<BigNumber | undefined>(() => parseNumericInput(get(modelPrice).trim()));

  const priceValid = computed<boolean>(() => get(parsedPrice)?.isGreaterThan(0) ?? false);
  const saveBlocked = computed<boolean>(() => get(loading) || !!get(loadError) || get(saving));

  const priceErrors = computed<string[]>(() => {
    const value = get(modelPrice).trim();
    if (!value || get(priceValid))
      return [];
    return [t('event_asset_price_update.price_error')];
  });

  /** A lookup for a previously closed row may settle after the next price dialog opens. */
  let latestLoad = 0;

  async function load(
    payload: EventPriceUpdatePayload,
    loadOptions?: { preserveSaveError?: boolean },
  ): Promise<void> {
    const request = ++latestLoad;
    set(loading, true);
    set(loadError, undefined);
    if (!loadOptions?.preserveSaveError)
      set(saveError, undefined);
    set(existingEntry, undefined);
    set(modelPrice, '');
    try {
      const entry = await fetchExistingEntry(payload.asset, get(quoteCurrency), payload.timestamp);
      if (request !== latestLoad)
        return;
      set(existingEntry, entry);
      if (entry) {
        set(modelPrice, entry.price.toFixed());
        set(modelMode, payload.preferManual || entry.sourceType === PriceOracle.MANUAL ? 'manual' : 'oracle');
      }
      else {
        set(modelMode, 'manual');
      }
    }
    catch (error: unknown) {
      if (request !== latestLoad)
        return;
      logger.error('Failed to load existing oracle price entry:', error);
      set(loadError, error);
    }
    finally {
      if (request === latestLoad)
        set(loading, false);
    }
  }

  function isUnchanged(entry: OraclePriceEntry | undefined, price: BigNumber, mode: EventPriceUpdateMode): boolean {
    return !!entry && price.isEqualTo(entry.price) && (mode === 'oracle' || entry.sourceType === PriceOracle.MANUAL);
  }

  async function persistPrice(
    payload: EventPriceUpdatePayload,
    entry: OraclePriceEntry | undefined,
    mode: EventPriceUpdateMode,
    price: string,
    toAsset: string,
  ): Promise<boolean> {
    set(saving, true);
    set(saveError, undefined);
    try {
      await updatePrice({
        existingEntry: entry,
        fromAsset: payload.asset,
        mode,
        price,
        timestampMs: payload.timestamp,
        toAsset,
      });
      notifyInfo(
        t('event_asset_price_update.success.title'),
        t('event_asset_price_update.success.description'),
      );
      options?.onSaved?.();
      if (get(modelValue) === payload)
        set(modelValue, undefined);
      return true;
    }
    catch (error: unknown) {
      logger.error('Failed to update event price:', error);
      set(saveError, error);
      return false;
    }
    finally {
      set(saving, false);
    }
  }

  async function save(): Promise<void> {
    const payload = get(modelValue);
    if (!payload || get(saveBlocked))
      return;

    const parsed = get(parsedPrice);
    if (!parsed?.isGreaterThan(0))
      return;

    const entry = get(existingEntry);
    const selectedMode = get(modelMode);
    if (isUnchanged(entry, parsed, selectedMode)) {
      close();
      return;
    }

    const savedCurrency = get(quoteCurrency);
    const saved = await persistPrice(payload, entry, selectedMode, get(modelPrice).trim(), savedCurrency);
    if (!saved && get(modelValue) === payload && get(quoteCurrency) !== savedCurrency)
      await load(payload, { preserveSaveError: true });
  }

  async function retryLoad(): Promise<void> {
    const payload = get(modelValue);
    if (payload)
      await load(payload);
  }

  watch([modelValue, quoteCurrency], ([payload], [previousPayload]) => {
    if (payload) {
      if (payload === previousPayload && get(saving))
        return;
      startPromise(load(payload));
    }
    else {
      latestLoad++;
    }
  }, { immediate: true });

  return {
    close,
    existingEntry: shallowReadonly(existingEntry),
    existingIsManual,
    loadError: shallowReadonly(loadError),
    loading: readonly(loading),
    modelMode,
    modelPrice,
    open,
    priceErrors,
    priceValid,
    quoteCurrency,
    retryLoad,
    save,
    saveError: shallowReadonly(saveError),
    saving: readonly(saving),
    showModeChoice,
  };
}
