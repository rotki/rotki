import type { useSpamTokenTrust } from '@/modules/assets/spam/use-spam-token-trust';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, ref, toValue } from 'vue';

interface SpamTokenTrustMock {
  /** Identifiers whose asset metadata is still loading. */
  pending: Ref<Set<string>>;
  /** Identifiers treated as whitelisted or curated. */
  trusted: Ref<Set<string>>;
  useSpamTokenTrust: () => ReturnType<typeof useSpamTokenTrust>;
}

/**
 * A `useSpamTokenTrust` stand-in driven by two reactive sets, keeping the real rule that the
 * selection holds its previous value while any untrusted candidate is still loading.
 *
 * @remarks
 * Build it inside `vi.hoisted` so the `vi.mock` factory can return `useSpamTokenTrust`. With both
 * sets empty every candidate is selected.
 */
export function createSpamTokenTrustMock(): SpamTokenTrustMock {
  const pending = ref<Set<string>>(new Set());
  const trusted = ref<Set<string>>(new Set());

  const isTrustedForSpamDisplay = (identifier?: string | null): boolean =>
    Boolean(identifier && trusted.value.has(identifier));

  function useTokensToAssess<T extends { identifier: string }>(candidates: MaybeRefOrGetter<readonly T[]>): ComputedRef<T[]> {
    return computed<T[]>((previous) => {
      const untrusted = toValue(candidates).filter(token => !isTrustedForSpamDisplay(token.identifier));
      return untrusted.some(token => pending.value.has(token.identifier))
        ? previous ?? []
        : untrusted;
    });
  }

  return {
    pending,
    trusted,
    useSpamTokenTrust: () => ({ isTrustedForSpamDisplay, useTokensToAssess }),
  };
}
