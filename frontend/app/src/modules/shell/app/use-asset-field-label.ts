import type { SupportedAsset } from '@rotki/common';
import { useI18n } from 'vue-i18n';

type AssetKey = keyof SupportedAsset;

/**
 * Names asset fields the way a person reads them, for the conflict views that compare two versions
 * of an asset field by field.
 *
 * @returns a function from an asset key to its label; a key without a label comes back as is
 */
export function useAssetFieldLabel(): (field: string) => string {
  const { t } = useI18n({ useScope: 'global' });

  const labels: Record<AssetKey, string> = {
    active: t('conflict_dialog.fields.active'),
    address: t('conflict_dialog.fields.address'),
    assetType: t('conflict_dialog.fields.asset_type'),
    coingecko: t('conflict_dialog.fields.coingecko'),
    collectibleId: t('conflict_dialog.fields.collectible_id'),
    cryptocompare: t('conflict_dialog.fields.cryptocompare'),
    customAssetType: t('conflict_dialog.fields.custom_asset_type'),
    decimals: t('conflict_dialog.fields.decimals'),
    ended: t('conflict_dialog.fields.ended'),
    evmChain: t('conflict_dialog.fields.evm_chain'),
    forked: t('conflict_dialog.fields.forked'),
    identifier: t('conflict_dialog.fields.identifier'),
    isRebasing: t('conflict_dialog.fields.is_rebasing'),
    name: t('conflict_dialog.fields.name'),
    protocol: t('conflict_dialog.fields.protocol'),
    started: t('conflict_dialog.fields.started'),
    swappedFor: t('conflict_dialog.fields.swapped_for'),
    symbol: t('conflict_dialog.fields.symbol'),
    tokenKind: t('conflict_dialog.fields.token_kind'),
    underlyingTokens: t('conflict_dialog.fields.underlying_tokens'),
  };

  const byField = new Map<string, string>(Object.entries(labels));
  return (field: string): string => byField.get(field) ?? field;
}
