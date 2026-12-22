import { useEffect, useMemo, useState, type ReactNode } from "react";
import { AlertTriangle, Check, ChevronDown, ChevronRight, FolderPlus, Search, SlidersHorizontal, X } from "lucide-react";
import { t } from "../../i18n/locale";
import type { AgentCapability, ManageAgentId, SubdirScopeEntry, WorkspaceRef } from "../../types/lens";
import { plural } from "../../utils/formatters";
import { AGENT_LABELS, resolveAgentCapabilities, summarizeAdvanced } from "./manageFormatters";

const DEFAULT_VISIBLE_UNMOUNTED = 5;

export interface ScopeMatrixEditorProps {
  idPrefix: string; heading: string; headerRight?: ReactNode; workspaces: WorkspaceRef[]; agentCapabilities?: AgentCapability[];
  globalChecked: boolean; onGlobalChange: (checked: boolean) => void; selectedWsIds: string[]; onToggleWorkspace: (wsId: string) => void;
  subdirs: SubdirScopeEntry[]; onAddSubdir: (wsId: string, relDir: string) => void; onRemoveSubdir: (wsId: string, relDir: string) => void;
  agents: ManageAgentId[]; onToggleAgent: (agent: ManageAgentId) => void; unignoredGitWorkspaces: WorkspaceRef[];
  excludeGitInfo: boolean; onExcludeGitInfoChange: (checked: boolean) => void; showAdvanced: boolean; onToggleAdvanced: () => void;
  advancedExtra?: ReactNode; isAdvancedLastSection?: boolean;
}

export function ScopeMatrixEditor({
  idPrefix, heading, headerRight, workspaces, agentCapabilities, globalChecked, onGlobalChange, selectedWsIds, onToggleWorkspace,
  subdirs, onAddSubdir, onRemoveSubdir, agents, onToggleAgent, unignoredGitWorkspaces, excludeGitInfo, onExcludeGitInfoChange,
  showAdvanced, onToggleAdvanced, advancedExtra, isAdvancedLastSection = false,
}: ScopeMatrixEditorProps) {
  const [subWsId, setSubWsId] = useState(workspaces[0]?.id || "");
  const [subRel, setSubRel] = useState("");
  const [wsQuery, setWsQuery] = useState("");
  const [unmountedExpanded, setUnmountedExpanded] = useState(false);
  const [showAllUnmounted, setShowAllUnmounted] = useState(false);

  useEffect(() => { if (workspaces.length > 0 && !workspaces.some((w) => w.id === subWsId)) setSubWsId(workspaces[0].id); }, [workspaces, subWsId]);
  const wsLabelMap = useMemo(() => new Map(workspaces.map((w) => [w.id, w.label])), [workspaces]);
  const selectedSet = useMemo(() => new Set(selectedWsIds), [selectedWsIds]);
  const { mountedAll, unmountedAll } = useMemo(() => ({
    mountedAll: workspaces.filter((w) => selectedSet.has(w.id)),
    unmountedAll: workspaces.filter((w) => !selectedSet.has(w.id)),
  }), [workspaces, selectedSet]);

  const q = wsQuery.trim().toLowerCase(), isSearching = q.length > 0;
  const { filteredMounted, filteredUnmounted } = useMemo(() => {
    if (!q) return { filteredMounted: mountedAll, filteredUnmounted: unmountedAll };
    const hit = (w: WorkspaceRef) => w.label.toLowerCase().includes(q) || w.relPath.toLowerCase().includes(q);
    return { filteredMounted: mountedAll.filter(hit), filteredUnmounted: unmountedAll.filter(hit) };
  }, [mountedAll, unmountedAll, q]);

  const capabilities = useMemo(() => resolveAgentCapabilities(agentCapabilities), [agentCapabilities]);
  const commitSubdir = () => { if (!subWsId || !subRel.trim()) return; onAddSubdir(subWsId, subRel); setSubRel(""); };

  const showUnmounted = isSearching || unmountedExpanded;
  const visibleUnmounted = showUnmounted ? (showAllUnmounted ? filteredUnmounted : filteredUnmounted.slice(0, DEFAULT_VISIBLE_UNMOUNTED)) : [];
  const hiddenCount = Math.max(0, filteredUnmounted.length - visibleUnmounted.length);
  const showSearch = (unmountedExpanded || mountedAll.length > DEFAULT_VISIBLE_UNMOUNTED) && workspaces.length > DEFAULT_VISIBLE_UNMOUNTED;
  const gitLabels = unignoredGitWorkspaces.map((w) => w.label).join(", ");
  const gitWarnText = unignoredGitWorkspaces.length === 1 ? t("manage.scope.gitWarnSingle", { labels: gitLabels })
    : t("manage.scope.gitWarnPlural", { count: unignoredGitWorkspaces.length, workspaces: plural(unignoredGitWorkspaces.length, "workspace"), labels: gitLabels });
  const agActive = agents.includes("antigravity");

  return (
    <>
      <section className="manage-section">
        {headerRight ? <div className="manage-section-head"><h2 className="text-heading">{heading}</h2>{headerRight}</div> : <h2 className="text-heading">{heading}</h2>}
        <label className={`manage-global-toggle${globalChecked ? " is-checked" : ""}`}>
          <span className="manage-global-toggle-main">
            <input type="checkbox" id={`${idPrefix}-global`} name={`${idPrefix}Global`} checked={globalChecked} onChange={(e) => onGlobalChange(e.target.checked)} />
            <span className="manage-global-toggle-copy"><span className="manage-global-toggle-title">{t("manage.scope.globalTitle")}</span></span>
          </span>
        </label>

        {workspaces.length > 0 && (
          <div className="manage-ws-picker">
            <div className="manage-ws-picker-head">
              <span className="manage-scope-sublabel">{t("manage.scope.workspaces")}</span>
              {showSearch && (
                <div className="manage-search-wrap manage-ws-picker-search">
                  <Search size={13} className="search-input-icon" />
                  <input id={`${idPrefix}-ws-search`} name={`${idPrefix}WorkspaceSearch`} type="text" className="obsidian-input" value={wsQuery} onChange={(e) => { setWsQuery(e.target.value); setShowAllUnmounted(false); }} placeholder={t("manage.scope.searchWorkspacesPlaceholder")} aria-label={t("manage.scope.searchWorkspacesAria")} />
                  {wsQuery && <button type="button" className="manage-search-clear" onClick={() => setWsQuery("")} aria-label={t("manage.rail.clearSearch")} title={t("manage.rail.clearSearch")}><X size={12} /></button>}
                </div>
              )}
            </div>

            {filteredMounted.length > 0 && (
              <div className="manage-ws-group">
                <span className="manage-ws-group-label">{t("manage.scope.mountedGroup", { count: filteredMounted.length })}</span>
                <div className="check-grid">
                  {filteredMounted.map((ws) => (
                    <label key={ws.id} className="check-option is-checked" title={ws.relPath}><input type="checkbox" checked onChange={() => onToggleWorkspace(ws.id)} /><span className="manage-ws-tile-name">{ws.label}</span></label>
                  ))}
                </div>
              </div>
            )}

            {isSearching && filteredMounted.length === 0 && filteredUnmounted.length === 0 && <p className="text-muted manage-ws-empty">{t("manage.scope.noWorkspaceMatches", { query: wsQuery.trim() })}</p>}

            {showUnmounted && visibleUnmounted.length > 0 && (
              <div className="manage-ws-group">
                {mountedAll.length > 0 && <span className="manage-ws-group-label">{t("manage.scope.availableGroup", { count: filteredUnmounted.length })}</span>}
                <div className="check-grid">
                  {visibleUnmounted.map((ws) => (
                    <label key={ws.id} className="check-option" title={ws.relPath}><input type="checkbox" checked={false} onChange={() => onToggleWorkspace(ws.id)} /><span className="manage-ws-tile-name">{ws.label}</span></label>
                  ))}
                </div>
              </div>
            )}

            {!isSearching && unmountedAll.length > 0 && (
              <div className="manage-ws-picker-actions">
                {!showUnmounted ? (
                  <button type="button" data-action="expand-workspaces" className="icon-btn is-ghost manage-ws-expand-btn" onClick={() => { setUnmountedExpanded(true); setShowAllUnmounted(false); }}><ChevronRight size={14} /><span>{t("manage.scope.addWorkspaceBtn")}</span></button>
                ) : (
                  <>
                    {hiddenCount > 0 && <button type="button" className="icon-btn is-ghost manage-ws-expand-btn" onClick={() => setShowAllUnmounted(true)}><ChevronDown size={14} /><span>{t("manage.scope.showMoreWorkspaces", { count: hiddenCount })}</span></button>}
                    {(unmountedExpanded || showAllUnmounted) && <button type="button" className="icon-btn is-ghost manage-ws-expand-btn" onClick={() => { setShowAllUnmounted(false); setUnmountedExpanded(false); setWsQuery(""); }}><ChevronDown size={14} /><span>{t("manage.scope.collapseWorkspaces")}</span></button>}
                  </>
                )}
              </div>
            )}
            {isSearching && hiddenCount > 0 && (
              <div className="manage-ws-picker-actions"><button type="button" className="icon-btn is-ghost manage-ws-expand-btn" onClick={() => setShowAllUnmounted(true)}><ChevronDown size={14} /><span>{t("manage.scope.showMoreWorkspaces", { count: hiddenCount })}</span></button></div>
            )}
          </div>
        )}

        {unignoredGitWorkspaces.length > 0 && (
          <div className="inline-banner is-warn">
            <div className="node-row-top"><AlertTriangle size={15} color="var(--warn)" className="icon-shrink" /><strong>{gitWarnText}</strong></div>
            <label className="manage-inline-check"><input type="checkbox" checked={excludeGitInfo} onChange={(e) => onExcludeGitInfoChange(e.target.checked)} /><span>{t("manage.scope.gitExcludeLabel")}</span></label>
            <span className="text-muted manage-git-caption">{t("manage.scope.gitExcludeCaption")}</span>
          </div>
        )}
      </section>

      <section className={`manage-section${isAdvancedLastSection ? " is-last" : ""}`}>
        <button type="button" className="advanced-toggle" aria-expanded={showAdvanced} onClick={onToggleAdvanced}>
          <span className="advanced-toggle-label">
            <SlidersHorizontal size={14} color="var(--muted)" className="icon-shrink" />
            <span className="advanced-toggle-title">{t("manage.scope.advanced")}</span>
            <span className="text-muted">{summarizeAdvanced(agents, subdirs)}</span>
          </span>
          {showAdvanced ? <ChevronDown size={15} color="var(--muted)" /> : <ChevronRight size={15} color="var(--muted)" />}
        </button>

        {showAdvanced && (
          <div className="advanced-body">
            <div className="advanced-subblock">
              <span className="advanced-subblock-title">{t("manage.scope.syncAgents")}</span>
              <div className="agent-cap-grid">
                {capabilities.map((cap) => {
                  const checked = agents.includes(cap.id);
                  const sharedLbl = cap.sharedWith ? AGENT_LABELS[cap.sharedWith] || cap.sharedWith : "";
                  const sharesWs = Boolean(cap.sharedWith) && (cap.sharedScopes?.includes("workspace") || cap.id === "codex");
                  const isRedundant = cap.installed && sharesWs && cap.sharedWith === "antigravity" && agActive && !globalChecked;
                  const subnote = !cap.installed ? t("manage.agent.notDetected") : sharesWs ? t("manage.agent.sharedWorkspace", { agent: sharedLbl }) : cap.bridgedGlobal ? t("manage.agent.sharedGlobal", { agent: sharedLbl || "Antigravity" }) : "";
                  const tip = !cap.installed ? cap.installHint : `${cap.targetPath.global} | ${cap.targetPath.workspace}`;
                  return isRedundant ? (
                    <div key={cap.id} className="check-option is-agent-cap is-shared-auto" title={tip}>
                      <span className="agent-cap-shared-dot" aria-hidden="true"><Check size={12} /></span>
                      <span className="agent-cap-copy">
                        <span className="agent-cap-title-row"><span className="agent-cap-name">{cap.label}</span><span className="agent-cap-tag">{t("manage.agent.autoIncluded", { agent: sharedLbl })}</span></span>
                        {subnote && <span className="agent-cap-note">{subnote}</span>}
                      </span>
                    </div>
                  ) : (
                    <label key={cap.id} className={`check-option is-agent-cap${checked ? " is-checked" : ""}${!cap.installed && !checked ? " is-disabled" : ""}`} title={tip}>
                      <input type="checkbox" checked={checked} disabled={!cap.installed && !checked} onChange={() => onToggleAgent(cap.id)} />
                      <span className="agent-cap-copy"><span className="agent-cap-name">{cap.label}</span>{subnote && <span className="agent-cap-note">{subnote}</span>}</span>
                    </label>
                  );
                })}
              </div>
            </div>

            {workspaces.length > 0 && (
              <div className="advanced-subblock">
                <span className="advanced-subblock-title">{t("manage.scope.subdirHeading")}</span>
                <div className="subdir-add-row">
                  <select id={`${idPrefix}-subdir-ws`} name={`${idPrefix}SubdirWorkspace`} className="obsidian-select" aria-label={t("manage.scope.subdirWsAria")} value={subWsId} onChange={(e) => setSubWsId(e.target.value)}>
                    {workspaces.map((ws) => <option key={ws.id} value={ws.id}>{ws.label}</option>)}
                  </select>
                  <input id={`${idPrefix}-subdir-rel`} name={`${idPrefix}SubdirRel`} type="text" className="obsidian-input mono" value={subRel} onChange={(e) => setSubRel(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && subRel.trim()) { e.preventDefault(); commitSubdir(); } }} placeholder={t("manage.scope.subdirRelPlaceholder")} aria-label={t("manage.scope.subdirRelAria")} />
                  <button type="button" className="icon-btn" onClick={commitSubdir}><FolderPlus size={14} /><span>{t("manage.scope.addSubdir")}</span></button>
                </div>
                {subdirs.length > 0 && (
                  <div className="subdir-list">
                    {subdirs.map((sub) => (
                      <div key={`${sub.workspaceId}:${sub.relDir}`} className="subdir-item-row">
                        <span className="mono">{wsLabelMap.get(sub.workspaceId) || sub.workspaceId}/{sub.relDir}</span>
                        <button type="button" className="icon-btn is-square" aria-label={t("manage.scope.removeSubdir")} onClick={() => onRemoveSubdir(sub.workspaceId, sub.relDir)}><X size={13} /></button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
            {advancedExtra}
          </div>
        )}
      </section>
    </>
  );
}
