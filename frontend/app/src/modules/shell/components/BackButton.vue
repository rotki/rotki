<script setup lang="ts">
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRoute, useRouter } from 'vue-router';

const router = useRouter();

const route = useRoute();
const canNavigateBack = computed<boolean>(() => {
  const canNavigateBack = get(route).meta?.canNavigateBack ?? false;
  return canNavigateBack && window.history.length > 1;
});

const page = computed<number | null>(() => {
  const page = get(route).query?.page;
  if (page && typeof page === 'string') {
    const pageInt = parseInt(page);
    if (pageInt && pageInt > 1)
      return pageInt;
  }
  return null;
});

function goBack() {
  const pageVal = get(page);
  if (get(canNavigateBack)) {
    router.go(-1);
  }
  else if (pageVal) {
    router.push({
      query: {
        ...get(route).query,
        page: `${pageVal - 1}`,
      },
    });
  }
}

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <RuiTooltip
    v-if="canNavigateBack || page"
    :options="{ placement: 'top' }"
    :open-delay="400"
  >
    <template #activator>
      <RuiButton
        variant="text"
        icon
        class="md:ml-6 w-12"
        @click="goBack()"
      >
        <RuiIcon name="lu-arrow-left" />
      </RuiButton>
    </template>
    <span>{{ t('back_button.tooltip') }}</span>
  </RuiTooltip>
  <div
    v-else
    class="md:ml-6 w-12"
  />
</template>
