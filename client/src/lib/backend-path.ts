// Path parts supplied by the caller end up inside URLs this server fetches from
// the backend with its own credentials attached. A "." or ".." part makes the
// URL parser resolve the path to a different backend route than the one the
// handler built, so a path that contains one is refused before anything is sent.
//
// What counts follows the URL Standard, which is what fetch() applies:
//   - "." and ".." are dot segments, also when a dot is written as %2e;
//   - "\" separates segments like "/";
//   - tabs and newlines are dropped before the path is read;
//   - the path ends at the first "?" or "#", and trailing spaces and control
//     characters are trimmed.
//
// Route params reach a handler percent-decoded once, and a handler may decode
// again, so every decoding of the path is checked, not only the path as written.

const MAX_DECODE_ROUNDS = 5;

function hasDotSegmentAsWritten(text: string): boolean {
  const untrimmed = text
    .replace(/[\t\n\r]/g, '')
    .split(/[?#]/)[0];
  // Trailing spaces and control characters, dropped with a loop: a regex ending
  // in `+$` rescans a long run of them from every position.
  let end = untrimmed.length;
  while (end > 0 && (untrimmed.codePointAt(end - 1) ?? 0x21) <= 0x20) end--;
  const path = untrimmed.slice(0, end);

  return path.split(/[\\/]/).some((segment) => {
    const dots = segment.replace(/%2e/gi, '.');
    return dots === '.' || dots === '..';
  });
}

// One round of percent-decoding that never throws: a run that is not valid
// UTF-8 still has its ASCII bytes decoded, so a malformed escape next to an
// encoded dot cannot hide it.
function decodeOnce(text: string): string {
  return text.replace(/(?:%[0-9a-f]{2})+/gi, (run) => {
    try {
      return decodeURIComponent(run);
    } catch {
      return run.replace(/%[0-7][0-9a-f]/gi, (byte) => String.fromCharCode(parseInt(byte.slice(1), 16)));
    }
  });
}

/** Validate only the pathname. Callers pass the query separately. */
export function hasUnsafePathname(path: string): boolean {
  let current = path;
  for (let round = 0; round <= MAX_DECODE_ROUNDS; round++) {
    if (/[?#\\]/.test(current) || hasDotSegmentAsWritten(current)) return true;

    const decoded = decodeOnce(current);
    if (decoded === current) return current.includes('%');
    current = decoded;
  }
  return true;
}
