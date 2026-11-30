<script setup lang="ts">
import type { SpamAssessment } from './use-spam-assessments';
import type { SpamPrediction } from '@/modules/assets/api/use-asset-spam-prediction-api';
import { type ContextColorsType, RuiChip, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import SpamAssessmentDetails from './SpamAssessmentDetails.vue';

const { assessment, quiet = false } = defineProps<{
  /**
   * The model's state for this token; nothing is rendered without one. The component never infers
   * a score from the token itself.
   */
  assessment?: SpamAssessment;
  /**
   * Hides transient loading and unavailable chips so optional surfaces stay calm.
   */
  quiet?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });

const prediction = computed<SpamPrediction | undefined>(() => (assessment?.status === 'ready' ? assessment.prediction : undefined));
const flagged = computed<boolean>(() => get(prediction)?.flagged ?? false);
const percentage = computed<number>(() => Math.round((get(prediction)?.spamProbability ?? 0) * 100));

const chip = computed<{ color: ContextColorsType; label: string } | undefined>(() => {
  switch (assessment?.status) {
    case 'ready':
      return get(flagged)
        ? { color: 'warning', label: t('spam_estimate.high') }
        : { color: 'secondary', label: t('spam_estimate.not_flagged') };
    case 'unavailable':
      return quiet ? undefined : { color: 'error', label: t('spam_estimate.unavailable') };
    case 'unsupported':
      return { color: 'secondary', label: t('spam_estimate.unsupported') };
    case 'loading':
      return quiet ? undefined : { color: 'secondary', label: t('spam_estimate.checking') };
    default:
      return undefined;
  }
});
</script>

<template>
  <RuiTooltip
    v-if="chip"
    :open-delay="200"
    :options="{ placement: 'top' }"
  >
    <template #activator>
      <RuiChip
        :color="chip.color"
        :class-names="{ content: 'text-caption-2!' }"
        class="font-bold leading-3 uppercase p-0.5! mb-0.5 mt-0.5"
        size="sm"
        variant="tonal"
      >
        <span data-testid="spam-state">{{ chip.label }}</span>
        <span
          v-if="prediction && flagged"
          class="ms-1"
          data-testid="spam-score"
        >
          {{ t('spam_estimate.score', { percentage }) }}
        </span>
      </RuiChip>
    </template>

    <SpamAssessmentDetails
      v-if="assessment"
      :assessment="assessment"
      class="max-w-80 text-wrap py-1"
    />
  </RuiTooltip>
</template>
