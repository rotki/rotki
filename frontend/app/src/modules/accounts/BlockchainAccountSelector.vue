<script setup lang="ts">
import type { AddressAccount, BlockchainAccount } from '@/modules/accounts/blockchain-accounts';
import type { ForwardedProps } from '@/modules/core/common/forwarded-props';
import { type Account, Blockchain } from '@rotki/common';
import { type FormDetails, RuiAutoComplete } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { omit } from 'es-toolkit';
import { storeToRefs } from 'pinia';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { matchesAccountQuery, selectableAccounts } from '@/modules/accounts/account-selection';
import { getAccountAddress, getAccountId, isAddressAccount } from '@/modules/accounts/account-utils';
import { useAddressNameResolution } from '@/modules/accounts/address-book/use-address-name-resolution';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { getNonRootAttrs, getRootAttrs } from '@/modules/core/common/helpers/attrs';
import AccountDisplay from '@/modules/shell/components/display/AccountDisplay.vue';
import TagDisplay from '@/modules/tags/TagDisplay.vue';

interface Props {
  source?: AccountSelectorSource;
  field?: AccountSelectorField;
  loading?: boolean;
  hideChainIcon?: boolean;
}

type AccountWithExtra = AddressAccount & { key: string };

/** Which accounts the selector offers. These are consumed together by `selectableAccounts`. */
interface AccountSelectorSource {
  chains?: string[];
  usableAddresses?: string[];
  multichain?: boolean;
  unique?: boolean;
  hideOnEmptyUsable?: boolean;
}

/** How the wrapped field presents and validates. Passed through to RuiAutoComplete. */
interface AccountSelectorField {
  label?: string;
  hint?: string;
  errorMessages?: string[];
  required?: boolean;
  showDetails?: boolean;
  noDataText?: string;
  dense?: boolean;
}

defineOptions({
  inheritAttrs: false,
});

const modelValue = defineModel<AddressAccount[]>({ required: true });

const {
  field,
  hideChainIcon = false,
  loading = false,
  source,
} = defineProps<Props & /* @vue-ignore */ ForwardedProps<typeof RuiAutoComplete, Props>>();

/**
 * The rendered height of an option: the 24px account line, its `py-1`, and the list button's
 * `py-2`. The menu's virtual list reserves this much per row, so a smaller value cuts the last
 * option off behind a scrollbar.
 */
const OPTION_HEIGHT = 48;

const { t } = useI18n({ useScope: 'global' });

const { accounts: accountsPerChain } = storeToRefs(useBlockchainAccountsStore());
const { getAddressName } = useAddressNameResolution();

const chains = computed<string[]>(() => source?.chains ?? []);

const usableAddresses = computed<string[]>(() => source?.usableAddresses ?? []);

const hideOnEmptyUsable = computed<boolean>(() => source?.hideOnEmptyUsable ?? false);

const errorMessages = computed<string[]>(() => field?.errorMessages ?? []);

const required = computed<boolean>(() => field?.required ?? false);

const details = computed<FormDetails>(() => (field?.showDetails ? 'reserve' : 'hidden'));

const dense = computed<boolean>(() => field?.dense ?? false);

const label = computed<string>(() => field?.label || t('blockchain_account_selector.default_label'));

const noDataText = computed<string>(() => field?.noDataText || t('blockchain_account_selector.no_data'));

const accounts = computed<AddressAccount[]>(() =>
  Object.values(get(accountsPerChain))
    .flatMap(x => x)
    .filter(isAddressAccount),
);

const internalValue = computed<AccountWithExtra | undefined>(() => {
  const [first] = get(modelValue);
  if (!first)
    return undefined;

  return { ...first, key: getAccountId(first) };
});

const offeredAccounts = computed<AddressAccount[]>(() => selectableAccounts(get(accounts), {
  chains: get(chains),
  multichain: source?.multichain,
  unique: source?.unique,
}));

const displayedAccounts = computed<AccountWithExtra[]>(() => {
  const accounts = Array.from(get(offeredAccounts), item => ({
    ...item,
    key: getAccountId(item),
  }));
  const usable = get(usableAddresses);
  if (usable.length > 0)
    return accounts.filter(account => usable.includes(account.address));

  return get(hideOnEmptyUsable) ? [] : accounts;
});

function filter(item: BlockchainAccount, queryText: string): boolean {
  return matchesAccountQuery(item, queryText, account =>
    getAddressName(getAccountAddress(account), account.chain === 'ALL' ? Blockchain.ETH : account.chain));
}

/**
 * Replaces the whole selection with `nextValue`, or empties it when nothing is picked.
 *
 * @remarks
 * The model stays a one-element array so callers keep their shape while the selector behaves as
 * single-select: RuiAutoComplete infers multi-select from an array model value, and the
 * `internalValue` bound to it is never one. The `key` field is derived for display and is
 * stripped back off on the way out.
 */
function input(nextValue?: AccountWithExtra): void {
  set(modelValue, nextValue ? [omit(nextValue, ['key'])] : []);
}

function getAccount(account: AddressAccount): Account {
  return {
    address: account.address,
    chain: account.chain,
  };
}
</script>

<template>
  <div
    class="bg-rui-surface"
    v-bind="getRootAttrs($attrs)"
  >
    <RuiAutoComplete
      :model-value="internalValue"
      :options="displayedAccounts"
      :filter="filter"
      key-attr="key"
      text-attr="address"
      auto-select-first
      :loading="loading"
      :disabled="loading"
      :details="details"
      hide-selected
      :hide-no-data="!hideOnEmptyUsable"
      :item-height="OPTION_HEIGHT"
      :required="required"
      :clearable="!required"
      :dense="dense"
      :hint="field?.hint"
      :label="label"
      class="blockchain-account-selector"
      :error-messages="errorMessages"
      v-bind="getNonRootAttrs($attrs)"
      :no-data-text="noDataText"
      return-object
      @update:model-value="input($event)"
    >
      <template #selection="{ item }">
        <AccountDisplay
          :account="getAccount(item)"
          :hide-chain-icon="hideChainIcon"
        />
      </template>
      <template #item="{ item }">
        <div class="grow py-1">
          <AccountDisplay
            :account="getAccount(item)"
            :hide-chain-icon="hideChainIcon"
          />
          <TagDisplay
            class="pl-10"
            :tags="item.tags"
            small
          />
        </div>
      </template>
    </RuiAutoComplete>
  </div>
</template>
