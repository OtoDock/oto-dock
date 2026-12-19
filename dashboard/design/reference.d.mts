// Types for the reference page's reader (design/reference.mjs), for the tests
// that import it.

/** The exported class strings of a file: a string, or an object of strings. */
export function readClassStrings(path: string): Record<string, string | Record<string, string>>
