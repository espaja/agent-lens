import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Check, Copy, SlidersHorizontal, Trash2, X } from "lucide-react";
import { t, useLocale, type Locale } from "../i18n/locale";
import type { MatterPlaybookItem, MatterProfileItem, MatterTraceItem } from "../types/matters";
import { useDialogSurface } from "./ui/useDialogSurface";

type Props = {
  matter: MatterProfileItem;
  review?: MatterTraceItem;
  source: ReactNode;
  date: string;
  playbooks?: MatterPlaybookItem[];
  playbooksDir?: string;
  mockState?: string | null;
  busy?: boolean;
  onSaveDefaultPlaybook?: (playbookId: string) => Promise<void> | void;
  onSaveCustomPlaybook?: (payload: {
    slug: string;
    title: string;
    summary?: string;
    prompt: string;
  }) => Promise<MatterPlaybookItem | null>;
  onDeleteCustomPlaybook?: (slug: string) => Promise<void>;
};

const DEFAULT_PLAYBOOK_ID = "builtin:default";

function formatLinkStatus(
  statusGate: string,
  outcome: string | null,
  locale: Locale,
): string {
  if (statusGate === "resolved") {
    if (outcome === "achieved") return t("matters.status.completed", undefined, locale);
    if (outcome === "falsified") return t("matters.status.ruledOut", undefined, locale);
    return t("matters.status.archived", undefined, locale);
  }
  if (statusGate === "proposed") return t("matters.status.suggested", undefined, locale);
  return t("matters.status.inProgress", undefined, locale);
}

function PlaybookManagerDialog({
  open,
  onClose,
  playbooks,
  playbooksDir,
  mockState,
  onSave,
  onDelete,
  onPick,
}: {
  open: boolean;
  onClose: () => void;
  playbooks: MatterPlaybookItem[];
  playbooksDir: string;
  mockState?: string | null;
  onSave?: (payload: {
    slug: string;
    title: string;
    summary?: string;
    prompt: string;
  }) => Promise<MatterPlaybookItem | null>;
  onDelete?: (slug: string) => Promise<void>;
  onPick: (playbookId: string) => void;
}) {
  const locale = useLocale();
  const initialFocusRef = useRef<HTMLButtonElement | null>(null);
  const { surfaceRef, backdropProps } = useDialogSurface<HTMLDivElement>({
    open,
    onClose,
    initialFocusRef,
  });

  const [editing, setEditing] = useState(false);
  const [slug, setSlug] = useState("");
  const [title, setTitle] = useState("");
  const [summary, setSummary] = useState("");
  const [prompt, setPrompt] = useState("");
  const [saving, setSaving] = useState(false);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setEditing(false);
      setErrMsg(null);
    }
  }, [open]);

  if (!open) return null;

  const startNew = () => {
    setSlug("");
    setTitle("");
    setSummary("");
    setPrompt("");
    setErrMsg(null);
    setEditing(true);
  };

  const startDuplicate = (pb: MatterPlaybookItem) => {
    const baseSlug = `${pb.slug}-custom`.replace(/[^a-z0-9_-]+/g, "-").slice(0, 44);
    setSlug(baseSlug);
    setTitle(`${pb.title[locale]} (Custom)`);
    setSummary(pb.summary[locale]);
    setPrompt(pb.prompt[locale]);
    setErrMsg(null);
    setEditing(true);
  };

  const startEdit = (pb: MatterPlaybookItem) => {
    setSlug(pb.slug);
    setTitle(pb.title[locale]);
    setSummary(pb.summary[locale]);
    setPrompt(pb.prompt[locale]);
    setErrMsg(null);
    setEditing(true);
  };

  const handleSave = async (e: FormEvent) => {
    e.preventDefault();
    if (!onSave || mockState) return;
    setSaving(true);
    setErrMsg(null);
    try {
      const saved = await onSave({
        slug: slug.trim(),
        title: title.trim(),
        summary: summary.trim(),
        prompt: prompt.trim(),
      });
      if (saved) {
        onPick(saved.id);
        setEditing(false);
      }
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : t("matters.error.save", undefined, locale));
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (pbSlug: string) => {
    if (!onDelete || mockState) return;
    setSaving(true);
    setErrMsg(null);
    try {
      await onDelete(pbSlug);
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : t("matters.error.save", undefined, locale));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="mt-dialog-backdrop" {...backdropProps}>
      <div
        ref={surfaceRef}
        className="mt-dialog-surface"
        role="dialog"
        aria-modal="true"
        aria-labelledby="mt-playbook-dialog-title"
        tabIndex={-1}
        data-slot="playbook-manager-dialog"
      >
        <div className="mt-dialog-head">
          <div>
            <h2 id="mt-playbook-dialog-title" className="mt-dialog-title">
              {t("matters.playbook.dialogTitle", undefined, locale)}
            </h2>
            <p className="mt-flat-sub">{t("matters.playbook.dialogHint", undefined, locale)}</p>
          </div>
          <button
            ref={initialFocusRef}
            type="button"
            className="mt-circle-btn"
            aria-label={t("common.action.cancel", undefined, locale)}
            onClick={onClose}
          >
            <X size={16} aria-hidden="true" />
          </button>
        </div>

        {errMsg && (
          <div className="mt-notice is-error" role="alert">
            <span>{errMsg}</span>
          </div>
        )}

        {editing ? (
          <form className="mt-customize-form" onSubmit={(e) => void handleSave(e)}>
            <div className="mt-field-grid">
              <label className="mt-field">
                <span className="mt-field-label">{t("matters.playbook.fieldSlug", undefined, locale)}</span>
                <input
                  type="text"
                  className="mt-field-input"
                  required
                  value={slug}
                  onChange={(e) => setSlug(e.target.value)}
                  placeholder="my-feynman-loop"
                />
              </label>
              <label className="mt-field">
                <span className="mt-field-label">{t("matters.playbook.fieldTitle", undefined, locale)}</span>
                <input
                  type="text"
                  className="mt-field-input"
                  required
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder={locale === "zh-CN" ? "例如：论文反拷问模式" : "e.g. Paper grill mode"}
                />
              </label>
            </div>
            <label className="mt-field">
              <span className="mt-field-label">{t("matters.playbook.fieldSummary", undefined, locale)}</span>
              <input
                type="text"
                className="mt-field-input"
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
              />
            </label>
            <label className="mt-field">
              <span className="mt-field-label">{t("matters.playbook.fieldPrompt", undefined, locale)}</span>
              <textarea
                className="mt-field-textarea mt-playbook-textarea"
                required
                rows={7}
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
                placeholder={t("matters.playbook.promptPlaceholder", undefined, locale)}
              />
            </label>
            <div className="mt-customize-actions">
              <button type="button" className="mt-btn" onClick={() => setEditing(false)}>
                {t("common.action.cancel", undefined, locale)}
              </button>
              <button
                type="submit"
                className="mt-btn mt-btn-primary"
                disabled={saving || Boolean(mockState) || !slug.trim() || !title.trim() || !prompt.trim()}
              >
                {t("matters.playbook.saveBtn", undefined, locale)}
              </button>
            </div>
          </form>
        ) : (
          <div className="mt-dialog-body">
            <div className="mt-section-head">
              {playbooksDir ? (
                <span className="mt-flat-sub">
                  {t("matters.playbook.customDir", undefined, locale)}: <code>{playbooksDir}</code>
                </span>
              ) : (
                <span />
              )}
              {!mockState && onSave && (
                <button
                  type="button"
                  className="mt-btn mt-btn-primary"
                  data-action="new-custom-playbook"
                  onClick={startNew}
                >
                  {t("matters.playbook.newBtn", undefined, locale)}
                </button>
              )}
            </div>

            <div className="mt-flat-list mt-playbook-list">
              {playbooks
                .filter((pb) => pb.id !== DEFAULT_PLAYBOOK_ID)
                .map((pb) => (
                  <div key={pb.id} className="mt-flat-item">
                    <div className="mt-flat-row">
                      <div className="mt-flat-text">
                        <span className="mt-flat-title">
                          {pb.title[locale]}{" "}
                          <span className="mt-live-badge">
                            {pb.source === "custom"
                              ? t("matters.playbook.groupCustom", undefined, locale)
                              : pb.source === "skill"
                                ? t("matters.playbook.groupSkill", undefined, locale)
                                : t("matters.playbook.groupBuiltin", undefined, locale)}
                          </span>
                        </span>
                        {pb.summary[locale] && <p className="mt-flat-sub">{pb.summary[locale]}</p>}
                      </div>
                      <div className="mt-flat-right">
                        {pb.editable && !mockState ? (
                          <>
                            <button type="button" className="mt-btn" onClick={() => startEdit(pb)}>
                              {t("matters.playbook.editBtn", undefined, locale)}
                            </button>
                            {onDelete && (
                              <button
                                type="button"
                                className="mt-circle-btn"
                                aria-label={t("matters.playbook.deleteBtn", undefined, locale)}
                                disabled={saving}
                                onClick={() => void handleDelete(pb.slug)}
                              >
                                <Trash2 size={14} aria-hidden="true" />
                              </button>
                            )}
                          </>
                        ) : !mockState && onSave ? (
                          <button type="button" className="mt-btn" onClick={() => startDuplicate(pb)}>
                            {t("matters.playbook.duplicateBtn", undefined, locale)}
                          </button>
                        ) : null}
                      </div>
                    </div>
                  </div>
                ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export function MatterBrief({
  matter,
  review,
  source,
  date,
  playbooks = [],
  playbooksDir = "",
  mockState,
  busy = false,
  onSaveDefaultPlaybook,
  onSaveCustomPlaybook,
  onDeleteCustomPlaybook,
}: Props) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [preview, setPreview] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState("");
  const [failed, setFailed] = useState(false);
  const [selectedPlaybookId, setSelectedPlaybookId] = useState<string>(
    matter.playbookId || DEFAULT_PLAYBOOK_ID,
  );
  const [managerOpen, setManagerOpen] = useState(false);

  useEffect(() => {
    setSelectedPlaybookId(matter.playbookId || DEFAULT_PLAYBOOK_ID);
  }, [matter.id, matter.playbookId]);

  const activePlaybook = useMemo(
    () => playbooks.find((pb) => pb.id === selectedPlaybookId) || playbooks[0] || null,
    [playbooks, selectedPlaybookId],
  );

  const groupedPlaybooks = useMemo(() => {
    const builtin = playbooks.filter((pb) => pb.source === "builtin");
    const custom = playbooks.filter((pb) => pb.source === "custom");
    const skills = playbooks.filter((pb) => pb.source === "skill");
    return { builtin, custom, skills };
  }, [playbooks]);

  const points = review?.summary.split("\n").filter(Boolean) || [];
  const handoff = useMemo(() => {
    const fields = [
      [zh ? "进展" : "Progress", matter.currentBrief],
      [zh ? "阻碍" : "Blocker", matter.hasOpenBlocker && matter.latestBlockerSummary],
      [zh ? "等待" : "Waiting for", matter.wakeCondition],
      [zh ? "下一步" : "Next", matter.statusGate !== "resolved" && matter.nextAction],
      [zh ? "完成标准" : "Done when", matter.doneWhen],
    ];
    const links = matter.links || [];
    const prereqs = links.filter((l) => l.relation === "prereq" && l.direction === "outgoing");
    const supports = links.filter((l) => l.relation === "supports" && l.direction === "outgoing");
    const related = links.filter((l) => l.relation === "related");

    const lines: string[] = [
      matter.displayTitle,
      ...fields.filter(([, value]) => value).map(([label, value]) => `${label} · ${value}`),
    ];

    if (prereqs.length > 0) {
      lines.push(
        (zh ? "先修基础：" : "Prerequisites: ") +
          prereqs
            .map(
              (l) =>
                `${l.targetTitle} (${formatLinkStatus(l.targetStatusGate, l.targetOutcome, locale)})`,
            )
            .join("; "),
      );
    }
    if (supports.length > 0) {
      lines.push(
        (zh ? "支撑目标：" : "Supports: ") + supports.map((l) => l.targetTitle).join("; "),
      );
    }
    if (related.length > 0) {
      lines.push(
        (zh ? "相关主题：" : "Related: ") + related.map((l) => l.targetTitle).join("; "),
      );
    }
    if (matter.recentDeadEnds && matter.recentDeadEnds.length > 0) {
      lines.push(zh ? "已排除/历史盲区：" : "Ruled out / past blind spots:");
      for (const de of matter.recentDeadEnds) {
        lines.push(`• ${de.summary}`);
      }
    }
    if (points.length) {
      lines.push((zh ? "记录于 " : "Recorded ") + date);
      for (const p of points) {
        lines.push(`• ${p}`);
      }
    }
    if (review?.rawRef) {
      lines.push((zh ? "来源 " : "Source ") + review.rawRef);
    }
    const promptText = activePlaybook?.prompt?.[locale]?.trim() || "";
    if (promptText) {
      lines.push("");
      lines.push(
        zh
          ? `--- 执行方法论（${activePlaybook?.title[locale] || ""}）---`
          : `--- Method (${activePlaybook?.title[locale] || ""}) ---`,
      );
      lines.push(promptText);
    }
    return lines.join("\n");
  }, [matter, review, date, points, zh, locale, activePlaybook]);

  const savedPlaybookId = matter.playbookId || DEFAULT_PLAYBOOK_ID;
  const playbookDirty = selectedPlaybookId !== savedPlaybookId;
  const boundPlaybook = useMemo(
    () =>
      matter.playbookId && matter.playbookId !== DEFAULT_PLAYBOOK_ID
        ? playbooks.find((pb) => pb.id === matter.playbookId) || null
        : null,
    [matter.playbookId, playbooks],
  );

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(handoff);
      setCopied(handoff);
      setFailed(false);
    } catch {
      setFailed(true);
    }
  };

  return (
    <>
      <div className="mt-hero-meta-row">
        <button
          type="button"
          className="mt-btn"
          data-action="toggle-handoff-preview"
          aria-expanded={preview}
          onClick={() => {
            setPreview(!preview);
            setFailed(false);
            setCopied("");
          }}
        >
          {preview ? <X size={14} /> : <Copy size={14} />}
          {preview ? (zh ? "收起交接内容" : "Close handoff") : zh ? "生成交接内容" : "Prepare handoff"}
        </button>
        {boundPlaybook && (
          <span className="mt-live-badge" data-slot="matter-bound-playbook">
            {boundPlaybook.title[locale]}
          </span>
        )}
        {matter.linkedSessionCount > 0 && (
          <span className="mt-live-badge">
            {zh
              ? `${matter.linkedSessionCount} 个关联会话`
              : `${matter.linkedSessionCount} linked session${matter.linkedSessionCount === 1 ? "" : "s"}`}
          </span>
        )}
      </div>
      {preview && (
        <div className="mt-handoff-preview" data-slot="matter-handoff-preview">
          {playbooks.length > 0 && (
            <div className="mt-playbook-bar">
              <label className="mt-playbook-select-wrap">
                <span className="mt-field-label">{t("matters.playbook.label", undefined, locale)}</span>
                <select
                  className="mt-assign-select mt-playbook-select"
                  data-slot="handoff-playbook-select"
                  value={selectedPlaybookId}
                  onChange={(e) => {
                    setSelectedPlaybookId(e.target.value);
                    setCopied("");
                  }}
                >
                  {groupedPlaybooks.builtin.length > 0 && (
                    <optgroup label={t("matters.playbook.groupBuiltin", undefined, locale)}>
                      {groupedPlaybooks.builtin.map((pb) => (
                        <option key={pb.id} value={pb.id}>
                          {pb.title[locale]}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {groupedPlaybooks.custom.length > 0 && (
                    <optgroup label={t("matters.playbook.groupCustom", undefined, locale)}>
                      {groupedPlaybooks.custom.map((pb) => (
                        <option key={pb.id} value={pb.id}>
                          {pb.title[locale]}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {groupedPlaybooks.skills.length > 0 && (
                    <optgroup label={t("matters.playbook.groupSkill", undefined, locale)}>
                      {groupedPlaybooks.skills.map((pb) => (
                        <option key={pb.id} value={pb.id}>
                          {pb.title[locale]}
                        </option>
                      ))}
                    </optgroup>
                  )}
                </select>
              </label>
              <div className="mt-playbook-actions">
                {onSaveDefaultPlaybook && !mockState && playbookDirty && (
                  <button
                    type="button"
                    className="mt-btn"
                    data-action="save-default-playbook"
                    disabled={busy}
                    onClick={() => void onSaveDefaultPlaybook(selectedPlaybookId)}
                  >
                    {t("matters.playbook.setDefault", undefined, locale)}
                  </button>
                )}
                <button
                  type="button"
                  className="mt-btn mt-btn-quiet"
                  data-action="open-playbook-manager"
                  onClick={() => setManagerOpen(true)}
                >
                  <SlidersHorizontal size={13} aria-hidden="true" />
                  <span>{t("matters.playbook.manage", undefined, locale)}</span>
                </button>
              </div>
            </div>
          )}
          {activePlaybook?.summary[locale] && (
            <p className="mt-flat-sub">{activePlaybook.summary[locale]}</p>
          )}
          <textarea
            aria-label={zh ? "交接内容" : "Handoff"}
            readOnly
            rows={activePlaybook?.prompt[locale] ? 11 : 7}
            value={handoff}
            onFocus={(e) => e.target.select()}
          />
          <button className="mt-btn mt-btn-primary" type="button" onClick={() => void copy()}>
            {copied === handoff ? <Check size={14} /> : <Copy size={14} />}
            {copied === handoff ? (zh ? "已复制" : "Copied") : zh ? "复制到剪贴板" : "Copy handoff"}
          </button>
          {failed && (
            <span role="alert">
              {zh ? "请选中上方文字手动复制。" : "Select the text above and copy it manually."}
            </span>
          )}
        </div>
      )}
      <PlaybookManagerDialog
        open={managerOpen}
        onClose={() => setManagerOpen(false)}
        playbooks={playbooks}
        playbooksDir={playbooksDir}
        mockState={mockState}
        onSave={onSaveCustomPlaybook}
        onDelete={onDeleteCustomPlaybook}
        onPick={(id) => setSelectedPlaybookId(id)}
      />
      {review && (
        <section className="mt-review">
          <div className="mt-section-head">
            <h2 className="mt-section-heading">{zh ? "已记录的结论" : "Recorded findings"}</h2>
            <span>{date}</span>
          </div>
          <ul>
            {points.slice(0, expanded ? points.length : 2).map((p, i) => (
              <li key={i}>{p}</li>
            ))}
          </ul>
          <div className="mt-hero-meta-row">
            {points.length > 2 && (
              <button
                className="mt-btn mt-btn-quiet"
                type="button"
                aria-expanded={expanded}
                onClick={() => setExpanded(!expanded)}
              >
                {expanded
                  ? zh
                    ? "收起"
                    : "Show less"
                  : zh
                    ? `展开其余 ${points.length - 2} 条`
                    : `Show ${points.length - 2} more`}
              </button>
            )}
            {source}
          </div>
        </section>
      )}
    </>
  );
}

export function HistoryFilter({
  traces,
  onSelect,
  value,
}: {
  traces: MatterTraceItem[];
  onSelect: (value: string) => void;
  value: string;
}) {
  const zh = useLocale() === "zh-CN";
  const options = [
    ["", zh ? "概览" : "Overview"],
    ["progress", zh ? "进展" : "Progress"],
    ["intent", zh ? "目标" : "Goals"],
    ["blocker", zh ? "阻碍" : "Blockers"],
    ["dead_end", zh ? "已排除" : "Ruled out"],
    ["context", zh ? "背景" : "Context"],
    ["grounding", zh ? "依据" : "Evidence"],
  ];
  if (traces.length < 4) return null;
  return (
    <div className="mt-history-filter">
      {options.map(([key, label]) => {
        const count = traces.filter((t) => t.kind === key).length;
        if (key && !count) return null;
        return (
          <button
            key={key}
            type="button"
            className={`mt-mode-pill${value === key ? " is-active" : ""}`}
            aria-pressed={value === key}
            onClick={() => onSelect(key)}
          >
            {label}
            {key && " " + count}
          </button>
        );
      })}
    </div>
  );
}
