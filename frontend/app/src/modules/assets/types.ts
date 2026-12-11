import type { AssetResolutionOptions } from '@/modules/assets/use-asset-info-retrieval';
import type { ConflictResolutionStrategy, PaginationRequestPayload } from '@/modules/core/common/common-types';
import type { AssetIconRing } from '@/modules/shell/components/asset-icon-display';
import { AssetCollection, AssetInfoWithId, AssetInfoWithTransformer, SupportedAsset } from '@rotki/common';
import { z } from 'zod';
import { CollectionCommonFields } from '@/modules/core/common/collection';

/**
 * The three groups below are the props `AssetDetails` and `AssetDetailsBase` share. They are grouped
 * because the groups ARE the forwarding boundary: `AssetDetails` resolves an identifier and hands
 * display and actions straight through untouched, so every prop added to one had to be added to the
 * other, and the two counts drifted apart as that upkeep was missed.
 *
 * Read every field with `??` rather than spreading a bag over a defaults object: a caller forwarding
 * an optional value produces a present key holding `undefined`, which a spread would use to clobber
 * the default.
 */

/** How the asset is drawn. */
export interface AssetDisplay {
  dense?: boolean;
  /** Symbol and name on one line, for nested tables that keep rows a single line tall. */
  inline?: boolean;
  iconOnly?: boolean;
  size?: string;
  optimizeForVirtualScroll?: boolean;
  /** A status ring around the icon; the caller adds a `title-suffix` that says what it means. */
  ring?: AssetIconRing;
}

/** What the user may do with the asset. */
export interface AssetActions {
  hideMenu?: boolean;
  hideActions?: boolean;
}

/** Which asset this one is. */
export interface AssetResolution {
  enableAssociation?: boolean;
  isCollectionParent?: boolean;
  forceChain?: string;
}

/**
 * Resolving an identifier takes one thing more than resolving an already-resolved asset: the options
 * handed to `useAssetInfo`.
 */
export interface AssetIdentifierResolution extends AssetResolution {
  options?: AssetResolutionOptions;
}

export interface AssetDBVersion {
  readonly local: number;
  readonly remote: number;
  readonly newChanges: number;
}

export interface AssetUpdateCheckResult {
  readonly updateAvailable: boolean;
  readonly versions?: AssetDBVersion;
}

export interface AssetUpdateConflictResult {
  readonly identifier: string;
  readonly local: SupportedAsset;
  readonly remote: SupportedAsset;
}

export type AssetUpdateResult = AssetUpdateConflictResult[] | boolean;

/** How a finished asset update ended: applied, or stopped on conflicts the user has to resolve. */
export const ApplyUpdateKind = {
  CONFLICTS: 'conflicts',
  DONE: 'done',
} as const;

export type ApplyUpdateResult =
  | { readonly kind: typeof ApplyUpdateKind.DONE }
  | { readonly kind: typeof ApplyUpdateKind.CONFLICTS; readonly conflicts: AssetUpdateConflictResult[] };

export interface AssetMergePayload {
  readonly sourceIdentifier: string;
  readonly targetIdentifier: string;
}

export const AssetsWithId = z.array(AssetInfoWithId);

export type AssetsWithId = z.infer<typeof AssetsWithId>;

export const AssetMap = z.object({
  assetCollections: z.record(z.string(), AssetCollection),
  assets: z.record(z.string(), AssetInfoWithTransformer),
});

export type AssetMap = z.infer<typeof AssetMap>;

export interface AssetRequestPayload extends PaginationRequestPayload<SupportedAsset> {
  assetFlag?: AssetFlag;
  assetType?: string;
  name?: string;
  symbol?: string;
  evmChain?: string;
  address?: string;
  showUserOwnedAssetsOnly?: boolean;
  showWhitelistedAssetsOnly?: boolean;
  ignoredAssetsHandling?: string;
  identifiers?: string[];
}

export const CustomAsset = z.object({
  customAssetType: z.string(),
  identifier: z.string(),
  name: z.string(),
  notes: z.string().nullable(),
});

export type CustomAsset = z.infer<typeof CustomAsset>;

export const CustomAssets = CollectionCommonFields.extend({
  entries: z.array(CustomAsset),
});

export type CustomAssets = z.infer<typeof CustomAssets>;

export interface CustomAssetRequestPayload extends PaginationRequestPayload<CustomAsset> {
  name?: string;
  identifier?: string;
  customAssetType?: string;
}

export const IgnoredAssetHandlingType = {
  EXCLUDE: 'exclude',
  NONE: 'none',
  SHOW_ONLY: 'show_only',
} as const;

export type IgnoredAssetsHandlingType = (typeof IgnoredAssetHandlingType)[keyof typeof IgnoredAssetHandlingType];

const ignoredAssetsHandlingValues: string[] = Object.values(IgnoredAssetHandlingType);

/**
 * Whether a string is one of the three handling modes. Needed where the value arrives untyped
 * (from the filter bar's param bag or the URL), so an unknown one falls back to the default rather
 * than reaching the request.
 */
export function isIgnoredAssetsHandling(value: string): value is IgnoredAssetsHandlingType {
  return ignoredAssetsHandlingValues.includes(value);
}

export const AssetFlag = {
  REBASING: 'rebasing',
} as const;

export type AssetFlag = (typeof AssetFlag)[keyof typeof AssetFlag];

export const IgnoredAssetResponse = z.object({
  noAction: z.array(z.string()),
  successful: z.array(z.string()),
});

export type IgnoredAssetResponse = z.infer<typeof IgnoredAssetResponse>;

/** The assets a valuation exclusion change applied to, and those already in the asked state. */
export const ValuationExclusionResponse = z.object({
  noAction: z.array(z.string()),
  successful: z.array(z.string()),
});

export type ValuationExclusionResponse = z.infer<typeof ValuationExclusionResponse>;

const EvmNativeToken = ['ETH'];

export function isEvmNativeToken(asset: string): boolean {
  return EvmNativeToken.includes(asset);
}

export interface AssetVersionUpdate {
  local: number;
  remote: number;
  changes: number;
  upToVersion: number;
}

export interface AssetIdResponse {
  readonly identifier: string;
}

export type ConflictResolution = Readonly<Record<string, ConflictResolutionStrategy>>;

export const EVM_TOKEN = 'evm token';

export const HYPERLIQUID_CORE_CHAIN = 'hyperliquid core';

export const HYPERLIQUID_TOKEN = 'hyperliquid token';

export const SOLANA_CHAIN = 'solana';

export const SOLANA_TOKEN = 'solana token';

export const CUSTOM_ASSET = 'custom asset';

export const NON_EVM_CHAIN_ASSET_TYPES: Readonly<Record<string, string | undefined>> = {
  [HYPERLIQUID_CORE_CHAIN]: HYPERLIQUID_TOKEN,
  [SOLANA_CHAIN]: SOLANA_TOKEN,
};

/**
 * Whether an asset of this type can be marked as spam.
 *
 * @remarks
 * Excludes Hyperliquid Core tokens, which have no protocol storage in the backend yet: offering
 * the spam actions for one would fail validation rather than mark it.
 */
export function isSpammableAssetType(assetType?: string | null): boolean {
  return assetType === EVM_TOKEN || assetType === SOLANA_TOKEN;
}

export interface AssetUpdatePayload {
  readonly resolution?: ConflictResolution;
  readonly version: number;
}

export const SupportedAssets = CollectionCommonFields.extend({
  entries: z.array(SupportedAsset),
});

export type SupportedAssets = z.infer<typeof SupportedAssets>;

export const CexMappingDeletePayload = z.object({
  location: z.string().nullable(),
  locationSymbol: z.string(),
});

export type CexMappingDeletePayload = z.infer<typeof CexMappingDeletePayload>;

export const CexMapping = CexMappingDeletePayload.extend({
  asset: z.string(),
});

export type CexMapping = z.infer<typeof CexMapping>;

export interface CexMappingRequestPayload extends PaginationRequestPayload<CexMapping> {
  location?: string;
  locationSymbol?: string;
}

/** A mapping as the backend sends it, where the exchange is the mapping's `connector`. */
const CexMappingWire = z.object({
  asset: z.string(),
  connector: z.string().nullable(),
  connectorSymbol: z.string(),
}).transform(({ asset, connector, connectorSymbol }): CexMapping => ({
  asset,
  location: connector,
  locationSymbol: connectorSymbol,
}));

/** The symbols the backend now resolves, each with the asset it resolves to. */
export const CexMappingListResponse = z.array(CexMappingWire);

export const CexMappingCollectionResponse = CollectionCommonFields.extend({
  entries: z.array(CexMappingWire),
});
