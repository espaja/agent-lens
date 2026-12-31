import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";
import { useLocale } from "../i18n/locale";

// Brief localized descriptions for common tools. A different local definition
// with the same name takes precedence over the glossary.
const glossary = new Map<string, [RegExp, string, string]>([
  [
    "playwright",
    [
      /browser/i,
      "让浏览器按步骤操作网页，验证交互、填写表单并截图。",
      "Automates a browser to test interactions, fill forms and capture screenshots.",
    ],
  ],
  [
    "cua-driver",
    [
      /gui|native app/i,
      "读取桌面应用里的界面元素，操作窗口、菜单和按钮。",
      "Reads and operates windows, menus and controls in desktop apps.",
    ],
  ],
  [
    "visualize",
    [
      /visualiz/i,
      "把数据或过程做成交互图表、演示和可调节的小工具。",
      "Turns data and processes into interactive charts, demos and controls.",
    ],
  ],
  [
    "video-understanding",
    [
      /video/i,
      "分析视频中的画面和内容，定位关键片段并回答问题。",
      "Analyzes video content and locates relevant moments.",
    ],
  ],
  [
    "colab-operator",
    [
      /colab/i,
      "管理 Google Colab 运行环境，在远程机器上运行代码。",
      "Manages Google Colab runtimes and runs code on remote machines.",
    ],
  ],
  [
    "openai-docs",
    [
      /openai|codex/i,
      "查阅 OpenAI 官方资料，核对产品功能、模型和 API 用法。",
      "Looks up product, model and API information in OpenAI’s documentation.",
    ],
  ],
  [
    "plugin-management",
    [/plugin/i, "查找合适的插件，协助安装和配置连接。", "Finds plugins and helps install and connect them."],
  ],
  [
    "imagegen",
    [
      /image/i,
      "根据文字或参考图生成图片，也能修改现有图片。",
      "Creates and edits images from instructions and references.",
    ],
  ],
  [
    "skill-creator",
    [/skill/i, "创建、整理和改进可复用的技能说明。", "Creates and improves reusable skill instructions."],
  ],
  [
    "skill-installer",
    [/skill/i, "从技能目录或代码仓库安装技能。", "Installs skills from a catalog or a source repository."],
  ],
  [
    "pdf",
    [/pdf/i, "读取、生成和检查 PDF 的内容与版式。", "Reads, produces and checks the layout of PDF files."],
  ],
]);

function describe(name: string, local: string | undefined, zh: boolean) {
  if (typeof local !== "string") local = undefined;
  const known = glossary.get(name.toLowerCase());
  if (known && (!local || known[0].test(local))) return known[zh ? 1 : 2];
  if (!local) return zh ? "未找到对应的技能说明。" : "No matching skill description was found.";
  if (local.length < 160) return local;
  const firstSentence = local.match(/^.{18,150}?[.!?。！？](?:\s|$)/u)?.[0];
  return firstSentence?.trim() || local.trimEnd() + "…";
}

type Props = { name: string; description?: string; evidence: string; onInspect?: () => void };

export function SkillHint({ name, description, evidence, onInspect }: Props) {
  const zh = useLocale() === "zh-CN";
  const id = useId();
  const anchor = useRef<HTMLButtonElement>(null);
  const bubble = useRef<HTMLDivElement>(null);
  const delay = useRef<number | undefined>(undefined);
  const [open, show] = useState(false);

  function schedule(value: boolean, wait = 0) {
    window.clearTimeout(delay.current);
    if (bubble.current) bubble.current.toggleAttribute("data-leaving", !value && wait > 0);
    if (!wait) show(value);
    else delay.current = window.setTimeout(() => show(value), wait);
  }

  useEffect(() => () => window.clearTimeout(delay.current), []);
  useLayoutEffect(() => {
    if (!open) return;
    const button = anchor.current;
    const tip = bubble.current;
    if (!button || !tip) return;
    const position = () => {
      const rect = button.getBoundingClientRect();
      if (!rect.width || rect.bottom <= 0 || rect.top >= innerHeight) {
        schedule(false);
        return;
      }
      // Keep the explanation in the skills column so the exchange stays readable.
      const list = button.closest(".review-skill-list")?.getBoundingClientRect();
      tip.style.maxWidth = list ? list.width + "px" : "";
      const space = 9;
      const edge = button.closest(".mt-detail-scroll")?.getBoundingClientRect().top ?? 0;
      const above = rect.top >= tip.offsetHeight + space + edge;
      const y = above ? rect.top - tip.offsetHeight - space : rect.bottom + space;
      const center = rect.left + (rect.width - tip.offsetWidth) / 2;
      const x = list ? Math.max(list.left, Math.min(center, list.right - tip.offsetWidth)) : center;
      tip.style.left = Math.max(12, Math.min(x, innerWidth - tip.offsetWidth - 12)) + "px";
      tip.style.top = Math.max(12, Math.min(y, innerHeight - tip.offsetHeight - 12)) + "px";
      tip.dataset.side = above ? "top" : "bottom";
    };
    position();
    const dismissOutside = (event: Event) => {
      if (!button.contains(event.target as Node) && !tip.contains(event.target as Node)) schedule(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      if (tip.contains(document.activeElement)) button.focus({ preventScroll: true });
      schedule(false);
    };
    const onScroll = () => (button.matches(":focus-visible") ? position() : schedule(false));
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", position);
    document.addEventListener("pointerdown", dismissOutside, true);
    document.addEventListener("keydown", escape, true);
    return () => {
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", position);
      document.removeEventListener("pointerdown", dismissOutside, true);
      document.removeEventListener("keydown", escape, true);
    };
  }, [open, name, zh, description, evidence]);

  return (
    <>
      <button
        type="button"
        className="review-skill-name"
        ref={anchor}
        dir="auto"
        aria-describedby={open ? id : undefined}
        onFocus={(event) => {
          if (event.currentTarget.matches(":focus-visible")) schedule(true);
        }}
        onBlur={(e) => {
          if (!bubble.current?.contains(e.relatedTarget)) schedule(false);
        }}
        onPointerEnter={(e) => {
          if (e.pointerType !== "touch") schedule(true, 155);
        }}
        onPointerLeave={(e) => {
          if (e.pointerType !== "touch") schedule(false, 115);
        }}
        onClick={() => schedule(true)}
      >
        {name}
      </button>
      {open && (
        <div
          ref={bubble}
          className="review-skill-hint"
          onPointerEnter={() => schedule(true)}
          onPointerLeave={(e) => {
            if (e.pointerType !== "touch") schedule(false, 115);
          }}
          onBlur={(e) => {
            if (e.relatedTarget !== anchor.current) schedule(false);
          }}
        >
          <div id={id} role="tooltip">
            <strong dir="auto">{name}</strong>
            <p dir="auto">{describe(name, description, zh)}</p>
            {evidence && <small>{evidence}</small>}
          </div>
          {onInspect && (
            <button
              type="button"
              className="review-hint-run"
              onClick={() => {
                anchor.current?.focus({ preventScroll: true });
                schedule(false);
                onInspect();
              }}
            >
              {zh ? "查看相关记录" : "View matching runs"}
              <ChevronRight size={14} aria-hidden="true" />
            </button>
          )}
        </div>
      )}
    </>
  );
}
