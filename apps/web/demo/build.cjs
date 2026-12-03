// Builds the static demo into apps/web/demo-dist (no Next.js, no backend).
const path = require('path')
const fs = require('fs')
const esbuild = require('esbuild')

const root = path.resolve(__dirname, '..')
const out = path.join(root, 'demo-dist')
fs.rmSync(out, { recursive: true, force: true })
fs.mkdirSync(out, { recursive: true })

esbuild.build({
  entryPoints: [path.join(__dirname, 'main.tsx')],
  outfile: path.join(out, 'bundle.js'),
  bundle: true, minify: true, sourcemap: false, jsx: 'automatic', target: ['es2020'],
  alias: { 'next/link': path.join(__dirname, 'Link.tsx'), 'next/navigation': path.join(__dirname, 'navigation.ts') },
  define: { 'process.env.NEXT_PUBLIC_API_URL': '"https://demo.forgeobserver.invalid"', 'process.env.NODE_ENV': '"production"' },
  nodePaths: (process.env.NODE_PATH || '').split(path.delimiter).filter(Boolean),
  logLevel: 'info',
}).then(() => {
  fs.copyFileSync(path.join(__dirname, 'index.html'), path.join(out, 'index.html'))
  fs.writeFileSync(path.join(out, '.nojekyll'), '')
  console.log('demo built ->', out)
}).catch(() => process.exit(1))
