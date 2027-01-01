<script setup lang="ts">
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import McpCopyButton from './McpCopyButton.vue';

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
  <div class="flex flex-col gap-3 pt-1 text-sm">
    <p>{{ docker ? t('ai_assistant.docker') : t('ai_assistant.desktop') }}</p>
    <template v-if="!docker">
      <div
        v-for="(command, client) in commands"
        :key="client"
        class="flex items-center gap-2"
      >
        <span class="w-24 shrink-0 font-medium">{{ client }}</span>
        <code class="min-w-0 flex-1 wrap-anywhere rounded bg-rui-grey-100 p-2 dark:bg-rui-grey-900">{{ command }}</code>
        <McpCopyButton
          :value="command"
          :label="t('ai_assistant.copy_command', { client })"
        />
      </div>
    </template>
    <p class="text-rui-text-secondary">
      {{ t('ai_assistant.approval') }}
    </p>
  </div>
</template>
