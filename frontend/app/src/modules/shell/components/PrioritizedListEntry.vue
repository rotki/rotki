<script setup lang="ts">
import type { PrioritizedListItemData } from '@/modules/settings/types/prioritized-list-data';
import type { PrioritizedListId } from '@/modules/settings/types/prioritized-list-id';
import { toSentenceCase } from '@rotki/common';
import { useI18n } from 'vue-i18n';
import { AddressNamePriority } from '@/modules/accounts/address-book/types/address-name-priorities';
import { EvmIndexer } from '@/modules/settings/types/evm-indexer';
import { PriceOracle } from '@/modules/settings/types/price-oracle';
import IconMark from '@/modules/shell/components/IconMark.vue';

const { data, size = '32px' } = defineProps<{
  data: PrioritizedListItemData<PrioritizedListId>;
  size?: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const labels: { [keys in PrioritizedListId]: string } = {
  [AddressNamePriority.BLOCKCHAIN_ACCOUNT]: t('address_book.hint.priority.list.blockchain_account_labels'),
  [AddressNamePriority.ENS_NAMES]: t('address_book.hint.priority.list.ens_names'),
  [AddressNamePriority.ETHEREUM_TOKENS]: t('address_book.hint.priority.list.ethereum_tokens'),
  [AddressNamePriority.GLOBAL_ADDRESSBOOK]: t('address_book.hint.priority.list.global_address_book'),
  [AddressNamePriority.GNS_NAMES]: t('address_book.hint.priority.list.gns_names'),
  [AddressNamePriority.HARDCODED_MAPPINGS]: t('address_book.hint.priority.list.hardcoded_mappings'),
  [AddressNamePriority.PRIVATE_ADDRESSBOOK]: t('address_book.hint.priority.list.private_address_book'),
  empty_list_id: '',
  [EvmIndexer.BLOCKSCOUT]: '',
  [EvmIndexer.ETHERSCAN]: '',
  [EvmIndexer.ROUTESCAN]: '',
  [PriceOracle.ALCHEMY]: '',
  [PriceOracle.BIRDEYE]: '',
  [PriceOracle.BLOCKCHAIN]: '',
  [PriceOracle.COINGECKO]: '',
  [PriceOracle.COINBASE]: '',
  [PriceOracle.CRYPTOCOMPARE]: '',
  [PriceOracle.DEFILLAMA]: '',
  [PriceOracle.FIAT]: '',
  [PriceOracle.KRAKEN]: '',
  [PriceOracle.MANUAL]: '',
  [PriceOracle.MANUALCURRENT]: t('oracles.manual_current'),
  [PriceOracle.MORALIS]: '',
  [PriceOracle.ONCHAIN]: t('oracles.onchain'),
  [PriceOracle.UNISWAP2]: t('oracles.uniswap_v2'),
  [PriceOracle.UNISWAP3]: t('oracles.uniswap_v3'),
};
</script>

<template>
  <div class="flex items-center gap-3">
    <IconMark
      v-if="data.icon"
      :size="size"
      :src="data.icon"
    />
    <div v-if="labels[data.identifier]">
      {{ labels[data.identifier] }}
    </div>
    <div v-else>
      {{ toSentenceCase(data.identifier) }}
    </div>
  </div>
</template>
