/** Restore after parent traps reactivate, resolving a replaced control if needed. */
export const restoreOverlayFocus = (original, fallback) => {
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const target = original?.isConnected && !original.closest('[inert]')
      ? original : fallback?.();
    target?.focus({ preventScroll: true });
  }));
};
