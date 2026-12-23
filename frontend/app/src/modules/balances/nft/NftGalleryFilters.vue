<script setup lang="ts">
import type { AddressAccount } from '@/modules/accounts/blockchain-accounts';
import type { NftSortKey } from '@/modules/balances/nft/use-nft-gallery-filters';
import { Blockchain } from '@rotki/common';
import { useI18n } from 'vue-i18n';
import BlockchainAccountSelector from '@/modules/accounts/BlockchainAccountSelector.vue';
import NftSorter from '@/modules/balances/nft/NftSorter.vue';

interface Props {
  availableAddresses: string[];
  sortKeys: NftSortKey[];
}

const selectedAccounts = defineModel<AddressAccount[]>('selectedAccounts', { required: true });

const sortBy = defineModel<NftSortKey>('sortBy', { required: true });

const sortDescending = defineModel<boolean>('sortDescending', { required: true });

defineProps<Props>();

defineSlots<{
  /** Controls placed between the account selector and the sorter. */
  default: () => unknown;
}>();

const { t } = useI18n({ useScope: 'global' });

const chains = [Blockchain.ETH];
</script>

<template>
  <div
    class="flex flex-wrap items-center gap-3"
    data-testid="nft-gallery-filters"
  >
    <BlockchainAccountSelector
      v-model="selectedAccounts"
      class="w-full sm:w-72"
      :source="{ chains, usableAddresses: availableAddresses }"
      :field="{ dense: true, label: t('nft_gallery.select_account') }"
      label-placement="hidden"
      :placeholder="t('nft_gallery.select_account')"
    />

    <slot />

    <NftSorter
      v-model:sort-by="sortBy"
      v-model:sort-desc="sortDescending"
      :keys="sortKeys"
      class="sm:ml-auto"
    />
  </div>
</template>
