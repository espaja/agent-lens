import type { MutableRefObject } from "react";
import type { CheckupViewResponse } from "../../types/checkup";
import type { AuditFinding, ManageInventoryResponse } from "../../types/lens";
import type { Locale } from "../../i18n/locale";
import { useRovingTabs } from "../ui/useRovingTabs";
import { BundleImportPanel } from "./BundleImportPanel";
import { CheckupDecisionPanel } from "./CheckupDecisionPanel";
import { HealthDetailPanel } from "./HealthDetailPanel";
import { formatFindingPlainCopy } from "./manageFormatters";
import { SkillInstallWizard } from "./SkillInstallWizard";
import type { ActivePanelKeyHandler, CopyHandler, InventoryReloadOptions } from "./types";

export type HealthTabId = "checkup" | "fixes";
const HEALTH_TABS: readonly HealthTabId[] = ["checkup", "fixes"];

export interface ManageModalContentProps {
  modalMode: "install" | "bundle" | "health";
  locale: Locale;
  modalTitle: string;
  inventory: ManageInventoryResponse;
  activeScopeId: string;
  installResetNonce: number;
  bundleResetNonce: number;
  bundleExportNote: string | null;
  copiedKey: string | null;
  healthTab: HealthTabId;
  checkup: CheckupViewResponse | null;
  checkupLoading: boolean;
  checkupError: string | null;
  findings: AuditFinding[];
  selectedFinding: AuditFinding | null;
  backupDisplayPath: string;
  panelKeyHandlerRef: MutableRefObject<ActivePanelKeyHandler | null>;
  onCopy: CopyHandler;
  onClose: () => void;
  onSelectHealthTab: (tab: HealthTabId) => void;
  onSelectFindingId: (id: string) => void;
  onOpenSkillInline: (idOrSlug: string) => void;
  onCheckupUpdated: (next: CheckupViewResponse) => void;
  onReloadCheckup: () => Promise<void>;
  onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>;
  onMutated: () => void;
  onClearSearch: () => void;
}

export function ManageModalContent({
  modalMode,
  locale,
  modalTitle,
  inventory,
  activeScopeId,
  installResetNonce,
  bundleResetNonce,
  bundleExportNote,
  copiedKey,
  healthTab,
  checkup,
  checkupLoading,
  checkupError,
  findings,
  selectedFinding,
  backupDisplayPath,
  panelKeyHandlerRef,
  onCopy,
  onClose,
  onSelectHealthTab,
  onSelectFindingId,
  onOpenSkillInline,
  onCheckupUpdated,
  onReloadCheckup,
  onReloadInventory,
  onMutated,
  onClearSearch,
}: ManageModalContentProps) {
  const healthTabs = useRovingTabs<HealthTabId>({
    tabs: HEALTH_TABS,
    activeTab: healthTab,
    onSelect: onSelectHealthTab,
  });

  const workspaces = inventory.workspaces || [];

  return (
    <>
      {modalMode === "bundle" && bundleExportNote && (
        <div className="manage-feedback-banner" role="status">
          <span>{bundleExportNote}</span>
        </div>
      )}

      {modalMode === "install" && (
        <SkillInstallWizard
          workspaces={workspaces}
          agentCapabilities={inventory.agentCapabilities}
          storeDisplayPath={inventory.storeDisplayPath}
          workspaceFilter={activeScopeId === "global" ? "all" : activeScopeId}
          resetNonce={installResetNonce}
          copiedKey={copiedKey}
          onCopy={onCopy}
          onClose={onClose}
          onManageInstalledSkill={(slug) => {
            const sk = inventory.skills.find((s) => s.slug === slug);
            if (sk) onOpenSkillInline(sk.id);
            else onClose();
          }}
          onReloadInventory={onReloadInventory}
          onMutated={onMutated}
          panelKeyHandlerRef={panelKeyHandlerRef}
        />
      )}

      {modalMode === "bundle" && (
        <BundleImportPanel
          skills={inventory.skills}
          resetNonce={bundleResetNonce}
          copiedKey={copiedKey}
          onCopy={onCopy}
          onClose={onClose}
          onJumpToSkill={onOpenSkillInline}
          onReloadInventory={onReloadInventory}
          onMutated={onMutated}
          panelKeyHandlerRef={panelKeyHandlerRef}
        />
      )}

      {modalMode === "health" && (
        <>
          <div className="chk-health-tabs" role="tablist" aria-label={modalTitle}>
            <button
              type="button"
              className={`wb-filter-pill${healthTab === "checkup" ? " is-active" : ""}`}
              data-health-tab="checkup"
              {...healthTabs.getTabProps("checkup")}
              onClick={() => onSelectHealthTab("checkup")}
            >
              <span>{locale === "zh-CN" ? "每周体检决策" : "Weekly Checkup"}</span>
              {(checkup?.summary?.totalActiveCount ?? 0) > 0 && (
                <span className="chk-tab-count">{checkup?.summary?.totalActiveCount}</span>
              )}
            </button>
            <button
              type="button"
              className={`wb-filter-pill${healthTab === "fixes" ? " is-active" : ""}`}
              data-health-tab="fixes"
              {...healthTabs.getTabProps("fixes")}
              onClick={() => onSelectHealthTab("fixes")}
            >
              <span>{locale === "zh-CN" ? "配置白名单微修" : "Config Fixes"}</span>
              {findings.length > 0 && <span className="chk-tab-count">{findings.length}</span>}
            </button>
          </div>

          {healthTab === "checkup" ? (
            <div {...healthTabs.getPanelProps("checkup")}>
              <CheckupDecisionPanel
                checkup={checkup}
                loading={checkupLoading}
                error={checkupError}
                auditCount={findings.length}
                copiedKey={copiedKey}
                onCopy={onCopy}
                onCheckupUpdated={onCheckupUpdated}
                onReloadCheckup={onReloadCheckup}
                onSwitchToConfigFixes={() => onSelectHealthTab("fixes")}
              />
            </div>
          ) : (
            <div {...healthTabs.getPanelProps("fixes")}>
              {findings.length > 1 && (
                <div className="wb-finding-pills" role="tablist">
                  {findings.map((f) => {
                    const plain = formatFindingPlainCopy(f);
                    const isSel = selectedFinding?.id === f.id;
                    return (
                      <button
                        key={f.id}
                        type="button"
                        role="tab"
                        aria-selected={isSel}
                        data-finding-id={f.id}
                        className={`wb-filter-pill${isSel ? " is-active" : ""}`}
                        onClick={() => onSelectFindingId(f.id)}
                      >
                        <span>{plain.displayTitle}</span>
                      </button>
                    );
                  })}
                </div>
              )}
              <HealthDetailPanel
                selectedFinding={selectedFinding}
                allFindings={findings}
                search=""
                backupDisplayPath={backupDisplayPath}
                copiedKey={copiedKey}
                onCopy={onCopy}
                onClearSearch={onClearSearch}
                onReloadInventory={onReloadInventory}
                onMutated={onMutated}
                panelKeyHandlerRef={panelKeyHandlerRef}
              />
            </div>
          )}
        </>
      )}
    </>
  );
}
