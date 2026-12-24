<script setup lang="ts">
import type { ReconciliationAccount } from '@/modules/history/reconciliation/schemas';
import { type Blockchain, consistOfNumbers, isValidAddress } from '@rotki/common';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAddressNameResolution } from '@/modules/accounts/address-book/use-address-name-resolution';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { isBlockchain } from '@/modules/core/common/chains';
import { truncateAddress } from '@/modules/core/common/display/truncate';
import { useLocations } from '@/modules/core/common/use-locations';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import ReconciliationAccountIdentity from '@/modules/history/reconciliation/components/ReconciliationAccountIdentity.vue';
import { ACCOUNT_SUMMARY_LABEL } from '@/modules/history/reconciliation/messages';
import { type AccountSummary, accountSummaryFor, type ReconciliationView } from '@/modules/history/reconciliation/use-reconciliation-rows';
import { useScramble } from '@/modules/settings/use-scramble';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

const { account, view, isOpen, loading = false, error, colspan } = defineProps<{
  account: ReconciliationAccount;
  view: ReconciliationView;
  isOpen: boolean;
  loading?: boolean;
  /** What the account's last fetch threw; the strip words it and decides on a retry. */
  error?: unknown;
  colspan: number;
}>();

const emit = defineEmits<{
  retry: [];
  toggle: [];
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const { getAddressName } = useAddressNameResolution();
const { useLocationData } = useLocations();
const { scrambleAddress, scrambleData, scrambleIdentifier } = useScramble();
const { matchChain } = useSupportedChains();
const locationData = useLocationData(() => account.location);

const chain = computed<Blockchain | undefined>(() => (
  isBlockchain(account.location) ? account.location : matchChain(account.location)
));
const locationName = computed<string>(() => get(locationData)?.name ?? account.location);
const summary = computed<AccountSummary>(() => accountSummaryFor(account, view));

function formatAddressLabel(label: string, resolvedChain?: Blockchain): string {
  if (!get(scrambleData) && resolvedChain) {
    const alias = getAddressName(label, resolvedChain);
    if (alias)
      return alias;
  }

  const displayAddress = consistOfNumbers(label)
    ? scrambleIdentifier(label)
    : scrambleAddress(label);
  return truncateAddress(displayAddress, 4);
}

/** Privacy-respecting account label matching `ReconciliationAccountIdentity` and `HashLink`. */
const accountLabel = computed<string>(() => {
  const label = account.locationLabel;
  const fallbackLabel = account.isExchange
    ? t('data_issues.reconciliation.no_exchange_label')
    : t('data_issues.reconciliation.no_account_label');
  if (!label)
    return fallbackLabel;

  const resolvedChain = get(chain);
  const isAddressLike = !account.isExchange && (resolvedChain !== undefined || isValidAddress(label));
  if (!isAddressLike)
    return get(scrambleData) ? fallbackLabel : label;

  return formatAddressLabel(label, resolvedChain);
});

const toggleLabel = computed<string>(() => t('data_issues.reconciliation.action.toggle_account', {
  account: get(accountLabel),
  network: get(locationName),
}));

/** Red for a mismatch, amber for stopped processing only, matching the headline and the bar. */
const attentionDotClass = computed<string | undefined>(() => {
  if (account.counts.mismatch > 0)
    return 'bg-rui-error';
  return account.counts.blocked > 0 ? 'bg-rui-warning' : undefined;
});

/**
 * The account's one-line counts, oldest idea first: what needs work, then what matches and what
 * cannot be checked. Zero groups are omitted, so a clean account says only that it matches.
 */
const summaryParts = computed<string[]>(() => {
  const { blocked, hidden, mismatch, reconciled } = get(summary);
  const counts: { count: number; key: keyof typeof ACCOUNT_SUMMARY_LABEL }[] = view === 'attention'
    ? [
        { count: mismatch, key: 'mismatch' },
        { count: blocked, key: 'blocked' },
        { count: hidden, key: 'hidden' },
      ]
    : [
        { count: mismatch, key: 'mismatch' },
        { count: blocked, key: 'blocked' },
        { count: reconciled, key: 'reconciled' },
        { count: account.counts.pending, key: 'not_checked' },
        { count: account.counts.notCompared, key: 'unsupported' },
      ];

  return counts
    .filter(({ count }) => count > 0)
    .map(({ count, key }) => t(ACCOUNT_SUMMARY_LABEL[key], { count: formatCount(count) }, count));
});
</script>

<template>
  <td
    :colspan="colspan"
    class="py-1.5 px-2 bg-white dark:bg-rui-grey-900"
    data-testid="reconciliation-account-row"
  >
    <div class="flex items-start gap-2">
      <RuiButton
        icon
        variant="text"
        size="sm"
        class="shrink-0"
        :aria-expanded="isOpen"
        :aria-label="toggleLabel"
        data-testid="reconciliation-account-toggle"
        @click="emit('toggle')"
      >
        <RuiIcon
          :name="isOpen ? 'lu-chevron-down' : 'lu-chevron-right'"
          aria-hidden="true"
        />
      </RuiButton>
      <span class="flex w-2 h-7 shrink-0 items-center">
        <span
          v-if="attentionDotClass"
          class="size-2 rounded-full"
          :class="attentionDotClass"
          data-testid="reconciliation-account-attention"
        />
      </span>
      <div class="flex flex-col min-w-0 grow">
        <div class="flex flex-wrap items-center gap-x-2 min-h-7 text-sm">
          <ReconciliationAccountIdentity
            :is-exchange="account.isExchange"
            :location="account.location"
            :location-label="account.locationLabel"
          />
        </div>

        <div class="flex flex-wrap items-center gap-2 text-xs leading-5 text-rui-text-secondary">
          <template v-if="loading">
            <RuiIcon
              name="lu-loader-circle"
              size="14"
              class="animate-spin"
            />
            <span>{{ t('data_issues.reconciliation.loading_balances') }}</span>
          </template>
          <FailureStrip
            v-else-if="error !== undefined"
            class="grow"
            :title="t('data_issues.reconciliation.failure.account')"
            :failure="error"
            data-testid="reconciliation-account-failure"
            @retry="emit('retry')"
          />
          <span
            v-else
            data-testid="reconciliation-account-summary"
          >
            {{ summaryParts.join(' · ') }}
          </span>
        </div>
      </div>
    </div>
  </td>
</template>
