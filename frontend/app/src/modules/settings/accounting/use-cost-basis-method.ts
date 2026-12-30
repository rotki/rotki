import type { ActionDataEntry } from '@/modules/core/common/action';
import { computed, type ComputedRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { CostBasisMethod, LiquidityPoolProfitCalculationMethod } from '@/modules/settings/types/user-settings';

type CostBasicRef = ComputedRef<ActionDataEntry<CostBasisMethod>[]>;

export function useCostBasisMethod(): {
  costBasisMethodData: CostBasicRef;
  formatMethod: (method: string) => string;
} {
  const { t } = useI18n({ useScope: 'global' });
  const costBasisMethodData: CostBasicRef = computed(() => [
    {
      identifier: CostBasisMethod.FIFO,
      label: t('account_settings.cost_basis_method_settings.labels.fifo'),
    },
    {
      identifier: CostBasisMethod.LIFO,
      label: t('account_settings.cost_basis_method_settings.labels.lifo'),
    },
    {
      identifier: CostBasisMethod.HIFO,
      label: t('account_settings.cost_basis_method_settings.labels.hifo'),
    },
    {
      identifier: CostBasisMethod.ACB,
      label: t('account_settings.cost_basis_method_settings.labels.acb'),
    },
    {
      identifier: CostBasisMethod.CANADA,
      label: t('account_settings.cost_basis_method_settings.labels.canada'),
    },
    {
      identifier: CostBasisMethod.FRANCE,
      label: t('account_settings.cost_basis_method_settings.labels.france'),
    },
    {
      identifier: CostBasisMethod.UK,
      label: t('account_settings.cost_basis_method_settings.labels.uk'),
    },
  ]);

  function formatMethod(method: string): string {
    if (method === CostBasisMethod.CANADA)
      return t('account_settings.cost_basis_method_settings.canada.name');
    return method === CostBasisMethod.FRANCE
      ? t('account_settings.cost_basis_method_settings.france')
      : method.toUpperCase();
  }

  return {
    costBasisMethodData,
    formatMethod,
  };
}

interface LiquidityPoolProfitMethodEntry extends ActionDataEntry<LiquidityPoolProfitCalculationMethod> {
  description: string;
}

type LiquidityPoolProfitMethodRef = ComputedRef<LiquidityPoolProfitMethodEntry[]>;

export function useLiquidityPoolProfitMethod(): {
  liquidityPoolProfitMethodData: LiquidityPoolProfitMethodRef;
} {
  const { t } = useI18n({ useScope: 'global' });
  const liquidityPoolProfitMethodData: LiquidityPoolProfitMethodRef = computed(() => [
    {
      description: t('account_settings.lp_profit_method_settings.descriptions.value'),
      identifier: LiquidityPoolProfitCalculationMethod.VALUE,
      label: t('account_settings.lp_profit_method_settings.labels.value'),
    },
    {
      description: t('account_settings.lp_profit_method_settings.descriptions.token'),
      identifier: LiquidityPoolProfitCalculationMethod.TOKEN,
      label: t('account_settings.lp_profit_method_settings.labels.token'),
    },
    {
      description: t('account_settings.lp_profit_method_settings.descriptions.hybrid'),
      identifier: LiquidityPoolProfitCalculationMethod.HYBRID,
      label: t('account_settings.lp_profit_method_settings.labels.hybrid'),
    },
  ]);

  return {
    liquidityPoolProfitMethodData,
  };
}
