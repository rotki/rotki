import { inject, type InjectionKey, provide } from 'vue';

export { default as EventAssetPriceUpdateDialog } from './EventAssetPriceUpdateDialog.vue';

export interface EventPriceUpdatePayload {
  asset: string;
  /** A price issue can have a cached entry from an oracle that accounting does not use. */
  preferManual?: boolean;
  /** Event timestamp in milliseconds. */
  timestamp: number;
  /** The currency requested by a price issue, which can differ from the current display setting. */
  toAsset?: string;
}

export interface EventPriceUpdateTrigger {
  open: (payload: EventPriceUpdatePayload) => void;
}

const EventPriceUpdateKey: InjectionKey<EventPriceUpdateTrigger> = Symbol('event-price-update');

export function provideEventPriceUpdate(trigger: EventPriceUpdateTrigger): void {
  provide(EventPriceUpdateKey, trigger);
}

export function injectEventPriceUpdate(): EventPriceUpdateTrigger | null {
  return inject(EventPriceUpdateKey, null);
}
