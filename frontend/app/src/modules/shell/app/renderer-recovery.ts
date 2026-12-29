/** Only the replacement renderer reconnects to the existing session, including a temporary backend. */
export function isRendererRecovering(): boolean {
  return typeof window !== 'undefined' && window.interop?.isRecovering() === true;
}
