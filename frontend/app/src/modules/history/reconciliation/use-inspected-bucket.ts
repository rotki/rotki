import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, onWatcherCleanup, readonly, type Ref, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { ACCOUNT_PAGE_SIZE, useBucketReconciliationApi } from '@/modules/history/reconciliation/api/use-bucket-reconciliation-api';
import { type InspectedBucket, namedReconciliationFailure, type ReconciliationBucket, type ReconciliationPagination } from '@/modules/history/reconciliation/schemas';
import { useBucketReconciliationStore } from '@/modules/history/reconciliation/use-bucket-reconciliation-store';
import { accountKeyOf } from '@/modules/history/reconciliation/use-reconciliation-rows';

interface Selection {
  location: string;
  locationLabel: string | null;
  asset: string;
  protocol: string | null;
}

interface UseInspectedBucketReturn {
  inspectedBucket: ComputedRef<InspectedBucket | undefined>;
  inspectTrace: (target: InspectedBucket) => void;
  modelTraceOpen: Ref<boolean>;
  refreshing: Readonly<Ref<boolean>>;
  refreshFailure: Readonly<Ref<unknown>>;
  removed: Readonly<Ref<boolean>>;
  retry: () => void;
}

function matches(selection: Selection, bucket: ReconciliationBucket): boolean {
  return bucket.asset === selection.asset && bucket.protocol === selection.protocol;
}

function nextOffset(pagination: ReconciliationPagination | undefined, offset: number, count: number): number | undefined {
  const next = offset + count;
  return pagination && count > 0 && next < pagination.total ? next : undefined;
}

export function useInspectedBucket(): UseInspectedBucketReturn {
  const { t } = useI18n({ useScope: 'global' });
  const selection = shallowRef<Selection>();
  const target = shallowRef<InspectedBucket>();
  const modelTraceOpen = shallowRef<boolean>(false);
  const refreshing = shallowRef<boolean>(false);
  const refreshFailure = shallowRef<unknown>();
  const removed = shallowRef<boolean>(false);
  const retries = shallowRef<number>(0);
  const store = useBucketReconciliationStore();
  const { fetchAccount } = useBucketReconciliationApi();

  const selected = computed<Selection | undefined>(() => get(modelTraceOpen) ? get(selection) : undefined);

  function inspectTrace(current: InspectedBucket): void {
    const { account: { location, locationLabel }, bucket: { asset, protocol } } = current;
    set(selection, { location, locationLabel, asset, protocol });
    set(target, current);
    set(removed, false);
    set(modelTraceOpen, true);
  }

  /** A rebuild can temporarily omit a bucket from any page until its metrics are rewritten. */
  async function findHiddenBucket(key: Selection, active: () => boolean): Promise<InspectedBucket | 'pending' | undefined> {
    let offset: number | undefined = 0;
    let incomplete = false;
    while (active() && offset !== undefined) {
      const { account, processing, stale } = await fetchAccount({
        asset: key.asset,
        limit: ACCOUNT_PAGE_SIZE,
        location: key.location,
        locationLabel: key.locationLabel ?? '',
        offset,
      });
      incomplete ||= processing || stale;
      if (!account?.buckets)
        break;
      const bucket = account.buckets.find(row => matches(key, row));
      if (bucket)
        return { account, bucket };
      offset = nextOffset(account.pagination, offset, account.buckets.length);
    }
    return incomplete ? 'pending' : undefined;
  }

  function applyTarget(current: InspectedBucket | undefined): void {
    set(target, current);
    if (!current) {
      set(modelTraceOpen, false);
      set(removed, true);
    }
  }

  function handleFailure(error: unknown): void {
    if (isRequestCancellation(error)) {
      set(modelTraceOpen, false);
      return;
    }
    set(refreshFailure, namedReconciliationFailure(error, t('data_issues.reconciliation.failure.unexpected_response')));
  }

  function retry(): void {
    set(retries, get(retries) + 1);
  }

  function visibleTarget(key: Selection): InspectedBucket | undefined {
    const detail = store.accountState(accountKeyOf(key));
    if (!detail?.loaded)
      return undefined;
    const account = store.summary?.accounts.find(row => accountKeyOf(row) === accountKeyOf(key));
    const bucket = detail.buckets.find(row => matches(key, row));
    return account && bucket ? { account, bucket } : undefined;
  }

  /** Failed and missing account details are skipped by reloadAccounts, so follow the summary instead. */
  function source(): unknown {
    const key = get(selected);
    if (!key)
      return undefined;

    const detail = store.accountState(accountKeyOf(key));
    return detail?.loaded || detail?.loading ? detail : store.summary;
  }

  watch([selected, source, retries], async ([key], [previous]) => {
    set(refreshFailure, undefined);
    set(refreshing, false);
    if (!key || key !== previous)
      return;

    const detail = store.accountState(accountKeyOf(key));
    set(refreshing, true);
    if (detail?.loading)
      return;

    let active = true;
    onWatcherCleanup(() => {
      active = false;
    });
    try {
      const current = visibleTarget(key) ?? await findHiddenBucket(key, () => active);
      if (!active || current === 'pending')
        return;
      applyTarget(current);
    }
    catch (error: unknown) {
      if (!active)
        return;
      handleFailure(error);
    }
    set(refreshing, false);
  });

  return {
    inspectedBucket: computed<InspectedBucket | undefined>(() => get(target)),
    inspectTrace,
    modelTraceOpen,
    refreshFailure: readonly(refreshFailure),
    refreshing: readonly(refreshing),
    removed: readonly(removed),
    retry,
  };
}
