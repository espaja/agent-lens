import { useEffect, type DependencyList, type EffectCallback } from "react";

// Only a committed reader may consume a one-shot route response. React can
// discard its first setup before the next microtask (including Strict Mode).
// Keep cleanup synchronous once the read has started, even on fast navigation.
export function useReadEffect(read: EffectCallback, dependencies: DependencyList) {
  useEffect(() => {
    let current = true;
    let dispose: ReturnType<EffectCallback>;
    queueMicrotask(() => {
      if (current) dispose = read();
    });
    return () => {
      current = false;
      dispose?.();
    };
  }, dependencies);
}
