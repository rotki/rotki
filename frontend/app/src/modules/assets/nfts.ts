import { type AssetInfoWithId, type BigNumber, NumericString } from '@rotki/common';
import { z } from 'zod';

/**
 * Where a price that the user did not set comes from: OpenSea, or the floor price of the NFT's
 * collection on CoinGecko. Null for a manual price or no price.
 */
export const NftPriceSource = z.enum(['opensea', 'opensea_last_sale', 'opensea_floor', 'floor']);

export type NftPriceSource = z.infer<typeof NftPriceSource>;

/**
 * It is like {@link AssetInfoWithId} but with two extra properties for
 * NFTs. It contains an imageUrl (optional) which is the image associated
 * with the NFT and a collectionName (optional)
 */
export interface NftAsset extends AssetInfoWithId {
  imageUrl?: string;
  collectionName?: string;
}

const NftCollectionInfo = z.object({
  /** The contract, which is what makes a collection. */
  address: z.string(),
  name: z.string().nullable(),
});

export const NftMetadataStatus = z.enum(['fetched', 'missing', 'failed', 'blocked']);

export function canRetryNftMetadata(status: z.infer<typeof NftMetadataStatus> | null | undefined): boolean {
  return status === 'failed' || status === 'missing';
}

const Nft = z.object({
  metadataStatus: NftMetadataStatus.nullish(),
  backgroundColor: z.string().nullable(),
  /** The server that has the name and the image, while the user does not allow to contact it. */
  blockedDomain: z.string().nullable(),
  /** How many the account holds, more than one only for an ERC1155 token. The prices are of one. */
  amount: NumericString,
  collection: NftCollectionInfo,
  externalLink: z
    .string()
    .nullable()
    .transform(item => item ?? undefined),
  imageUrl: z.string().nullable(),
  priceSource: NftPriceSource.nullable(),
  name: z.string().nullable(),
  permalink: z.string().nullable(),
  priceAsset: z.string(),
  priceInAsset: NumericString,
  price: NumericString,
  tokenIdentifier: z.string().min(1),
});

export type Nft = z.infer<typeof Nft>;

export interface GalleryNft extends Nft {
  address: string;
  /** The price times the amount, in the main currency. */
  value: BigNumber;
}

const Nfts = z.record(z.string(), z.array(Nft));

export type Nfts = z.infer<typeof Nfts>;

/** What one account holds of a collection, counting also the NFTs past the plan limit. */
const NftCollectionHolding = z.object({
  address: z.string(),
  name: z.string().nullable(),
  nfts: z.number(),
  owner: z.string(),
  /** How many of the NFTs the plan shows. */
  shown: z.number(),
  value: NumericString,
});

export type NftCollectionHolding = z.infer<typeof NftCollectionHolding>;

export const NftResponse = z.object({
  addresses: Nfts,
  collections: z.array(NftCollectionHolding),
  entriesFound: z.number(),
  entriesLimit: z.number(),
});

export type NftResponse = z.infer<typeof NftResponse>;
