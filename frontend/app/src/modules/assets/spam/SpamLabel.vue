<script setup lang="ts">
import type { SpamAssessment } from './use-spam-assessments';
import { RuiMenu } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import SpamAssessmentDetails from './SpamAssessmentDetails.vue';

/**
 * The short spam word next to an asset's symbol, paired with the icon ring. It opens a popover on
 * click or tap, so the details are reachable on touch and keyboard, not only on hover.
 *
 * Renders "Spam" for a token already marked as spam and "Likely spam" for a flagged estimate;
 * anything else renders nothing.
 */
const open = defineModel<boolean>({ default: false });

const { assessment, marked = false } = defineProps<{
  assessment?: SpamAssessment;
  marked?: boolean;
}>();

defineSlots<{
  /** Actions under the details, such as marking the token as spam. */
  actions?: () => any;
}>();

const { t } = useI18n({ useScope: 'global' });

const flagged = computed<boolean>(() => assessment?.status === 'ready' && assessment.prediction.flagged);

const label = computed<{ color: 'error' | 'warning'; text: string } | undefined>(() => {
  if (marked)
    return { color: 'error', text: t('spam_estimate.marked') };
  if (get(flagged))
    return { color: 'warning', text: t('spam_estimate.likely_spam') };
  return undefined;
});
</script>

<template>
  <RuiMenu
    v-if="label"
    v-model="open"
    role="dialog"
    :menu-label="label.text"
    :close-on-content-click="false"
    :options="{ placement: 'bottom-start' }"
  >
    <template #activator="{ attrs }">
      <button
        type="button"
        class="text-caption font-medium whitespace-nowrap underline decoration-dotted underline-offset-2 rounded-sm focus-visible:outline-2 focus-visible:-outline-offset-2"
        :class="label.color === 'error' ? 'text-rui-error outline-rui-error' : 'text-rui-warning outline-rui-warning'"
        data-testid="spam-state"
        v-bind="attrs"
        @click.stop
        @contextmenu.stop
      >
        {{ label.text }}
      </button>
    </template>

    <div
      class="flex flex-col gap-3 p-4 max-w-80 text-body-2"
      data-testid="spam-popover"
    >
      <div
        v-if="marked"
        class="flex flex-col gap-1"
      >
        <div class="font-bold">
          {{ t('spam_estimate.marked_title') }}
        </div>
        <div>{{ t('spam_estimate.marked_hint') }}</div>
      </div>
      <SpamAssessmentDetails
        v-else-if="assessment"
        :assessment="assessment"
      />
      <slot name="actions" />
    </div>
  </RuiMenu>
</template>
