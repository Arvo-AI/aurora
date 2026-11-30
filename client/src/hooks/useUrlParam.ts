'use client';

import { useEffect, useState } from 'react';

/** Read a query-string value after mount (the page is prerendered, so not during render). */
export function useUrlParam(key: string, fallback: string): [string, (v: string) => void, boolean] {
  const [value, setValue] = useState(fallback);
  const [ready, setReady] = useState(false);  // false until the URL has been read
  useEffect(() => {
    const v = new URLSearchParams(window.location.search).get(key);
    if (v) setValue(v);
    setReady(true);
  }, [key]);
  const update = (v: string) => {
    setValue(v);
    const url = new URL(window.location.href);
    if (v === fallback) url.searchParams.delete(key);
    else url.searchParams.set(key, v);
    window.history.replaceState(window.history.state, '', url);
  };
  return [value, update, ready];
}
