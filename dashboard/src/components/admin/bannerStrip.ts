// The strip an admin banner draws across the top of a page: one shape, its
// tone by meaning (warning when it asks for an action, info when it informs).
// Its level sits over the chat's TopBar (z-20) and under the phone drawer's
// scrim (z-40) and panel (z-50): the drawer comes earlier in the page, so a
// strip at the drawer's level would cover the open chat list's top.
export const BANNER_STRIP = 'border-b px-4 py-2.5 flex items-start justify-between gap-3 relative z-30'

export const BANNER_TONE = {
  warning: 'bg-status-warning-bg border-status-warning-border',
  info: 'bg-status-info-bg border-status-info-border',
} as const
