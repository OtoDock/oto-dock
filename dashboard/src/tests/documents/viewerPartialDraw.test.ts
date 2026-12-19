// @vitest-environment node
// The sharp part of a heavy PDF page, drawn by the real engine (pdf.js's
// legacy build, the viewer's own settings) in Node through its optional
// canvas: a wide sheet of thousands of line segments, made when the test
// runs. Skipping the operations outside the part draws exactly what the full
// draw does, at every quarter turn, because the part is mapped back into the
// orientation the operations were recorded in; without that mapping lines
// go missing.
import { createCanvas } from '@napi-rs/canvas'
import * as pdfjs from 'pdfjs-dist/legacy/build/pdf.mjs'
import { describe, expect, it } from 'vitest'
import { partFilter, toRecorded, type NormRect, type RecordedBoxes } from '@/components/viewer/partialDraw'

const SHEET_W = 4000
const SHEET_H = 1600
const SEGMENTS = 12000

/** A one-page PDF of `n` short strokes spread over a wide sheet. */
function heavyPdf(n: number): Uint8Array {
  let seed = 7
  const rnd = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648 }
  const ops: string[] = ['0 0 0 RG', '1 w']
  for (let i = 0; i < n; i++) {
    const x = Math.round(rnd() * SHEET_W)
    const y = Math.round(rnd() * SHEET_H)
    ops.push(`${x} ${y} m ${x + Math.round(rnd() * 40 - 20)} ${y + Math.round(rnd() * 40 - 20)} l S`)
  }
  const content = ops.join('\n')
  const objs = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${SHEET_W} ${SHEET_H}] /Contents 4 0 R /Resources << >> >>`,
    `<< /Length ${content.length} >>\nstream\n${content}\nendstream`,
  ]
  let out = '%PDF-1.7\n'
  const offsets: number[] = []
  objs.forEach((o, i) => { offsets.push(out.length); out += `${i + 1} 0 obj\n${o}\nendobj\n` })
  const xref = out.length
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n`
  out += offsets.map((o) => `${String(o).padStart(10, '0')} 00000 n \n`).join('')
  out += `trailer\n<< /Size ${objs.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`
  return new TextEncoder().encode(out)
}

async function openHeavy() {
  const task = pdfjs.getDocument({
    data: heavyPdf(SEGMENTS),
    useWasm: false,
    enableXfa: false,
    isOffscreenCanvasSupported: false,
    disableFontFace: true,
  })
  return { task, doc: await task.promise }
}

/** The pixels of a part of the page at `rotation`, drawn with an optional filter. */
async function drawPart(page: pdfjs.PDFPageProxy, rotation: number, scale: number, part: NormRect, filter?: (i: number) => boolean) {
  const vp = page.getViewport({ scale, rotation })
  const w = Math.round((part.x1 - part.x0) * vp.width)
  const h = Math.round((part.y1 - part.y0) * vp.height)
  const canvas = createCanvas(w, h)
  const ctx = canvas.getContext('2d')
  await page.render({
    canvas: canvas as unknown as HTMLCanvasElement,
    canvasContext: ctx as unknown as CanvasRenderingContext2D,
    viewport: vp,
    transform: [1, 0, 0, 1, -part.x0 * vp.width, -part.y0 * vp.height],
    ...(filter ? { operationsFilter: filter } : {}),
  }).promise
  return ctx.getImageData(0, 0, w, h).data
}

function differing(a: Uint8ClampedArray, b: Uint8ClampedArray): number {
  let n = 0
  for (let i = 0; i < a.length; i += 4) {
    if (Math.abs(a[i] - b[i]) + Math.abs(a[i + 1] - b[i + 1]) + Math.abs(a[i + 2] - b[i + 2]) > 24) n++
  }
  return n / (a.length / 4)
}

describe('the sharp part of a heavy page, drawn by the real engine', () => {
  it('opens a heavy sheet with the viewer settings and records where each stroke lands', async () => {
    const started = Date.now()
    const { task, doc } = await openHeavy()
    try {
      const page = await doc.getPage(1)
      const vp = page.getViewport({ scale: 0.25 })
      const canvas = createCanvas(Math.round(vp.width), Math.round(vp.height))
      await page.render({
        canvas: canvas as unknown as HTMLCanvasElement,
        canvasContext: canvas.getContext('2d') as unknown as CanvasRenderingContext2D,
        viewport: vp,
        recordOperations: true,
      }).promise
      expect(page.recordedBBoxes).toBeTruthy()
      expect(Date.now() - started).toBeLessThan(30_000)
    } finally {
      await task.destroy()
    }
  }, 60_000)

  it('skips what lies outside the part and still draws it exactly, at every quarter turn', async () => {
    const { task, doc } = await openHeavy()
    try {
      const page = await doc.getPage(1)
      const rec = page.getViewport({ scale: 0.25, rotation: 0 })
      const canvas = createCanvas(Math.round(rec.width), Math.round(rec.height))
      await page.render({
        canvas: canvas as unknown as HTMLCanvasElement,
        canvasContext: canvas.getContext('2d') as unknown as CanvasRenderingContext2D,
        viewport: rec,
        recordOperations: true,
      }).promise
      const boxes = page.recordedBBoxes as unknown as RecordedBoxes
      const part: NormRect = { x0: 0.30, y0: 0.15, x1: 0.42, y1: 0.55 }
      const ops = (await page.getOperatorList()).fnArray.length

      for (const turns of [0, 1, 2, 3]) {
        const rotation = turns * 90
        const mapped = partFilter(boxes, toRecorded(part, turns, 0))
        let kept = 0
        const counting = (i: number) => { const k = mapped(i); if (k) kept++; return k }
        const full = await drawPart(page, rotation, 0.6, part)
        const skipped = await drawPart(page, rotation, 0.6, part, counting)
        expect(differing(full, skipped), `turn ${turns}`).toBeLessThan(0.0005)
        expect(kept / ops, `turn ${turns}`).toBeLessThan(0.3)

        if (turns % 2 === 1) {
          // The part used as it is shown, unmapped: strokes inside it are skipped.
          const wrong = await drawPart(page, rotation, 0.6, part, partFilter(boxes, part))
          expect(differing(full, wrong), `turn ${turns} unmapped`).toBeGreaterThan(0.002)
        }
      }
    } finally {
      await task.destroy()
    }
  }, 120_000)
})
