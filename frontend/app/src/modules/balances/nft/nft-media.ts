import { api } from '@/modules/core/api/rotki-api';
import { getHost } from '@/modules/core/common/helpers/url';
import { NftMediaPolicy } from '@/modules/settings/types/nft-media';

/**
 * The public gateways of `DEFAULT_IPFS_GATEWAYS` in the backend, in the same order.
 */
const DEFAULT_IPFS_GATEWAYS = [
  'https://ipfs.filebase.io/ipfs/',
  'https://gateway.pinata.cloud/ipfs/',
  'https://ipfs.4everland.io/ipfs/',
];

const ARWEAVE_GATEWAY = 'https://arweave.net/';

const IPFS_LINK = /^ipfs:\/\/(?:ipfs\/)?(.+)$/i;

/** An `https` link to somebody's IPFS gateway, whose file any other gateway also serves. */
const IPFS_GATEWAY_PATH = /^\/ipfs\/((?:Qm[1-9A-HJ-NP-Za-km-z]{44}|b[2-7a-z]{58,})(?:\/.*)?)$/;

/** An image that was in the metadata itself, which the backend saved. In step with `STORED_IMAGE_RE` there. */
const STORED_IMAGE = /^stored:([\da-f]{64}\.[a-z]+)$/;

export interface NftMediaSettings {
  readonly ipfsGateway: string;
  readonly policy: NftMediaPolicy;
  readonly whitelist: readonly string[];
}

function parseUrl(url: string): URL | undefined {
  try {
    return new URL(url);
  }
  catch {
    return undefined;
  }
}

/** Puts a file on the user's gateway, keeping its query, which may hold an access token. */
function onCustomGateway(gateway: string, file: string): string | undefined {
  const url = parseUrl(gateway.trim());
  if (!url)
    return undefined;

  const base = url.pathname.replace(/\/+$/, '');
  url.pathname = `${base.endsWith('/ipfs') ? base : `${base}/ipfs`}/${file}`;
  return url.href;
}

function ipfsFile(url: string): string | undefined {
  return IPFS_LINK.exec(url)?.[1] ?? IPFS_GATEWAY_PATH.exec(parseUrl(url)?.pathname ?? '')?.[1];
}

/** Whether the link is of the only kind that the user can allow a server for. No other kind is ever loaded from one. */
export function isHttpsLink(url: string): boolean {
  return parseUrl(url)?.protocol === 'https:';
}

/**
 * Whether the user allowed media from the server of a link.
 *
 * @remarks
 * An entry covers its subdomains. Keep in step with `is_domain_allowed` in the backend, which
 * applies the same setting to metadata.
 */
function isServerAllowed(url: string, { policy, whitelist }: NftMediaSettings): boolean {
  if (!isHttpsLink(url))
    return false;

  if (policy === NftMediaPolicy.ALL)
    return true;

  const host = getHost(url);
  return whitelist.some(domain => host === domain || host.endsWith(`.${domain}`));
}

/** The address of an image that is on chain: the link itself, or the file the backend saved it in. */
function onChainSource(url: string): string | undefined {
  if (/^data:(?:image|video)\//i.test(url))
    return url;

  const file = STORED_IMAGE.exec(url)?.[1];
  return file ? api.buildUrl(`nfts/images/${file}`) : undefined;
}

/**
 * The addresses an NFT's image or video can be loaded from, best first.
 *
 * @remarks
 * Media stored on chain, on IPFS or on Arweave is always allowed, since no server chosen by the
 * creator of the NFT sees the user. IPFS files are only read through the gateways rotki uses, also
 * when the link names another one.
 *
 * @param url - the link as the backend reports it
 * @param settings - what the user allows
 * @returns nothing if the user did not allow the server of the link
 */
export function getNftMediaSources(url: string, settings: NftMediaSettings): string[] {
  const onChain = onChainSource(url);
  if (onChain)
    return [onChain];

  const file = ipfsFile(url);
  if (file) {
    const custom = settings.ipfsGateway ? onCustomGateway(settings.ipfsGateway, file) : undefined;
    return [...(custom ? [custom] : []), ...DEFAULT_IPFS_GATEWAYS.map(gateway => `${gateway}${file}`)];
  }

  if (/^ar:\/\//i.test(url))
    return [`${ARWEAVE_GATEWAY}${url.slice('ar://'.length)}`];

  const host = getHost(url);
  const isArweave = url.startsWith('https://') && (host === 'arweave.net' || host.endsWith('.arweave.net'));
  return isArweave || isServerAllowed(url, settings) ? [url] : [];
}
