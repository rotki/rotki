<script setup lang="ts">
import { Blockchain } from '@rotki/common';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { explorerUrls, isChains } from '@/modules/assets/asset-urls';
import ExternalLink from '@/modules/shell/components/ExternalLink.vue';
import ImportNotes from '@/modules/user-data/ImportNotes.vue';

const { address, chain } = defineProps<{
  address: string;
  chain: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const blockscoutChains = new Set<string>([Blockchain.GNOSIS, Blockchain.INK, Blockchain.ROBINHOOD, Blockchain.SCROLL]);
const explorer = computed<URL | undefined>(() => isChains(chain) && address ? new URL(explorerUrls[chain].address) : undefined);

const blockscoutUrl = computed<string | undefined>(() => {
  if (!address)
    return undefined;
  if (chain === Blockchain.ETH || chain === Blockchain.BASE)
    return `https://${chain}.blockscout.com/address/${address}`;
  if (blockscoutChains.has(chain) && isChains(chain))
    return `${explorerUrls[chain].address}${address}`;

  return undefined;
});

const exports = computed<{ label: string; url: string }[]>(() => {
  const site = get(explorer);
  if (!site || blockscoutChains.has(chain))
    return [];

  return [
    { label: t('import_data.evm.transactions'), type: 'address' },
    { label: t('import_data.evm.internal'), type: 'internaltxns' },
    { label: t('import_data.evm.tokens'), type: 'addresstokentxns' },
    { label: t('import_data.evm.nfts'), type: 'addressnfttxns' },
  ].map(({ label, type }) => ({ label, url: `${site.origin}/exportData?type=${type}&a=${address}` }));
});
</script>

<template>
  <ImportNotes :caveat="false">
    <div class="flex flex-col gap-3">
      <p>{{ t('import_data.evm.what') }}</p>
      <div v-if="explorer && exports.length > 0">
        <div class="font-medium text-rui-text">
          {{ t('import_data.evm.export', { explorer: explorer.hostname }) }}
        </div>
        <div class="mt-1 flex flex-wrap gap-x-4 gap-y-1">
          <ExternalLink
            v-for="link in exports"
            :key="link.url"
            :url="link.url"
            data-testid="evm-export-link"
          >
            {{ link.label }}
          </ExternalLink>
        </div>
      </div>
      <p v-if="!chain || !blockscoutChains.has(chain)">
        {{ t('import_data.evm.etherscan') }}
      </p>
      <div v-if="!chain || blockscoutUrl || blockscoutChains.has(chain)">
        <ExternalLink
          v-if="blockscoutUrl"
          :url="blockscoutUrl"
          data-testid="evm-blockscout-link"
        >
          {{ t('import_data.evm.open_account', { explorer: 'Blockscout' }) }}
        </ExternalLink>
        <p>{{ t('import_data.evm.blockscout') }}</p>
      </div>
      <p class="border-t border-rui-divider pt-3">
        {{ t('import_data.evm.rpc') }}
      </p>
    </div>
  </ImportNotes>
</template>
