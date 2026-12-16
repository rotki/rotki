import type { RouteLocationRaw } from 'vue-router';

export interface BucketEventsRouteOptions {
  asset: string;
  location?: string;
  locationLabel?: string | null;
}

/**
 * Route to the reconciliation tab, optionally deep-linked to a single asset filter.
 *
 * @remarks
 * Deep-linking with an asset sets `view: 'all'` so pending or reconciled buckets for that asset
 * remain visible instead of being hidden under the Needs-attention tab.
 */
export function reconciliationRoute(asset?: string): RouteLocationRaw {
  return {
    name: '/history/data-issues/[[tab]]',
    params: { tab: 'reconciliation' },
    ...(asset ? { query: { asset, view: 'all' } } : {}),
  };
}

/**
 * Route to the history events view scoped to one reconciliation bucket.
 *
 * @remarks
 * Every account filters via `locationLabels`, a chain address included. The `addresses` key matches
 * the other side of an event instead, so it would leave out nearly all of the account's own events.
 */
export function bucketEventsRoute({
  asset,
  location,
  locationLabel,
}: BucketEventsRouteOptions): RouteLocationRaw {
  const query: Record<string, string> = { asset };
  if (location) {
    query.location = location;
    if (locationLabel)
      query.locationLabels = locationLabel;
  }
  return { name: '/history/events/', query };
}

/** Route to the history events view scoped to a single event group from a bucket trace row. */
export function traceRowEventRoute(groupIdentifier: string, asset: string): RouteLocationRaw {
  return {
    name: '/history/events/',
    query: {
      asset,
      groupIdentifiers: groupIdentifier,
    },
  };
}
