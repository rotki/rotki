import type { ActionDataEntry } from '@/modules/core/common/action';
import { isValidEthAddress, NotificationKind, Severity, toHumanReadable } from '@rotki/common';
import { startPromise } from '@shared/utils';
import { createSharedComposable, useArrayMap } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, onBeforeMount, ref, toValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { getPublicProtocolImagePath } from '@/modules/core/common/file/file';
import { getErrorMessage, useNotifications } from '@/modules/core/notifications/use-notifications';
import { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';

interface Counterparty {
  image: string;
  label: string;
}

/**
 * Protocols the backend gives balance buckets that are not counterparties of any event.
 *
 * @remarks
 * They only resolve a name and an image. They stay out of `counterparties`, so no form or filter
 * offers them as something an event could have.
 */
const BUCKET_PROTOCOLS: readonly ActionDataEntry[] = [
  { identifier: 'bucket_hypercore', image: 'hyperliquid.svg', label: 'HyperCore' },
];

export const useHistoryEventCounterpartyMappings = createSharedComposable(() => {
  const { getHistoryEventCounterpartiesData } = useHistoryEventsApi();

  const dataEntries = ref<ActionDataEntry[]>([]);

  const { notify } = useNotifications();
  const { t } = useI18n({ useScope: 'global' });

  const fetchCounterparties = async (): Promise<void> => {
    try {
      set(dataEntries, await getHistoryEventCounterpartiesData());
    }
    catch (error: unknown) {
      notify({
        action: [
          {
            action: async (): Promise<void> => fetchCounterparties(),
            icon: 'lu-refresh-ccw',
            label: t('actions.fetch_counterparties.actions.fetch_again'),
          },
        ],
        message: t('actions.fetch_counterparties.error.description', {
          message: getErrorMessage(error),
        }),
        kind: NotificationKind.FAILURE,
        severity: Severity.ERROR,
        title: t('actions.fetch_counterparties.error.title'),
      });
    }
  };

  function getBaseCounterpartyData(counterparty: string, isDark?: boolean): Counterparty | undefined {
    const excludedCounterparty = ['gas'];
    if (excludedCounterparty.includes(counterparty))
      return undefined;

    if (counterparty && !isValidEthAddress(counterparty)) {
      const data = [...get(dataEntries), ...BUCKET_PROTOCOLS].find(({ identifier, matcher }: ActionDataEntry) => matcher
        ? matcher(counterparty)
        : identifier.toLowerCase() === counterparty.toLowerCase());

      if (data) {
        const imageFile = data.darkmodeImage && isDark ? data.darkmodeImage : data.image;
        if (imageFile) {
          return {
            image: getPublicProtocolImagePath(imageFile),
            label: data.label || toHumanReadable(counterparty, 'capitalize'),
          };
        }
      }
    }
    return undefined;
  }

  const getEventCounterpartyData = (
    counterparty: MaybeRefOrGetter<string | undefined>,
  ): ComputedRef<ActionDataEntry | undefined> => computed(() => {
    const counterpartyVal = toValue(counterparty);
    const excludedCounterparty = ['gas'];

    if (counterpartyVal && excludedCounterparty.includes(counterpartyVal))
      return undefined;

    if (counterpartyVal && !isValidEthAddress(counterpartyVal)) {
      const data = get(dataEntries).find(({ identifier, matcher }: ActionDataEntry) => {
        if (matcher)
          return matcher(counterpartyVal);

        return identifier.toLowerCase() === counterpartyVal.toLowerCase();
      });

      if (data) {
        return {
          ...data,
          label: data.label || toHumanReadable(counterpartyVal, 'capitalize'),
        };
      }

      return {
        color: 'error',
        icon: 'lu-circle-question-mark',
        identifier: '',
        label: counterpartyVal,
      };
    }

    return undefined;
  });

  const counterparties = useArrayMap(
    dataEntries,
    ({ identifier }) => identifier,
  );

  const getCounterpartyData = (counterparty: MaybeRefOrGetter<string>): ComputedRef<ActionDataEntry> => computed(() => {
    const counterpartyVal = toValue(counterparty);
    const data = [...get(dataEntries), ...BUCKET_PROTOCOLS].find(item => item.identifier === counterpartyVal);

    if (data)
      return data;

    return {
      color: 'error',
      icon: 'lu-circle-question-mark',
      identifier: counterpartyVal,
      label: counterpartyVal,
    };
  });

  onBeforeMount(() => {
    startPromise(fetchCounterparties());
  });

  return {
    counterparties,
    fetchCounterparties,
    getBaseCounterpartyData,
    getCounterpartyData,
    getEventCounterpartyData,
  };
});
