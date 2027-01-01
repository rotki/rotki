<script setup lang="ts">
import type { ConfirmQuestion } from '@/modules/shell/components/confirm-question';
import { get, set } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useSpamAsset } from '@/modules/assets/use-spam-asset';
import { useManualBalanceData } from '@/modules/balances/manual/use-manual-balance-data';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import InlineConfirm from '@/modules/shell/components/InlineConfirm.vue';

const { asset } = defineProps<{ asset: string }>();
const emit = defineEmits<{ cancel: [] }>();

const { t } = useI18n({ useScope: 'global' });
const markingSpam = ref<boolean>(false);
const failure = ref<string>();

const { getAssetContractInfo, getAssetField, refetchAssetInfo } = useAssetInfoRetrieval();
const { getChainName } = useSupportedChains();
const { markAssetsAsSpam } = useSpamAsset();
const { manualBalancesAssets } = useManualBalanceData();

const question = computed<ConfirmQuestion>(() => {
  const contract = getAssetContractInfo(asset, { associate: false });
  const identity = contract?.location ? `${getChainName(contract.location)} · ${contract.address}` : asset;
  return {
    confirmLabel: t('assets.action.mark_as_spam'),
    message: `${identity}\n\n${t('data_issues.detail.spam_confirm')}`,
    title: t('data_issues.reconciliation.spam.title', { asset: getAssetField(asset, 'symbol', { associate: false }) || asset }),
    tone: 'error',
  };
});

async function markSpam(): Promise<void> {
  if (get(markingSpam))
    return;
  if (get(manualBalancesAssets).includes(asset)) {
    set(failure, t('data_issues.detail.spam_manual_balance'));
    return;
  }

  set(markingSpam, true);
  set(failure, undefined);
  try {
    const result = await markAssetsAsSpam([asset], { silent: true });
    if (result.success)
      refetchAssetInfo(asset);
    else
      set(failure, t('ignore.spam.failed.mark_message', { message: result.message }));
  }
  finally {
    set(markingSpam, false);
  }
}
</script>

<template>
  <div class="mr-2 rounded-md border border-rui-divider">
    <InlineConfirm
      layout="panel"
      :question="question"
      :loading="markingSpam"
      @cancel="!markingSpam && emit('cancel')"
      @confirm="markSpam()"
    />
    <p
      v-if="failure"
      role="alert"
      class="px-4 pb-3 text-body-2 text-rui-error wrap-anywhere"
    >
      {{ failure }}
    </p>
  </div>
</template>
