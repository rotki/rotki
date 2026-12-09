<script setup lang="ts">
import type { DashboardMessage } from '@/modules/core/messaging/dynamic-messages';
import { RuiButton, RuiFooterStepper, RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRandomStepper } from '@/modules/core/common/use-random-stepper';
import ExternalLink from '@/modules/shell/components/ExternalLink.vue';
import FadeTransition from '@/modules/shell/components/FadeTransition.vue';

const { messages } = defineProps<{
  messages: DashboardMessage[];
}>();

const emit = defineEmits<{
  dismiss: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const { onNavigate, onPause, onResume, step, steps } = useRandomStepper(messages.length);

const activeItem = computed<DashboardMessage>(() => messages[get(step) - 1]);
</script>

<template>
  <div
    class="px-4 py-2 text-body-1 text-rui-primary flex items-center justify-between border-b border-default w-full bg-rui-surface gap-4 whitespace-break-spaces"
  >
    <div
      class="flex-1 md:text-center"
      @mouseover="onPause()"
      @mouseleave="onResume()"
    >
      <FadeTransition>
        <div
          v-if="activeItem"
          :key="step"
        >
          {{ activeItem.message }}
          <div class="font-semibold inline">
            <template v-if="activeItem.messageHighlight">
              {{ ` ${activeItem.messageHighlight} ` }}
            </template>

            <ExternalLink
              v-if="activeItem.action"
              color="primary"
              class="text-left md:text-center ms-1!"
              :url="activeItem.action?.url"
            >
              {{ activeItem.action.text }}
            </ExternalLink>
          </div>
        </div>
      </FadeTransition>
    </div>

    <RuiFooterStepper
      v-if="steps > 1"
      class="ml-auto"
      :model-value="step"
      :pages="steps"
      variant="bullet"
      hide-buttons
      @update:model-value="onNavigate($event)"
    />

    <RuiButton
      variant="text"
      icon
      color="primary"
      size="sm"
      :aria-label="t('common.actions.dismiss')"
      @click="emit('dismiss')"
    >
      <RuiIcon name="lu-x" />
    </RuiButton>
  </div>
</template>
