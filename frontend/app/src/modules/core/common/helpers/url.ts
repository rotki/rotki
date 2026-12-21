import type { RouteLocationRaw } from 'vue-router';
import { blockscoutLink, etherscanLink, externalLinks } from '@shared/external-links';
import { logger } from '@/modules/core/common/logging/logging';
import { pslSuffixes } from '@/modules/core/common/psl';

/**
 * The host a browser would connect to for a link, or an empty string if it has none.
 *
 * @remarks
 * Uses the URL parser of the browser: with a pattern, `https://evil.example/x@opensea.io` reads as
 * `opensea.io`. The scheme may be missing, as in what a user types.
 */
export function getHost(str: string): string {
  const url = str.startsWith('//') ? `https:${str}` : str;
  try {
    return new URL(/^[a-z][\d+.a-z-]*:\/\/|^data:/i.test(url) ? url : `https://${url}`).hostname;
  }
  catch {
    return '';
  }
}

export function getDomain(str: string): string {
  const withSubdomain = getHost(str).replace(/^www\./, '');

  if (!withSubdomain)
    return str;

  const parts = withSubdomain.split('.');
  const length = parts.length;
  let i = length - 1;
  let domain = withSubdomain;

  // A top level domain is always a suffix, also one that the list does not know.
  while (i > 1) {
    const used = parts.slice(-i).join('.');
    const found = pslSuffixes.has(used);

    if (found)
      break;

    domain = used;
    i -= 1;
  }

  return domain;
}

interface ExternalUrl { external: string; route: RouteLocationRaw }

/**
 * @returns where to register for an Etherscan key, and the settings page the key is filled in on.
 */
function getEtherScanRegisterUrl(): ExternalUrl | undefined {
  return {
    external: etherscanLink,
    route: {
      name: '/api-keys/external/',
      query: { service: 'etherscan' },
    },
  };
}

function getBlockscoutRegisterUrl(): ExternalUrl {
  return {
    external: blockscoutLink,
    route: {
      name: '/api-keys/external/',
      query: { service: 'blockscout' },
    },
  };
}

function getTheGraphRegisterUrl(): ExternalUrl {
  return {
    external: externalLinks.applyTheGraphApiKey,
    route: {
      name: '/api-keys/external/',
      query: { service: 'thegraph' },
    },
  };
}

function getHeliusRegisterUrl(): ExternalUrl {
  return {
    external: 'https://dev.helius.xyz/dashboard/app',
    route: {
      name: '/api-keys/external/',
      query: { service: 'helius' },
    },
  };
}

function getBeaconchainRegisterUrl(): ExternalUrl {
  return {
    external: externalLinks.beaconChainApiKey,
    route: {
      name: '/api-keys/external/',
      query: { service: 'beaconchain' },
    },
  };
}

function getOpenseaRegisterUrl(): ExternalUrl {
  return {
    external: externalLinks.openSeaApiKeyReference,
    route: {
      name: '/api-keys/external/',
      query: { service: 'opensea' },
    },
  };
}

function getSochainRegisterUrl(): ExternalUrl {
  return {
    external: externalLinks.sochainApiKey,
    route: {
      name: '/api-keys/external/',
      query: { service: 'sochain' },
    },
  };
}

/**
 * The registration URL of an external service, paired with the local page that explains it.
 *
 * @returns `undefined` for a service that needs no registration
 */
export function getServiceRegisterUrl(service: string): ExternalUrl | undefined {
  switch (service) {
    case 'etherscan':
      return getEtherScanRegisterUrl();
    case 'blockscout':
      return getBlockscoutRegisterUrl();
    case 'thegraph':
      return getTheGraphRegisterUrl();
    case 'helius':
      return getHeliusRegisterUrl();
    case 'beaconchain':
      return getBeaconchainRegisterUrl();
    case 'opensea':
      return getOpenseaRegisterUrl();
    case 'sochain':
      return getSochainRegisterUrl();
    default:
      logger.warn(`Unsupported service: '${service}'`);
      return undefined;
  }
}
