import { createContext, useContext, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { A2uiSurface, createComponentImplementation } from "@a2ui/react";
import { Catalog, CommonSchemas as C, MessageProcessor } from "@a2ui/web_core/v1_0";
import { z } from "zod";
import { annotation, type Annotation, type ReadingLayout } from "../utils/readingLayout";
import { useReadingLocale } from "./RecentWork";

type Host = {
  renderFact: (path: string, text: string, note?: Annotation) => ReactNode;
  fields: Record<string, string>;
  layout: ReadingLayout;
};
const Render = createContext<Host["renderFact"]>(() => null);
const fact = createComponentImplementation(
  {
    name: "Fact",
    schema: z.object({ text: C.DynamicString, slot: z.string(), ...annotation }).strict(),
  },
  ({ props }) => {
    const render = useContext(Render);
    return (
      <>{render(String(props.slot), String(props.text ?? ""), { cue: props.cue, marks: props.marks })}</>
    );
  },
);

const containers = ["Stack", "Compare", "Steps", "Timeline", "Fold"].map((name) =>
  createComponentImplementation(
    {
      name,
      schema: z.object({ children: C.ChildList }).strict(),
    },
    ({ props, buildChild }) => {
      const zh = useReadingLocale() === "zh-CN";
      const body = props.children.map((child, index) => (
        <div className="story-child" key={typeof child === "string" ? child : child.id}>
          {name === "Steps" && (
            <span className="story-step" aria-hidden="true">
              {index + 1}
            </span>
          )}
          {typeof child === "string" ? buildChild(child) : buildChild(child.id, child.basePath)}
        </div>
      ));
      return name === "Fold" ? (
        <details className="story-fold">
          <summary>{zh ? "查看经过" : "How it unfolded"}</summary>
          {body}
        </details>
      ) : (
        <div className={"story-" + name}>{body}</div>
      );
    },
  ),
);

const catalog = new Catalog("https://backread.invalid/reading/v1.json", "1.0", [...containers, fact], []);

export default function ReadingSurface({ layout, fields, renderFact }: Host) {
  const { surfaceId, components } = layout.updateComponents;
  const host = useRef<HTMLDivElement>(null);
  const [incomplete, setIncomplete] = useState(false);
  const processor = useMemo(() => {
    const next = new MessageProcessor([catalog]);
    next.processMessages([
      { version: "1.0", createSurface: { surfaceId, catalogId: catalog.id } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId,
          components: components.map((node) =>
            node.component === "Fact"
              ? { ...node, slot: node.text["@path"].slice(1) }
              : { ...node, children: [...node.children] },
          ),
        },
      },
    ]);
    return next;
  }, [components, surfaceId]);
  useLayoutEffect(() => {
    processor.processMessages([{ version: "1.0", updateDataModel: { surfaceId, path: "/", value: fields } }]);
  }, [fields, processor, surfaceId]);
  const surface = processor.model.surfacesMap.get(surfaceId);
  useLayoutEffect(() => {
    // A missing child binding can render a host with no content and no exception.
    // In that case the reader must still get the entire text.
    const timer = window.setTimeout(() => {
      const facts = [...(host.current?.querySelectorAll<HTMLElement>("[data-fact]") ?? [])];
      const resolved = new Map(facts.map((el) => [el.dataset.fact, el.querySelector("p")?.textContent]));
      if (Object.entries(fields).some(([key, value]) => resolved.get(key) !== value)) setIncomplete(true);
    }, 500);
    return () => window.clearTimeout(timer);
  }, [fields, processor]);
  if (!surface || incomplete) throw new Error("Incomplete reading surface");
  return (
    <Render.Provider value={renderFact}>
      <div ref={host} data-reading-renderer="a2ui-1.0">
        <A2uiSurface surface={surface} />
      </div>
    </Render.Provider>
  );
}
