// 编译为随桌面应用分发的本地静态资源，运行时无须 Node.js 或网络。
import { build } from 'esbuild'
import { copyFile } from 'node:fs/promises'
import { join } from 'node:path'

const outdir = '../src/mindmap_qt_editor/markdown/static'
await build({
  entryPoints: ['main.js', 'editor.css'],
  outdir,
  bundle: true,
  minify: true,
  format: 'iife',
  target: 'chrome120',
  define: { 'process.env.NODE_ENV': '"production"' },
  loader: { '.woff': 'file', '.woff2': 'file', '.ttf': 'file' },
  assetNames: 'fonts/[name]',
  legalComments: 'linked',
  logLevel: 'info',
})
await copyFile('index.html', join(outdir, 'index.html'))
