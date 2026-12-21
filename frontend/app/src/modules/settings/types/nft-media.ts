import { z } from 'zod';

/** From which servers the images and metadata of NFTs are loaded. */
export const NftMediaPolicy = {
  ALL: 'all',
  WHITELISTED: 'whitelisted',
} as const;

export const NftMediaPolicyEnum = z.enum(NftMediaPolicy);

export type NftMediaPolicy = z.infer<typeof NftMediaPolicyEnum>;
