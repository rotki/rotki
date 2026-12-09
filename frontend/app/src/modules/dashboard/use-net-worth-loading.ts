import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef } from 'vue';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';

/**
 * Whether the dashboard header has nothing to put in the net worth yet.
 *
 * The source legend, the location tiles and the asset tables read it too: they break the same
 * total down, so they wait for it rather than showing parts of a number that is still a skeleton.
 *
 * The net worth is a sum, so it is zero until balances land and then climbs as each source arrives.
 * Neither end of that is worth showing: a large "0.00" reads as a real balance, and a total that
 * ratchets from a fraction of itself is wrong for as long as it moves, with nothing on screen
 * saying so. The header therefore waits for the whole first load, not for the first value.
 *
 * That is the session's `firstLoadSettled` latch, not a live loading read. A live read is false on
 * the first frames, before any balance work is submitted, and again in the gap between the database
 * read and the network query: a profile whose chains have no cached balances showed its manual
 * total there, then jumped to the real one. And once the first load has settled the number stays:
 * a later refresh must not blank the total the user is reading.
 *
 * The one exception is a database read that held balances for every chain with accounts
 * (`cachedLoadComplete`): that total is the whole portfolio at its last known value, so it shows as
 * soon as the read settles, and the header marks it as still updating until the first load settles.
 */
export function useNetWorthLoading(): ComputedRef<boolean> {
  const { cachedLoadComplete, cachedLoadSettled, firstLoadSettled } = storeToRefs(useBalanceRefreshState());
  return computed<boolean>(() => !get(firstLoadSettled) && !(get(cachedLoadSettled) && get(cachedLoadComplete)));
}
