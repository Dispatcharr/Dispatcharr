import { useLayoutEffect, useRef, useState } from 'react';

// Observe the pane, not the viewport, so splitter and sidebar changes adapt too.
export default function useContainerWidth() {
  const ref = useRef(null);
  const [width, setWidth] = useState(Infinity);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    // Resolve the initial layout before paint, not in a deferred observer frame.
    const initialWidth = element.getBoundingClientRect().width;
    if (initialWidth > 0) setWidth(initialWidth);
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width > 0) setWidth(entry.contentRect.width);
    });
    observer.observe(element);
    return () => {
      observer.disconnect();
    };
  }, []);
  return [ref, width];
}
