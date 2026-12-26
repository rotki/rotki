<script setup lang="ts">
import { Blockchain } from '@rotki/common';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { isErr } from 'plainfp/result';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { useBlockchainBalancesApi } from '@/modules/balances/api/use-blockchain-balances-api';
import { uniswapV3DetectionActivity } from '@/modules/balances/balances.activity';
import { RefreshMode } from '@/modules/balances/types/refresh-mode';
import { useBlockchainBalances } from '@/modules/balances/use-blockchain-balances';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { useDisabledChains } from '@/modules/settings/general/disabled-chain-queries/use-disabled-chains';
import ChainIcon from '@/modules/shell/components/ChainIcon.vue';
import { Priority } from '@/modules/task-center/core/orchestrator/spec';
import { isActionable, useNativeTask } from '@/modules/task-center/use-native-task';

const { address, chains, disabled } = defineProps<{
  address: string;
  chains: string[];
  disabled: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
const { getChainName } = useSupportedChains();
const { isAddressExcluded } = useDisabledChains();
const { detectUniswapV3Positions } = useBlockchainBalancesApi();
const { refreshBlockchainBalances } = useBlockchainBalances();
const { submitTask } = useNativeTask();

const supported = new Set<string>([
  Blockchain.ETH,
  Blockchain.BASE,
  Blockchain.ARBITRUM_ONE,
  Blockchain.OPTIMISM,
  Blockchain.POLYGON_POS,
  Blockchain.BSC,
]);
const expanded = ref<boolean>(false);
const pending = ref<boolean>(false);
const error = ref<string>('');
const status = ref<string>('');

const available = computed<string[]>(() => chains.filter(chain => supported.has(chain) && !isAddressExcluded(chain, address)));
const multiple = computed<boolean>(() => get(available).length > 1);

async function detect(chain: string): Promise<void> {
  const subject = { address, chain };
  const name = getChainName(chain);
  set(expanded, false);
  set(pending, true);
  set(error, '');
  set(status, t('account_balances.detect_uniswap_v3.searching', { chain: name }));
  try {
    const result = await submitTask<{ count: number }>({
      id: uniswapV3DetectionActivity.id(subject),
      kind: uniswapV3DetectionActivity.kind,
      lane: uniswapV3DetectionActivity.laneOf?.(subject),
      priority: Priority.USER,
      userStarted: true,
      run: async ({ runTask }) => runTask<{ count: number }>(async () => detectUniswapV3Positions(chain, subject.address)),
      title: t('account_balances.detect_uniswap_v3.title'),
      subtitle: name,
    });
    if (isErr(result)) {
      set(status, '');
      if (isActionable(result.error))
        set(error, result.error.message);
      return;
    }

    const { count } = result.value;
    set(status, count === 0
      ? t('account_balances.detect_uniswap_v3.empty', { chain: name })
      : t('account_balances.detect_uniswap_v3.found', { chain: name, count }, count));
    await refreshBlockchainBalances({ addresses: [subject.address], blockchain: chain }, RefreshMode.USER);
  }
  finally {
    set(pending, false);
  }
}

async function activate(): Promise<void> {
  if (get(multiple))
    set(expanded, !get(expanded));
  else
    await detect(get(available)[0]);
}
</script>

<template>
  <div v-if="available.length > 0">
    <RuiButton
      variant="list"
      :disabled="disabled || pending"
      :aria-expanded="multiple ? expanded : undefined"
      data-testid="uniswap-v3-detect"
      @click="activate()"
    >
      <template #prepend>
        <RuiIcon
          name="lu-search"
          size="18"
        />
      </template>
      <span class="flex flex-col grow items-start text-left">
        <span>{{ t('account_balances.detect_uniswap_v3.title') }}</span>
        <span class="text-caption font-normal text-rui-text-secondary">
          {{ multiple ? t('account_balances.detect_uniswap_v3.choose') : getChainName(available[0]) }}
        </span>
      </span>
      <template
        v-if="multiple"
        #append
      >
        <RuiIcon
          :name="expanded ? 'lu-chevron-up' : 'lu-chevron-down'"
          size="16"
        />
      </template>
    </RuiButton>
    <div
      v-if="expanded && multiple"
      class="pl-4"
    >
      <RuiButton
        v-for="chain in available"
        :key="chain"
        variant="list"
        size="sm"
        :disabled="disabled || pending"
        :data-testid="`uniswap-v3-chain-${chain}`"
        @click="detect(chain)"
      >
        <template #prepend>
          <ChainIcon
            :chain="chain"
            size="18px"
          />
        </template>
        {{ getChainName(chain) }}
      </RuiButton>
    </div>
    <div
      v-if="status || error"
      :role="error ? 'alert' : 'status'"
      class="text-caption px-4 pb-2 whitespace-normal break-words"
      :class="{ 'text-rui-error': error }"
    >
      {{ error || status }}
    </div>
  </div>
</template>
