import { useMemo, type ReactNode } from "react";
import type { Annotation, ReadingLayout, ReadingNode } from "../utils/readingLayout";
import { useReadingLocale } from "./RecentWork";

type Host = {
  renderFact: (path: string, text: string, note?: Annotation) => ReactNode;
  fields: Record<string, string>;
  layout: ReadingLayout;
};

export default function ReadingSurface({ layout, fields, renderFact }: Host) {
  const zh = useReadingLocale() === "zh-CN";
  const { components } = layout.updateComponents;

  const nodeMap = useMemo(() => {
    const map = new Map<string, ReadingNode>();
    for (let i = 0; i < components.length; i++) {
      const node = components[i];
      if (map.has(node.id)) return null;
      map.set(node.id, node);
    }
    return map;
  }, [components]);

  if (!nodeMap || !nodeMap.has("root")) {
    throw new Error("Incomplete reading surface");
  }

  const visited = new Set<string>();
  const renderedSlots = new Set<string>();

  const renderNode = (id: string, depth: number): ReactNode => {
    if (depth > 8 || visited.has(id)) {
      throw new Error("Incomplete reading surface");
    }
    const node = nodeMap.get(id);
    if (!node) {
      throw new Error("Incomplete reading surface");
    }
    visited.add(id);

    if (node.component === "Fact") {
      const slot = node.text["@path"].slice(1);
      if (!Object.prototype.hasOwnProperty.call(fields, slot)) {
        throw new Error("Incomplete reading surface");
      }
      renderedSlots.add(slot);
      return renderFact(slot, fields[slot], { cue: node.cue, marks: node.marks });
    }

    const body = node.children.map((childId, index) => (
      <div className="story-child" key={childId}>
        {node.component === "Steps" && (
          <span className="story-step" aria-hidden="true">
            {index + 1}
          </span>
        )}
        {renderNode(childId, depth + 1)}
      </div>
    ));

    if (node.component === "Fold") {
      return (
        <details className="story-fold">
          <summary>{zh ? "查看经过" : "How it unfolded"}</summary>
          {body}
        </details>
      );
    }

    return <div className={"story-" + node.component}>{body}</div>;
  };

  const tree = renderNode("root", 0);
  const fieldKeys = Object.keys(fields);
  if (renderedSlots.size !== fieldKeys.length || visited.size !== nodeMap.size) {
    throw new Error("Incomplete reading surface");
  }

  return <div data-reading-renderer="a2ui-1.0">{tree}</div>;
}
