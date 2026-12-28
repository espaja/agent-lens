import { useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { formatTokens } from "../api/client";
import { t, useLocale } from "../i18n/locale";
import type { AwakenedItem, EquipmentChip, TokenBudget } from "../types/lens";

export interface EquipmentLensBayProps {
  equipment?: EquipmentChip[];
  awakened?: AwakenedItem[];
  tokenBudget?: TokenBudget;
  onInspectConfig: (item: { name: string; kind: string; path?: string; scopeLabel?: string; reason?: string }) => void;
}

function localizeKind(raw: string, isZh: boolean): string {
  if (!isZh) return raw;
  const up = raw.toUpperCase();
  if (up === "RULE") return "规则";
  if (up === "SKILL") return "技能";
  if (up === "PLUGIN") return "插件";
  if (up === "HOOK") return "钩子";
  return raw;
}

function localizeScope(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  const map: Record<string, string> = {
    Workspace: "项目",
    Global: "全局",
    Plugin: "插件",
    "Built-in": "内置",
    "Global Rule": "全局",
    "Workspace Rule": "项目",
    "Global Skill": "全局",
    "Workspace Skill": "项目",
    "Plugin Skill": "插件",
    "Workspace + Global Duplicate": "重复挂载",
  };
  return map[raw] ?? raw;
}

function localizeBadge(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  const map: Record<string, string> = {
    RECORDED: "有记录",
    ALWAYS: "常驻",
    CALLED: "已调用",
    ACTIVE: "生效",
    IDLE: "未用",
    HOOKED: "钩子",
    "DUP ×2": "重复 ×2",
    SHADOW: "冲突",
    SYMLINK: "软链失效",
    "PATH ERR": "路径异常",
    STALE: "悬空软链",
    BROKEN: "损坏",
    DRIFT: "漂移",
  };
  return map[raw] ?? raw;
}

export function EquipmentLensBay({
  equipment = [],
  awakened = [],
  tokenBudget,
  onInspectConfig,
}: EquipmentLensBayProps) {
  const locale = useLocale();
  const isZh = locale === "zh-CN";
  const [showUnused, setShowUnused] = useState(false);

  const awakenedByPath = new Map<string, AwakenedItem>();
  const awakenedByName = new Map<string, AwakenedItem>();
  for (const aw of awakened) {
    if (aw.path) awakenedByPath.set(aw.path, aw);
    awakenedByName.set(aw.name, aw);
  }

  const items =
    equipment.length > 0
      ? equipment.map((eq) => {
          const match = (eq.filePath && awakenedByPath.get(eq.filePath)) || awakenedByName.get(eq.name);
          const badge = eq.badge || (eq.usedInRun ? "ACTIVE" : "IDLE");
          const isAnomaly = eq.state === "anomaly";
          const isIdle = !isAnomaly && badge.toUpperCase() === "IDLE" && !eq.usedInRun;
          return {
            id: eq.id,
            name: eq.name,
            kind: eq.kind,
            scopeLabel: eq.scopeLabel || match?.scopeLabel || "",
            badge,
            isAnomaly,
            isIdle,
            path: eq.filePath || match?.path,
            reason: match?.reason || eq.meta || "",
          };
        })
      : awakened.map((aw) => {
          const badge = aw.triggerKind === "auto_injected" ? "ALWAYS" : aw.triggered ? "CALLED" : "IDLE";
          return {
            id: aw.id,
            name: aw.name,
            kind: aw.scopeLabel.toUpperCase().includes("RULE") ? "RULE" : "SKILL",
            scopeLabel: aw.scopeLabel,
            badge,
            isAnomaly: false,
            isIdle: badge === "IDLE",
            path: aw.path,
            reason: aw.reason,
          };
        });

  const activeItems = items.filter((it) => !it.isIdle);
  const unusedItems = items.filter((it) => it.isIdle);

  const renderRow = (item: (typeof items)[number]) => (
    <button
      key={item.id}
      type="button"
      className="eq-row"
      onClick={() =>
        onInspectConfig({
          name: item.name,
          kind: item.kind,
          path: item.path,
          scopeLabel: item.scopeLabel,
          reason: item.reason,
        })
      }
    >
      <span className="eq-main">
        <span className="eq-kind">{localizeKind(item.kind, isZh)}</span>
        <span className="eq-name">{item.name}</span>
      </span>
      <span className="eq-meta">
        {item.scopeLabel && <span>{localizeScope(item.scopeLabel, isZh)}</span>}
        <span className={item.isAnomaly ? "eq-badge-anomaly" : undefined}>
          {localizeBadge(item.badge, isZh)}
        </span>
      </span>
    </button>
  );

  return (
    <div className="sw-section-list" data-slot="loaded-config-list">
      {tokenBudget && (
        <div className="eq-budget-line">
          <span className="eq-kind">
            {isZh
              ? `规则 ${formatTokens(tokenBudget.rulesTokens)} · 技能 ${formatTokens(tokenBudget.skillsTokens)} · MCP ${formatTokens(tokenBudget.mcpTokens)}`
              : `Rules ${formatTokens(tokenBudget.rulesTokens)} · Skills ${formatTokens(tokenBudget.skillsTokens)} · MCP ${formatTokens(tokenBudget.mcpTokens)}`}
          </span>
          <span className="eq-meta">
            {`${formatTokens(tokenBudget.totalTokens)} / 40k (${tokenBudget.totalPct.toFixed(1)}%)`}
          </span>
        </div>
      )}

      {items.length === 0 ? (
        <div className="sw-empty">—</div>
      ) : (
        <>
          <div className="eq-list">{activeItems.map(renderRow)}</div>
          {unusedItems.length > 0 && (
            <div className="eq-unused-fold">
              <button
                type="button"
                className="eq-fold-toggle"
                aria-expanded={showUnused}
                onClick={() => setShowUnused((v) => !v)}
              >
                {showUnused ? (
                  <ChevronDown size={13} className="icon-shrink" aria-hidden="true" />
                ) : (
                  <ChevronRight size={13} className="icon-shrink" aria-hidden="true" />
                )}
                <span>{t("sessions.unusedFolded", { count: unusedItems.length }, locale)}</span>
              </button>
              {showUnused && <div className="eq-list is-muted-list">{unusedItems.map(renderRow)}</div>}
            </div>
          )}
        </>
      )}
    </div>
  );
}
