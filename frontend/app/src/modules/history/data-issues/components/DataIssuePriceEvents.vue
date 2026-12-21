<script setup lang="ts">
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { HistoryEvent } from '@/modules/history/events/schemas';
import { RuiButton, RuiProgress } from '@rotki/ui-library';
import { set } from '@vueuse/shared';
import { computed, onMounted, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRouter } from 'vue-router';
import ValueDisplay from '@/modules/assets/amount-display/components/ValueDisplay.vue';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { fromRequest, isRequestFailure, type RequestFailure } from '@/modules/core/api/request-result';
import { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import { OverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { IssueKind } from '@/modules/history/data-issues/constants';
import { useHistoryEventMappings } from '@/modules/history/events/mapping/use-history-event-mappings';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

const { impact, sourceId } = defineProps<{
  impact: NonNullable<DataIssue['missingPriceImpact']>;
  sourceId: number | null;
}>();

const emit = defineEmits<{ navigate: [] }>();

const { t } = useI18n({ useScope: 'global' });
const router = useRouter();
const events = shallowRef<HistoryEvent[]>([]);
const failure = shallowRef<RequestFailure>();
const loaded = shallowRef<boolean>(false);
const loading = shallowRef<boolean>(false);
const { fetchHistoryEvents } = useHistoryEventsApi();
const { getHistoryEventTypeName } = useHistoryEventMappings();

/** The drawer already displays and links to the original event, which can also fund other lots. */
const dependentCount = computed<number>(() => impact.affectedEventsCount - Number(impact.direct));

async function load(): Promise<void> {
  const dependentIds = new Set(impact.affectedEventIds);
  if (impact.direct && sourceId !== null)
    dependentIds.delete(sourceId);
  if (dependentIds.size === 0)
    return;

  set(failure, undefined);
  set(loaded, false);
  set(loading, true);
  const result = await fromRequest(() => fetchHistoryEvents({
    aggregateByGroupIds: false,
    identifiers: Array.from(dependentIds, String),
    limit: -1,
    offset: 0,
  }));
  set(loading, false);
  if (result.ok) {
    const matches = result.value.entries.flat()
      .map(row => row.entry)
      .filter(event => dependentIds.has(event.identifier));
    set(events, matches);
    set(loaded, true);
  }
  else if (isRequestFailure(result.error)) {
    set(failure, result.error);
  }
}

async function openEvent(event: HistoryEvent): Promise<void> {
  emit('navigate');
  await router.push({
    name: '/history/events/',
    query: {
      highlightedIssueKind: IssueKind.MISSING_PRICE,
      highlightedNegativeBalanceEvent: String(event.identifier),
      overlay: OverlayMode.COST_BASIS,
      targetGroupIdentifier: event.groupIdentifier,
    },
  });
}

onMounted(load);
</script>

<template>
  <section
    class="flex flex-col gap-2 text-body-2"
    data-testid="data-issue-price-events"
  >
    <h3 class="font-medium">
      {{ t('data_issues.headers.impact') }}
    </h3>
    <span v-if="impact.direct">{{ t('data_issues.price_impact.excluded') }}</span>
    <template v-if="dependentCount > 0">
      <span>{{ t('data_issues.price_impact.dependents', { count: dependentCount }, dependentCount) }}</span>
      <RuiProgress
        v-if="loading"
        variant="indeterminate"
        color="primary"
      />
      <FailureStrip
        v-else-if="failure"
        :failure="failure"
        :title="t('data_issues.price_impact.load_error')"
        @retry="load()"
      />
      <div v-else-if="loaded">
        <div
          v-if="events.length < dependentCount"
          class="text-rui-text-secondary"
        >
          {{ t('data_issues.price_impact.partial', { shown: events.length, total: dependentCount }) }}
        </div>
        <ul class="max-h-64 overflow-y-auto divide-y divide-rui-divider">
          <li
            v-for="event in events"
            :key="event.identifier"
            class="flex flex-wrap gap-2 items-center justify-between py-2"
          >
            <div class="flex flex-col gap-1">
              <div class="flex flex-wrap items-center gap-1">
                {{ getHistoryEventTypeName(event.eventType) }}
                <ValueDisplay :value="event.amount" />
                <AssetDetails
                  :asset="event.asset"
                  :display="{ dense: true }"
                />
              </div>
              <DateDisplay
                :timestamp="event.timestamp"
                milliseconds
                class="text-caption text-rui-text-secondary"
              />
            </div>
            <RuiButton
              size="sm"
              variant="text"
              color="primary"
              data-testid="data-issue-open-dependent"
              @click="openEvent(event)"
            >
              {{ t('data_issues.detail.open_event', { id: event.identifier }) }}
            </RuiButton>
          </li>
        </ul>
      </div>
      <div v-else>
        <RuiButton
          size="sm"
          variant="text"
          color="primary"
          data-testid="data-issue-retry-dependents"
          @click="load()"
        >
          {{ t('common.actions.retry') }}
        </RuiButton>
      </div>
    </template>
  </section>
</template>
