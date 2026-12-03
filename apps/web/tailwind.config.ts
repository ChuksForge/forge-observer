import type { Config } from 'tailwindcss'

const config: Config = {
  darkMode: ['class', '[data-theme="dark"]'],
  content: [
    './pages/**/*.{js,ts,jsx,tsx,mdx}',
    './components/**/*.{js,ts,jsx,tsx,mdx}',
    './app/**/*.{js,ts,jsx,tsx,mdx}',
  ],
  theme: {
    extend: {
      colors: {
        // Mapped to the CSS variables in styles/theme.css so Tailwind utilities follow the active theme.
        forge: {
          bg:      'var(--c-bg)',
          surface: 'var(--c-surface)',
          inset:   'var(--c-inset)',
          border:  'var(--c-border)',
          accent:  'var(--c-accent)',
          green:   'var(--c-green)',
          yellow:  'var(--c-yellow)',
          red:     'var(--c-red)',
          muted:   'var(--c-muted)',
          text:    'var(--c-text)',
        },
      },
      fontFamily: {
        sans: ['var(--font-sans)'],
        mono: ['var(--font-mono)'],
      },
    },
  },
  plugins: [],
}
export default config
