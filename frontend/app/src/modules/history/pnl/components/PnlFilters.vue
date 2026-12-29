<script setup lang="ts">
import type { FieldDef } from '@/modules/core/table/pill/core/types';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { isEqual, omit } from 'es-toolkit';
import { computed, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { usePillBarLabels } from '@/modules/core/table/pill/composables/use-pill-bar-labels';
import PillFilterBar from '@/modules/core/table/pill/PillFilterBar.vue';
import { type Filters, HistoryEventFilterKeys } from '@/modules/history/events/history-event-filter-keys';
import { useHistoryEventFields } from '@/modules/history/events/use-history-event-fields';
import { PnlEventFilters, pnlFilterQuery, readPnlFilters } from '@/modules/history/pnl/pnl-filters';
import { useHistoryDataFetching } from '@/modules/history/use-history-data-fetching';

const route = useRoute();
const router = useRouter();
const modelFilters = ref<Filters>({});
const params = ref<Record<string, string | string[] | boolean>>({});
const labels = usePillBarLabels();
const { fetchAssociatedLocations, fetchLocationLabels } = useHistoryDataFetching();
const historyFields = useHistoryEventFields({ modelFilters, restrictions: { period: {} } });

/** Keep conflicting pills from a restored URL editable while the API reports the conflict. */
const fields = computed<FieldDef[]>(() => {
  const active = PnlEventFilters.parse(get(modelFilters));
  const hasValidator = !!active.validatorIndices?.length;
  const hasTransaction = !!active.addresses?.length || !!active.txRefs?.length || active.counterparties?.some(value => value !== 'eth2');

  return get(historyFields).filter((field) => {
    if (field.binding.kind === 'param')
      return field.binding.paramKey === 'locationLabels';
    if (field.key in active)
      return true;
    if (field.key === HistoryEventFilterKeys.VALIDATOR_INDICES)
      return !hasTransaction;
    if (field.key === HistoryEventFilterKeys.ADDRESSES || field.key === HistoryEventFilterKeys.TX_HASHES)
      return !hasValidator;
    return true;
  }).map(field => hasValidator && field.key === HistoryEventFilterKeys.PROTOCOL
    ? { ...field, suggest: (): string[] => ['eth2'] }
    : field);
});

/** Rebuilding the available fields makes the pill bar re-emit its current matches. */
function updateMatches(matches: Filters): void {
  if (!isEqual(matches, get(modelFilters)))
    set(modelFilters, matches);
}

function updateQuery(): void {
  const query = omit(route.query, [...Object.keys(PnlEventFilters.shape), 'exactLocationLabels']);
  const events = PnlEventFilters.parse({ ...get(modelFilters), ...get(params) });
  if (isEqual(events, readPnlFilters(route.query)))
    return;
  startPromise(router.replace({ query: { ...query, ...pnlFilterQuery(events) } }));
}

watch(() => route.query, (query) => {
  const { locationLabels, ...matches } = readPnlFilters(query);
  set(modelFilters, matches);
  set(params, locationLabels ? { locationLabels } : {});
}, { immediate: true });

watch([modelFilters, params], updateQuery);

onMounted(() => {
  startPromise(fetchAssociatedLocations());
  startPromise(fetchLocationLabels());
});
</script>

<template>
  <PillFilterBar
    v-model:params="params"
    :matches="modelFilters"
    :fields="fields"
    :labels="labels"
    data-testid="pnl-filters"
    @update:matches="updateMatches($event)"
  />
</template>
