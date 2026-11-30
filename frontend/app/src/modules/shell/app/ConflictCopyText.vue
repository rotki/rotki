<script setup lang="ts">
import { RuiIcon } from '@rotki/ui-library';
import { useTimeoutFn } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useSharedClipboard } from '@/modules/core/common/use-clipboard';

/**
 * A long identifier or address shortened in the middle, with the whole value one click away.
 *
 * @remarks
 * Stands in for `HashLink` in the asset conflicts, which resolve address book names through
 * endpoints that need a session the conflicts screen does not have yet. The copy control is a plain
 * button rather than `InlineCopyButton`, whose tooltip, button and timers cost four components per
 * value, a weight that adds up over a list of a thousand conflicting assets.
 */
const { head = 6, tail = 4, text } = defineProps<{
  text: string;
  /** Characters kept before the cut, after any `chain/kind:` prefix. */
  head?: number;
  tail?: number;
}>();

const { t } = useI18n({ useScope: 'global' });
const { copy } = useSharedClipboard();

const copied = shallowRef<boolean>(false);
const { start } = useTimeoutFn(() => set(copied, false), 2000, { immediate: false });

/** Keeps a CAIP style `eip155:1/erc20:` prefix whole and shortens only the part after it. */
const shortened = computed<string>(() => {
  const cut = text.lastIndexOf(':') + 1;
  const prefix = text.slice(0, cut);
  const rest = text.slice(cut);
  if (rest.length <= head + tail + 3)
    return text;
  return `${prefix}${rest.slice(0, head)}...${rest.slice(-tail)}`;
});

const label = computed<string>(() => (get(copied) ? t('amount_display.copied') : t('common.actions.copy_to_clipboard')));

async function onCopy(): Promise<void> {
  await copy(text);
  set(copied, true);
  start();
}
</script>

<template>
  <span class="inline-flex items-center gap-0.5 min-w-0">
    <span
      class="font-mono text-xs truncate"
      :title="text"
    >
      {{ shortened }}
    </span>
    <!-- Copying sits inside clickable rows, where the click would otherwise also pick the row. -->
    <button
      type="button"
      class="shrink-0 inline-flex items-center justify-center size-6 rounded-full text-rui-text-secondary hover:text-rui-primary hover:bg-rui-grey-100 dark:hover:bg-rui-grey-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-rui-primary transition-colors"
      :class="{ 'text-rui-success!': copied }"
      :title="label"
      :aria-label="label"
      data-testid="conflict-copy"
      @click.stop="onCopy()"
      @keydown.enter.space.stop
    >
      <RuiIcon
        :name="copied ? 'lu-check' : 'lu-copy'"
        size="12"
      />
    </button>
  </span>
</template>
