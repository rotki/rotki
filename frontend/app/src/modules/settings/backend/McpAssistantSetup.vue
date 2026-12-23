<script setup lang="ts">
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import CopyTooltip from '@/modules/shell/components/CopyTooltip.vue';

const { docker, endpoint } = defineProps<{
  docker: boolean;
  endpoint: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const commands = computed<Record<string, string>>(() => ({
  'Claude Code': `claude mcp add --transport http rotki ${endpoint}`,
  'Codex': `codex mcp add rotki --url ${endpoint}`,
}));
</script>

<template>
  <section class="flex max-w-4xl flex-col gap-2 text-sm">
    <h3 class="assistant-wash px-3 py-2 font-medium">
      {{ t('ai_assistant.connect') }}
    </h3>
    <p>{{ docker ? t('ai_assistant.docker') : t('ai_assistant.desktop') }}</p>
    <template v-if="!docker">
      <div
        v-for="(command, client) in commands"
        :key="client"
        class="flex flex-wrap items-center gap-2"
      >
        <span class="w-24">{{ client }}</span>
        <code class="min-w-0 break-all rounded bg-rui-grey-50 p-2 dark:bg-rui-grey-900">{{ command }}</code>
        <CopyTooltip :value="command">
          <RuiButton
            icon
            variant="text"
            size="sm"
            :aria-label="t('ai_assistant.copy_command', { client })"
          >
            <RuiIcon
              name="lu-copy"
              size="16"
            />
          </RuiButton>
          <template #label>
            {{ t('ai_assistant.copy_command', { client }) }}
          </template>
        </CopyTooltip>
      </div>
    </template>
    <p class="text-rui-text-secondary">
      {{ t('ai_assistant.approval') }}
    </p>
  </section>
</template>
