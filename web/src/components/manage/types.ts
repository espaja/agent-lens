export type FeedbackKind = "success" | "danger" | "warn" | "info";

export interface FeedbackState {
  kind: FeedbackKind;
  text: string;
  backupPaths?: string[];
  slug?: string;
}

export type ManageRightMode = "detail" | "install" | "bundle";
export type MobilePane = "list" | "detail";

export type CopyHandler = (key: string, text: string) => void;

export type ManageConfirmKind =
  | "uninstall"
  | "overwriteLocalCopies"
  | "healthFix"
  | "discardRule"
  | "bundleOverwrite";

export interface ActivePanelKeyHandler {
  onEscape?: () => boolean;
  onSave?: () => boolean;
}

export interface InventoryReloadOptions {
  selectSkillSlug?: string;
  selectRulePath?: string;
  preserveRightMode?: boolean;
}
