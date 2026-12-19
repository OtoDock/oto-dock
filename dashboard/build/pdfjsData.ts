import fs from 'node:fs'
import path from 'node:path'

// The PDF viewer's engine data (pdfjs-dist), served from the install's own
// address beside the hashed chunks: the character maps, the Foxit standard
// fonts and the two decoders' plain-script builds, each with its licence.
// Never the WebAssembly files (the viewer runs with `useWasm: false`), the
// scripting sandbox (`quickjs-eval`), the colour profiles or the Liberation
// fonts (GPL). The folder carries the engine's version, which the viewer
// reads from the engine itself (src/components/viewer/pdfEngine.ts).

export const PDFJS_DATA_FILES: ReadonlyArray<{ src: string; dest: string }> = [
  { src: 'cmaps/*', dest: 'cmaps' },
  { src: 'standard_fonts/{Foxit*.pfb,LICENSE_FOXIT}', dest: 'standard_fonts' },
  {
    src: 'wasm/{jbig2_nowasm_fallback.js,openjpeg_nowasm_fallback.js,LICENSE_JBIG2,LICENSE_OPENJPEG,LICENSE_PDFJS_JBIG2,LICENSE_PDFJS_OPENJPEG}',
    dest: 'wasm',
  },
  { src: 'LICENSE', dest: '' },
]

/** The installed engine's version. */
export function pdfjsVersion(root: string): string {
  const pkg = path.join(root, 'node_modules/pdfjs-dist/package.json')
  return (JSON.parse(fs.readFileSync(pkg, 'utf8')) as { version: string }).version
}

/** The engine data's folder in the build, beneath `dist/`. */
export function pdfjsDataDir(version: string): string {
  return `assets/pdfjs-${version}`
}

/** The copy targets for vite-plugin-static-copy. */
export function pdfjsCopyTargets(root: string) {
  const dir = pdfjsDataDir(pdfjsVersion(root))
  return PDFJS_DATA_FILES.map((f) => ({
    src: `node_modules/pdfjs-dist/${f.src}`,
    dest: path.posix.join(dir, f.dest),
    rename: { stripBase: true },
  }))
}
