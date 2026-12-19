// Attachment identity key — agent slugs never contain spaces, so the
// space join is unambiguous even when a subdir does.
export const libKey = (source: string, subdir: string) => `${source}\u0000${subdir}`
// The mirror path a library lands at on its consumers.
export const libMountPath = (source: string, subdir: string) =>
  subdir ? `knowledge/shared/${source}/${subdir}/` : `knowledge/shared/${source}/`
