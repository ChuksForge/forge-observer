import type { CSSProperties, ReactNode } from 'react'

/** Stand-in for next/link in the static demo: internal paths become hash routes. */
export default function Link({ href, children, style, className, ...rest }: {
  href: string; children?: ReactNode; style?: CSSProperties; className?: string; 'aria-current'?: 'page'
}) {
  return <a href={href.startsWith('/') ? '#' + href : href} style={style} className={className} aria-current={rest['aria-current']}>{children}</a>
}
