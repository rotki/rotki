<script setup lang="ts">
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import CustomAssetContent from '@/modules/assets/admin/custom/CustomAssetContent.vue';
import { firstQueryValue } from '@/modules/core/table/route';

definePage({
  meta: {
    nav: { labelKey: msg.$t('navigation_menu.manage_assets_sub.custom_assets'), icon: 'lu-custom-assets', parent: '/asset-manager/', order: 20, drawer: 'asset-manager-custom' },
  },
  props: to => ({
    identifier: firstQueryValue(to.query.id) || null,
  }),
});

const { identifier = null } = defineProps<{
  identifier?: string | null;
}>();
</script>

<template>
  <CustomAssetContent
    main-page
    :identifier="identifier"
  />
</template>
