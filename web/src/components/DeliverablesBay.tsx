import type { ReactNode } from "react";
import { t, useLocale } from "../i18n/locale";
import type { DeliverableWafer, ModifiedFileItem } from "../types/lens";

export interface DeliverablesBayProps {
  turnIds?: Set<number>;
  onTurn?: (index: number) => void;
  deliverables?: DeliverableWafer[];
  filesModified?: ModifiedFileItem[];
  onInspectFile: (relPath: string, fullPath?: string) => void;
}

interface FileRowItem {
  key: string;
  displayPath: string;
  relPath: string;
  fullPath?: string;
  actor: string;
  addLines: number;
  delLines: number;
  editCount: number;
  isArtifact: boolean;
}

export function FileWithTurns({ path, indices, turnIds, onTurn, children }: {
  path: string; indices?: number[]; turnIds?: Set<number>; onTurn?: (index:number) => void; children: ReactNode;
}) {
  const zh = useLocale() === "zh-CN";
  const available = indices?.filter(n => turnIds?.has(n)) ?? [];
  if (!available.length || !onTurn) return children;
  const label = (zh ? "查看涉及此文件的轮次 " : "Show turns involving ") + path;
  return <div className="sw-file-turns">
    {children}
    {available.length === 1 ?
      <button type="button" className="mt-btn" aria-label={label+" #"+available[0]} onClick={() => onTurn(available[0])}>
        #{available[0]}
      </button> :
      <select value="" aria-label={label} onChange={e => onTurn(Number(e.target.value))}>
        <option value="" disabled>{zh ? available.length+" 轮" : available.length+" turns"}</option>
        {available.map(n => <option key={n} value={n}>#{n}</option>)}
      </select>}
  </div>;
}

export function DeliverablesBay({
  turnIds, onTurn,
  deliverables = [],
  filesModified = [],
  onInspectFile,
}: DeliverablesBayProps) {
  const locale = useLocale();
  const tx = (k: string, params?: Record<string, string | number>) => t(k, params, locale);

  const allRows: FileRowItem[] =
    deliverables.length > 0
      ? deliverables.map((d) => ({
          key: d.fullPath || d.relPath,
          displayPath: d.isArtifact ? d.basename || d.relPath : d.relPath,
          relPath: d.relPath,
          fullPath: d.fullPath,
          actor: d.actor || "",
          addLines: d.addLines,
          delLines: d.delLines,
          editCount: d.editCount,
          isArtifact: Boolean(d.isArtifact),
        }))
      : filesModified.map((f) => ({
          key: f.fullPath || f.relPath,
          displayPath: f.relPath,
          relPath: f.relPath,
          fullPath: f.fullPath,
          actor: "",
          addLines: 0,
          delLines: 0,
          editCount: f.editCount,
          isArtifact: false,
        }));

  const repoRows = allRows.filter((r) => !r.isArtifact);
  const artifactRows = allRows.filter((r) => r.isArtifact);

  if (repoRows.length === 0 && artifactRows.length === 0) {
    return (
      <div className="sw-empty">
        {tx("sessions.osc.noFiles")}
      </div>
    );
  }

  const turnsByPath = new Map(filesModified.map(f => [f.fullPath || f.relPath, f.turnIndices]));
  const renderRow = (row: FileRowItem) => (
    <FileWithTurns key={row.key} path={row.relPath} indices={turnsByPath.get(row.key)} turnIds={turnIds} onTurn={onTurn}>
    <button
      type="button"
      className="dlv-row"
      onClick={() => onInspectFile(row.relPath, row.fullPath)}
    >
      <span className="dlv-main">
        <span className="dlv-path">{row.displayPath}</span>
        {row.isArtifact && <span className="dlv-actor">{tx("sessions.artifactTag")}</span>}
        {row.actor && <span className="dlv-actor">{row.actor}</span>}
      </span>
      <span className="dlv-stats">
        {(row.addLines > 0 || row.delLines > 0) && (
          <>
            <span className="tp-delta-add">+{row.addLines}</span>
            {row.delLines > 0 && <span className="tp-delta-del">-{row.delLines}</span>}
          </>
        )}
        <span>×{row.editCount}</span>
      </span>
    </button>
    </FileWithTurns>
  );

  return (
    <div className="dlv-list" data-slot="changed-files-list">
      {repoRows.length > 0 ? (
        repoRows.map(renderRow)
      ) : (
        <div className="sw-empty">{tx("sessions.osc.noFiles")}</div>
      )}

      {artifactRows.length > 0 && (
        <div className="dlv-artifact-group">
          <div className="tp-inspector-label dlv-artifact-kicker">
            {tx("sessions.artifactsHeading", { count: artifactRows.length })}
          </div>
          {artifactRows.map(renderRow)}
        </div>
      )}
    </div>
  );
}
