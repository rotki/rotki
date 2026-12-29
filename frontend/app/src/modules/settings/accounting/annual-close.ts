import type { RouteLocationRaw } from 'vue-router';
import { get } from '@vueuse/shared';
import { SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import { useSetting } from '@/modules/settings/use-setting';

export const ANNUAL_CLOSE_SETTINGS = {
  hash: `#${SettingsHighlightIds.ANNUAL_CLOSE}`,
  name: '/settings/accounting/',
} as const satisfies RouteLocationRaw;

/** Search results and bookmarks lead to the switch until this profile has opted in. */
export function annualCloseGuard(): true | typeof ANNUAL_CLOSE_SETTINGS {
  return get(useSetting('annualCloseEnabled')) || ANNUAL_CLOSE_SETTINGS;
}
