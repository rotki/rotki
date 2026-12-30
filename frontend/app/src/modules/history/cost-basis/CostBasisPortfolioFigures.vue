<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import type { CostBasisSpend } from '@/modules/history/cost-basis/types';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { COST_BASIS_FIAT_FORMAT, isDeferredPortfolioTransfer } from '@/modules/history/cost-basis/cost-basis-helpers';

interface PortfolioFigure {
  key: string;
  label: string;
  value: BigNumber | null | undefined;
}

const { entry } = defineProps<{ entry: CostBasisSpend }>();
const { t } = useI18n({ useScope: 'global' });

const figures = computed<PortfolioFigure[]>(() => {
  const gain = { key: 'gain', label: t('cost_basis_overlay.gain'), value: entry.realizedPnl };
  if (entry.grossProceeds === undefined && entry.basisRemoved !== null)
    return [gain];

  const gift = entry.proceeds === null && entry.realizedPnl?.isZero();
  return [
    { key: 'portfolio-value', label: t('cost_basis_overlay.portfolio_value'), value: entry.portfolioValue },
    { key: 'gross-proceeds', label: gift ? t('cost_basis_overlay.gift_value') : t('cost_basis_overlay.gross_proceeds'), value: entry.grossProceeds },
    { key: 'proceeds', label: t('cost_basis_overlay.net_proceeds'), value: entry.proceeds },
    { key: 'cost-value', label: t('cost_basis_overlay.allocated_basis'), value: entry.basisRemoved },
    { key: 'remaining', label: t('cost_basis_overlay.remaining_basis'), value: entry.basisRemaining },
    gain,
  ];
});
</script>

<template>
  <p
    v-if="isDeferredPortfolioTransfer(entry)"
    class="text-sm text-rui-text-secondary"
  >
    {{ t('cost_basis_overlay.source.deferred') }}
  </p>
  <template v-else>
    <dl class="grid grid-cols-[1fr_auto] items-baseline gap-x-4 gap-y-1 text-sm tabular-nums">
      <template
        v-for="figure in figures"
        :key="figure.key"
      >
        <template v-if="figure.value">
          <dt class="text-rui-text-secondary">
            {{ figure.label }}
          </dt>
          <dd
            class="text-right"
            :data-testid="`cost-basis-${figure.key}`"
          >
            <FiatDisplay
              :value="figure.value"
              :format="COST_BASIS_FIAT_FORMAT"
              :pnl="figure.key === 'gain'"
            />
          </dd>
        </template>
      </template>
    </dl>
    <p
      v-if="entry.realizedPnl === null || entry.basisRemoved === null"
      class="text-xs text-rui-text-secondary"
    >
      {{ t('cost_basis_overlay.unpriced_portfolio') }}
    </p>
  </template>
</template>
