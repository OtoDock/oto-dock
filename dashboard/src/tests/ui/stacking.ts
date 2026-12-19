// Tailwind 4 classes that make a stacking context: translate, scale, rotate
// and transform write their own properties; opacity under 100, filters,
// isolate, a z-index, will-change and contain make one too. A box that
// carries one ranks its children inside it, below a sibling's higher layer.
export const STACKING = /(^|\s)(-?translate-|scale-|rotate-|skew-|transform|opacity-(?!100)\d|blur|backdrop-|filter|isolate|z-|will-change|contain-|mix-blend)/
