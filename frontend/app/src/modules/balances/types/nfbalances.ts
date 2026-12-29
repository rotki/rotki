import type { IgnoredAssetsHandlingType } from '@/modules/assets/types';
import type { PaginationRequestPayload } from '@/modules/core/common/common-types';
import { NumericString } from '@rotki/common';
import { z } from 'zod';
import { NftMetadataStatus, NftPriceSource } from '@/modules/assets/nfts';
import { PriceInformation } from '@/modules/assets/prices/price-types';
import { CollectionCommonFields } from '@/modules/core/common/collection';

export const NonFungibleBalance = z.object({
  ...PriceInformation.shape,
  /** The units held, which can only be more than one for an ERC1155 token. The price is of one unit. */
  amount: NumericString,
  collectionName: z.string().nullable(),
  id: z.string().min(1),
  imageUrl: z.string().nullable(),
  priceSource: NftPriceSource.nullable(),
  isLp: z.boolean().nullish(),
  metadataStatus: NftMetadataStatus.nullish(),
  name: z.string().nullable(),
});

export type NonFungibleBalance = z.infer<typeof NonFungibleBalance>;

const NonFungibleBalanceArray = z.array(NonFungibleBalance);

export const NonFungibleBalancesCollectionResponse = CollectionCommonFields.extend({
  entries: NonFungibleBalanceArray,
});

export type NonFungibleBalancesCollectionResponse = z.infer<typeof NonFungibleBalancesCollectionResponse>;

export interface NonFungibleBalancesRequestPayload extends PaginationRequestPayload<NonFungibleBalance> {
  readonly name?: string;
  readonly collectionName?: string;
  readonly ignoredAssetsHandling?: IgnoredAssetsHandlingType;
}
