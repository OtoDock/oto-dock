import { describe, expect, it } from 'vitest'
import { getFileIconStyle, getFileKind, getKindExtension } from '@/lib/fileTypes'

// A copy of a text file named `<file>.example` is judged as the file it
// copies, as the platform's file route and file pins judge it
// (`file_io.text_type`).

describe('a copy named .example', () => {
  it('reads as the text file it copies', () => {
    expect(getKindExtension('config.env.example')).toBe('.env')
    expect(getKindExtension('workspace/notes.md.example')).toBe('.md')
    expect(getFileKind('config.env.example')).toBe('text')
    expect(getFileIconStyle('config.env.example')).toEqual(getFileIconStyle('config.env'))
  })

  it('names no type alone, and a dot file or a folder lends it none', () => {
    expect(getKindExtension('x.example')).toBe('.example')
    expect(getKindExtension('.env.example')).toBe('.example')
    expect(getKindExtension('v1.2/x.example')).toBe('.example')
    expect(getFileKind('x.example')).toBe('other')
  })

  it('reads a copy only as a type the files route of the platform reads', () => {
    expect(getKindExtension('data.csv.example')).toBe('.example')
    expect(getFileKind('data.csv.example')).toBe('other')
    expect(getFileKind('data.csv')).toBe('text')
  })

  it('takes no other copy name, and every other name keeps its own extension', () => {
    expect(getFileKind('config.env.sample')).toBe('other')
    expect(getFileKind('config.env.dist')).toBe('other')
    expect(getKindExtension('photo.png.example')).toBe('.example')
    expect(getFileKind('photo.png.example')).toBe('other')
    expect(getKindExtension('report.PDF')).toBe('.pdf')
    expect(getFileKind('archive.tar.gz')).toBe('archive')
  })
})
