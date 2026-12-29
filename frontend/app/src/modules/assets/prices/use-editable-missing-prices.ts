import type { BigNumber } from '@rotki/common';
import type { EditableMissingPrice, MissingPrice } from '@/modules/assets/prices/missing-price';
import type { HistoricalPrice, HistoricalPriceDeletePayload, HistoricalPriceFormPayload } from '@/modules/assets/prices/price-types';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, ref, shallowRef, toValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { useHistoricPriceActions } from '@/modules/assets/prices/use-historic-price-actions';
import { useHistoricPriceCache } from '@/modules/assets/prices/use-historic-price-cache';
import { usePriceTaskManager } from '@/modules/assets/prices/use-price-task-manager';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { PriceOracle } from '@/modules/settings/types/price-oracle';

interface UseEditableMissingPricesOptions {
  /** The daily prices the dialog could not resolve. */
  items: MaybeRefOrGetter<MissingPrice[]>;
  /** Called after a price is saved for a row, for bookkeeping the caller owns. Not called when nothing was saved or the save failed. */
  onPriceUpdated?: (item: EditableMissingPrice) => void;
  /** Called after a row's saved price is deleted, so the caller can undo what it did on save. */
  onPriceDeleted?: (item: EditableMissingPrice) => void;
}

interface UseEditableMissingPricesReturn {
  /** Forgets the failure shown on a row, once the user starts correcting it. */
  clearError: (item: MissingPrice) => void;
  /** Validation and lookup failures, keyed by timestamp. */
  errorMessages: Readonly<Ref<Record<string, string>>>;
  /** The rows, each carrying whatever price is already known for it. */
  formattedItems: ComputedRef<EditableMissingPrice[]>;
  /** Re-reads the manually saved prices. */
  getHistoricalPrices: () => Promise<void>;
  /** Whether an oracle lookup is in flight. */
  refreshing: Readonly<Ref<boolean>>;
  /**
   * Retries a missing price with the configured oracles.
   *
   * @remarks
   * A rate of zero counts as not found, and is reported on the row rather than saved.
   */
  refreshHistoricalPrice: (item: EditableMissingPrice) => Promise<void>;
  /**
   * Writes a row's price: adds, edits, or deletes the manual price to match what was typed.
   *
   * @remarks
   * A row showing a rate fetched from an oracle is left alone; that price was never the user's to
   * save. An empty price on a saved row deletes it.
   */
  updatePrice: (item: EditableMissingPrice) => Promise<void>;
}

/**
 * Edits missing daily prices for a single asset pair.
 *
 * @returns the rows and the two things a user can do to one
 */
export function useEditableMissingPrices(options: UseEditableMissingPricesOptions): UseEditableMissingPricesReturn {
  const { items, onPriceDeleted, onPriceUpdated } = options;

  const { t } = useI18n({ useScope: 'global' });

  const prices = ref<HistoricalPrice[]>([]);
  const errorMessages = ref<Record<string, string>>({});
  const refreshedHistoricalPrices = ref<Record<string, BigNumber>>({});
  const refreshing = shallowRef<boolean>(false);

  const { resetHistoricalPricesData } = useHistoricPriceCache();
  const { addHistoricalPrice, deleteHistoricalPrice, editHistoricalPrice, fetchHistoricalPrices } = useHistoricPriceActions();
  const { getHistoricPrice } = usePriceTaskManager();

  const formattedItems = computed<EditableMissingPrice[]>(() =>
    toValue(items).map((item) => {
      const savedPrice = findSavedPrice(item);
      const refreshedHistoricalPrice = get(refreshedHistoricalPrices)[item.time];

      const useRefreshedHistoricalPrice = !savedPrice && !!refreshedHistoricalPrice;

      const price = (useRefreshedHistoricalPrice ? refreshedHistoricalPrice : savedPrice)?.toFixed() ?? '';

      return {
        ...item,
        price,
        saved: !!savedPrice,
        useRefreshedHistoricalPrice,
      };
    }),
  );

  function findSavedPrice(item: MissingPrice): BigNumber | undefined {
    return get(prices).find(
      price => price.fromAsset === item.fromAsset && price.toAsset === item.toAsset && price.timestamp === item.time,
    )?.price;
  }

  async function getHistoricalPrices(): Promise<void> {
    set(prices, await fetchHistoricalPrices());
  }

  function reportOn(item: MissingPrice, message: string): void {
    set(errorMessages, {
      ...get(errorMessages),
      [item.time]: message,
    });
  }

  function clearError(item: MissingPrice): void {
    const { [item.time]: cleared, ...rest } = get(errorMessages);
    if (cleared !== undefined)
      set(errorMessages, rest);
  }

  /** Saves, edits or deletes the row's price, and says which of the two it did, if any. */
  async function writePrice(item: EditableMissingPrice, payload: HistoricalPriceDeletePayload): Promise<'saved' | 'deleted' | undefined> {
    if (item.price) {
      const formPayload: HistoricalPriceFormPayload = {
        ...payload,
        price: item.price,
      };

      const saved = await (item.saved ? editHistoricalPrice(formPayload) : addHistoricalPrice(formPayload));
      if (!saved) {
        reportOn(item, item.saved ? t('price_management.edit.error.title') : t('price_management.add.error.title'));
        return undefined;
      }
      return 'saved';
    }
    if (!item.saved)
      return undefined;
    if (await deleteHistoricalPrice(payload))
      return 'deleted';

    reportOn(item, t('price_table.delete.failure.title'));
    return undefined;
  }

  function hasPriceChange(item: EditableMissingPrice): boolean {
    if (item.useRefreshedHistoricalPrice)
      return false;
    if (!item.price)
      return item.saved;
    return !findSavedPrice(item)?.eq(item.price);
  }

  async function updatePrice(row: EditableMissingPrice): Promise<void> {
    if (!hasPriceChange(row))
      return;

    const item = { ...row };
    const payload: HistoricalPriceDeletePayload = {
      fromAsset: item.fromAsset,
      sourceType: PriceOracle.MANUAL,
      timestamp: item.time,
      toAsset: item.toAsset,
    };

    let written: 'saved' | 'deleted' | undefined;
    try {
      written = await writePrice(item, payload);
    }
    catch (error: unknown) {
      let errorMessage = getErrorMessage(error);
      if (error instanceof ApiValidationError) {
        const errors = error.getValidationErrors({ price: '' });
        errorMessage = typeof errors === 'string' ? error.message : errors.price[0];
      }

      reportOn(item, errorMessage);
    }

    resetHistoricalPricesData([payload]);
    if (written === 'saved')
      onPriceUpdated?.(item);
    else if (written === 'deleted')
      onPriceDeleted?.(item);

    await getHistoricalPrices();
  }

  async function refreshHistoricalPrice(item: EditableMissingPrice): Promise<void> {
    set(refreshing, true);
    const rateFromHistoricPrice = await getHistoricPrice({
      fromAsset: item.fromAsset,
      timestamp: item.time,
      toAsset: item.toAsset,
    });

    if (rateFromHistoricPrice?.gt(0)) {
      set(refreshedHistoricalPrices, {
        ...get(refreshedHistoricalPrices),
        [item.time]: rateFromHistoricPrice,
      });
    }
    else {
      reportOn(item, t('price_form.price_not_found'));
    }
    set(refreshing, false);
  }

  return {
    clearError,
    errorMessages: readonly(errorMessages),
    formattedItems,
    getHistoricalPrices,
    refreshHistoricalPrice,
    refreshing: readonly(refreshing),
    updatePrice,
  };
}
