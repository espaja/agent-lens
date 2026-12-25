import { useState } from "react";
import { ApiError, saveHook } from "../../api/client";
import { useLocale } from "../../i18n/locale";
import type { ManagedHookEntry } from "../../types/lens";

export function HookEditor({ hook, reload }: { hook: ManagedHookEntry; reload: () => Promise<void> }) {
  const zh = useLocale() === "zh-CN";
  const [draft, setDraft] = useState(hook.command ?? "");
  const [mode, setMode] = useState<"read" | "edit" | "review" | "saving">("read");
  const [backup, setBackup] = useState("");
  const [error, setError] = useState("");
  async function save() {
    if (!hook.location || !hook.command || mode !== "review") return;
    setMode("saving");
    try {
      const result = await saveHook({
        path: hook.filePath,
        location: hook.location,
        previous: hook.command,
        command: draft,
        name: hook.name,
        eventName: hook.eventName,
        matcher: hook.matcher,
        confirmed: true,
      });
      setBackup(result.backupPath);
      setMode("read");
      await reload();
    } catch (err) {
      setMode("edit");
      setError(
        err instanceof ApiError && err.status === 409
          ? zh
            ? "配置已变化，请刷新后再编辑。"
            : "The hook changed on disk. Refresh before editing."
          : zh
            ? "未能保存，请检查文件权限。"
            : "Could not save. Check file permissions.",
      );
    }
  }
  const readonly = hook.readOnly || !hook.location || !hook.command;
  return (
    <div className="br-hook">
      <div className="br-hook-source">
        {hook.agent} · {hook.eventName} · {hook.workspaceLabel}
      </div>
      {mode !== "edit" && (
        <pre className="manage-hook-cmd">
          {hook.command || hook.commandSummary || (zh ? "非命令 Hook" : "Non-command hook")}
        </pre>
      )}
      {mode === "edit" && (
        <textarea
          aria-label={zh ? "Hook 命令" : "Hook command"}
          rows={4}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
        />
      )}
      {(mode === "review" || mode === "saving") && (
        <>
          <strong>{zh ? "替换为" : "Replace with"}</strong>
          <pre className="manage-hook-cmd">{draft}</pre>
          <p>
            {zh
              ? "将备份并更新上方配置文件。命令会在对应事件触发时由 Agent 执行。"
              : "Backread will back up and update the file above. The agent can run this command when the event fires."}
          </p>
        </>
      )}
      {error && <p role="alert">{error}</p>}
      {backup && (
        <p role="status">
          {zh ? "已保存。备份位置 " : "Saved. Backup at "}
          {backup}
        </p>
      )}
      <div className="br-hook-actions">
        {readonly ? (
          <span>{zh ? "只读" : "Read only"}</span>
        ) : mode === "read" ? (
          <button
            className="wb-btn-ghost"
            onClick={() => {
              setDraft(hook.command ?? "");
              setBackup("");
              setMode("edit");
            }}
          >
            {zh ? "编辑命令" : "Edit command"}
          </button>
        ) : (
          <>
            <button
              className="wb-btn-ghost"
              disabled={mode === "saving"}
              onClick={() => {
                setMode("read");
                setError("");
              }}
            >
              {zh ? "取消" : "Cancel"}
            </button>
            {mode === "edit" ? (
              <button
                className="pb-action-btn"
                disabled={!draft.trim() || draft === hook.command}
                onClick={() => {
                  setMode("review");
                  setError("");
                }}
              >
                {zh ? "预览更改" : "Review change"}
              </button>
            ) : (
              <button className="pb-action-btn" disabled={mode === "saving"} onClick={() => void save()}>
                {zh ? "确认备份并保存" : "Back up and save"}
              </button>
            )}
          </>
        )}
      </div>
    </div>
  );
}
