import { defineComponent } from 'vue';

export const FiatDisplayStub = defineComponent({
  name: 'FiatDisplay',
  props: {
    currency: { default: undefined, type: String },
    pnl: { default: false, type: Boolean },
    value: { default: undefined, type: Object },
  },
  template: '<span data-testid="fiat-display" :data-currency="currency" :data-pnl="String(pnl)">{{ value?.toFixed?.() ?? "" }}</span>',
});
