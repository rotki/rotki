<script setup lang="ts">
import { RuiDialog } from '@rotki/ui-library';
import { storeToRefs } from 'pinia';
import { onMounted } from 'vue';
import { useDataLoader } from '@/modules/auth/use-session-load';
import { useAreaVisibilityStore } from '@/modules/core/common/use-area-visibility-store';
import AppCore from '@/modules/shell/app/AppCore.vue';
import AppHost from '@/modules/shell/app/AppHost.vue';
import AppMessages from '@/modules/shell/app/AppMessages.vue';
import AppUpdatePopup from '@/modules/shell/app/AppUpdatePopup.vue';
import { isRendererRecovering } from '@/modules/shell/app/renderer-recovery';
import About from '@/modules/shell/components/About.vue';
import WalletConnectQrDialog from '@/modules/wallet/WalletConnectQrDialog.vue';

const { showAbout } = storeToRefs(useAreaVisibilityStore());
const { load } = useDataLoader();

onMounted(load);
onMounted(() => {
  if (isRendererRecovering())
    window.interop?.rendererRecovered();
});
</script>

<template>
  <AppHost>
    <AppMessages>
      <AppUpdatePopup />
      <AppCore />
    </AppMessages>
    <RuiDialog
      v-model="showAbout"
      max-width="500"
    >
      <About @close="showAbout = false" />
    </RuiDialog>
    <WalletConnectQrDialog />
  </AppHost>
</template>
