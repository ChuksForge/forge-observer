// Plain module (no 'use client') so the server-rendered root layout can import these values.
export type Theme = 'light' | 'dark'

export const THEME_KEY = 'forge.theme'

/** Inline script (run before first paint) that applies the saved theme. Light is the default. */
export const THEME_INIT_SCRIPT =
  "try{var t=localStorage.getItem('" + THEME_KEY + "');document.documentElement.setAttribute('data-theme',t==='dark'?'dark':'light')}catch(e){document.documentElement.setAttribute('data-theme','light')}"
