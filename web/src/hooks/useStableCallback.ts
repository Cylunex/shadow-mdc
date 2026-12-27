import { useCallback, useLayoutEffect, useRef } from "react";

/** Stable for memoized children and listeners, with the latest committed view state. */
export function useStableCallback<Args extends unknown[], Result>(callback: (...args: Args) => Result) {
  const current = useRef(callback);
  useLayoutEffect(() => {
    current.current = callback;
  }, [callback]);
  return useCallback((...args: Args) => current.current(...args), []);
}
