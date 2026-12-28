import { formatUtcMinute } from "../../utils/formatters";
import { ScanGaps } from "./ScanGaps";
import { RegressionCard } from "./RegressionCard";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  Copy,
  EyeOff,
  Lock,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Wrench,
} from "lucide-react";
import {
  buildCheckupHandoff,
  fetchBoundHistory,
  runCheckupScan,
  suppressCheckupItem,
  unsuppressCheckupItem,
} from "../../api/checkupClient";
import type { RegressionReview } from "../../types/checkup";
import { useLocale } from "../../i18n/locale";
import type {
  CheckupFinding,
  CheckupHandoffResponse,
  CheckupViewResponse,
} from "../../types/checkup";
import { normalizeManageError } from "../../utils/errorMessages";
import type { CopyHandler } from "./types";

const filters = ["all", "high", "new", "woken", "protected"] as const;
type Filter = typeof filters[number];

function matches(item: CheckupFinding, filter: Filter) {
  if (filter === "all") return true;
  if (filter === "high") return item.severity === "high";
  if (filter === "protected") return !!item.provenance?.reverseLocked;
  return item.deltaStatus === filter;
}

function totals(items: CheckupFinding[]) {
  return {
    items,
    count: items.length,
    highCount: items.filter(item => matches(item,"high")).length,
    lockedCount: items.filter(item => matches(item,"protected")).length,
    reclaimableBytes: items.reduce((n,item) => n+(item.sizeBytes || 0),0),
  };
}

function formatBytes(bytes?: number): string {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(1)}\u00A0GiB`;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)}\u00A0MiB`;
  if (n >= 1024) return `${Math.round(n / 1024)}\u00A0KiB`;
  return `${n}\u00A0B`;
}

export interface CheckupDecisionPanelProps {
  checkup: CheckupViewResponse | null;
  loading: boolean;
  error: string | null;
  auditCount: number;
  copiedKey: string | null;
  onCopy: CopyHandler;
  onCheckupUpdated: (next: CheckupViewResponse) => void;
  onReloadCheckup: () => Promise<void>;
  onSwitchToConfigFixes: () => void;
}

export function CheckupDecisionPanel({
  checkup,
  loading,
  error,
  auditCount,
  copiedKey,
  onCopy,
  onCheckupUpdated,
  onReloadCheckup,
  onSwitchToConfigFixes,
}: CheckupDecisionPanelProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";

  const [scanning, setScanning] = useState(false);
  const [boundHistory, setBoundHistory] = useState<RegressionReview | null>(null);
  const [checkingHistory, setCheckingHistory] = useState(false);
  const [historyError, setHistoryError] = useState(false);
  const historyRequest = useRef<AbortController | null>(null);
  useEffect(() => () => historyRequest.current?.abort(), []);
  const checkHistory = async () => {
    historyRequest.current?.abort();
    const controller = new AbortController();
    historyRequest.current = controller;
    setCheckingHistory(true);
    setHistoryError(false);
    setBoundHistory(null);
    try {
      const res = await fetchBoundHistory(undefined, controller.signal);
      if (!controller.signal.aborted) setBoundHistory(res.regressionReview);
    } catch {
      if (!controller.signal.aborted) setHistoryError(true);
    } finally {
      if (!controller.signal.aborted) setCheckingHistory(false);
    }
  };
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [choice, setFilter] = useState<Filter | null>(null);
  const filter = choice ?? (checkup?.summary?.highSeverityCount ? "high" : "all");
  const [handoffLoading, setHandoffLoading] = useState(false);
  const [handoffResult, setHandoffResult] = useState<CheckupHandoffResponse | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const handoffReqSeqRef = useRef(0);

  const invalidateHandoff = () => {
    handoffReqSeqRef.current += 1;
    setHandoffLoading(false);
    setHandoffResult(null);
  };

  const selectedSet = useMemo(() => new Set(selectedKeys), [selectedKeys]);

  const lowRiskItems = (checkup?.lowRiskBundle?.items ?? []).filter(item => matches(item,filter));
  const lowRiskHandoffKeys = lowRiskItems.filter(item => !item.fixable).map(item => item.findingKey);
  const allLowRiskHandoffSelected =
    lowRiskHandoffKeys.length > 0 && lowRiskHandoffKeys.every((k) => selectedSet.has(k));

  const toggleKey = (key: string) => {
    invalidateHandoff();
    setSelectedKeys((prev) => (prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]));
  };

  const toggleLowRiskBundle = () => {
    invalidateHandoff();
    setSelectedKeys((prev) => {
      if (allLowRiskHandoffSelected) {
        const drop = new Set(lowRiskHandoffKeys);
        return prev.filter((k) => !drop.has(k));
      }
      return Array.from(new Set([...prev, ...lowRiskHandoffKeys]));
    });
  };

  const handleRunScan = async () => {
    if (scanning) return;
    setScanning(true);
    setActionError(null);
    invalidateHandoff();
    try {
      const next = await runCheckupScan();
      invalidateHandoff();
      onCheckupUpdated(next);
      setFilter("all");
      setSelectedKeys([]);
    } catch (err: unknown) {
      setActionError(
        normalizeManageError(err, zh ? "运行每周体检失败。" : "Failed to run weekly checkup."),
      );
    } finally {
      setScanning(false);
    }
  };

  const handleSuppress = async (item: CheckupFinding, ttlDays: number) => {
    if (busyKey) return;
    setBusyKey(item.findingKey);
    setActionError(null);
    if (selectedSet.has(item.findingKey)) {
      invalidateHandoff();
    }
    try {
      const res = await suppressCheckupItem(item.findingKey, {
        ttlDays,
        reason: zh ? `确认保留（${ttlDays} 天内状态未跨桶不提醒）` : `Deferred for ${ttlDays}d unless state bucket changes`,
      });
      if (res.ok && res.checkup) {
        onCheckupUpdated(res.checkup);
        if (selectedSet.has(item.findingKey)) {
          invalidateHandoff();
          setSelectedKeys((prev) => prev.filter((k) => k !== item.findingKey));
        }
      } else {
        setActionError(res.message || (zh ? "抑制失败。" : "Could not suppress item."));
      }
    } catch (err: unknown) {
      setActionError(normalizeManageError(err, zh ? "抑制请求失败。" : "Suppress request failed."));
    } finally {
      setBusyKey(null);
    }
  };

  const handleUnsuppress = async (findingKey: string) => {
    if (busyKey) return;
    setBusyKey(findingKey);
    setActionError(null);
    try {
      const res = await unsuppressCheckupItem(findingKey);
      if (res.ok && res.checkup) {
        invalidateHandoff();
        onCheckupUpdated(res.checkup);
      }
    } catch (err: unknown) {
      setActionError(normalizeManageError(err, zh ? "取消抑制失败。" : "Unsuppress request failed."));
    } finally {
      setBusyKey(null);
    }
  };

  const handleBuildHandoff = async () => {
    if (handoffLoading || scanning || selectedKeys.length === 0) return;
    const reqSeq = ++handoffReqSeqRef.current;
    setHandoffLoading(true);
    setActionError(null);
    try {
      const res = await buildCheckupHandoff(selectedKeys);
      if (reqSeq === handoffReqSeqRef.current) {
        setHandoffResult(res);
      }
    } catch (err: unknown) {
      if (reqSeq === handoffReqSeqRef.current) {
        setActionError(
          normalizeManageError(err, zh ? "导出 Handoff 校验失败。" : "Failed to verify and build handoff."),
        );
      }
    } finally {
      if (reqSeq === handoffReqSeqRef.current) {
        setHandoffLoading(false);
      }
    }
  };

  if (loading && !checkup) {
    return (
      <div className="manage-empty-stage">
        <div className="state-panel">
          <p className="text-muted">{zh ? "正在读取已落盘的周检快照..." : "Reading persisted checkup snapshot..."}</p>
        </div>
      </div>
    );
  }

  if (error && !checkup) {
    return (
      <div className="manage-empty-stage">
        <div className="state-panel">
          <ShieldAlert size={18} aria-hidden="true" />
          <h2 className="text-heading">{zh ? "无法读取体检快照" : "Could not load checkup snapshot"}</h2>
          <p className="text-muted">{error}</p>
          <button type="button" className="wb-btn-primary" onClick={() => void onReloadCheckup()}>
            <RefreshCw size={13} aria-hidden="true" />
            <span>{zh ? "重试" : "Retry"}</span>
          </button>
        </div>
      </div>
    );
  }

  const hasSnapshot = Boolean(checkup?.hasSnapshot);
  const summary = checkup?.summary;
  const delta = checkup?.weeklyDelta;
  const lowRisk = {...totals(lowRiskItems), whitelistFixableCount:lowRiskItems.filter(it => it.fixable).length};
  const prof = checkup?.profilerSummary;
  const allGroups = checkup?.decisionGroups ?? [];
  const allItems = [...(checkup?.lowRiskBundle?.items ?? []), ...allGroups.flatMap(g => g.items)];
  const groups = allGroups.map(group => ({
    ...group, ...totals(group.items.filter(item => matches(item,filter))),
  })).filter(group => group.count > 0);
  const hiddenSelection = allItems.filter(item => selectedSet.has(item.findingKey) && !matches(item,filter)).length;
  const names = zh ? {all:"待处理", high:"高风险", new:"新增", woken:"再次出现", protected:"受保护"}
    : {all:"Active", high:"High risk", new:"New", woken:"Reopened", protected:"Protected"};
  const suppressed = checkup?.suppressedFindings ?? [];
  const scanFailures = checkup?.scanFailures ?? [];
  const scanIncomplete = Boolean(summary?.scanIncomplete || delta?.scanIncomplete || scanFailures.length > 0);
  const scanFailureCount = summary?.scanFailureCount ?? delta?.scanFailureCount ?? scanFailures.length;
  const unverifiedCount = delta?.unverifiedCount ?? 0;

  return (
    <div className="chk-root" data-slot="checkup-decision-panel">
      {/* Header & Freshness Strip */}
      <header className="chk-header">
        <div className="chk-header-copy">
          <div className="chk-title-row">
            <h2 className="chk-title">{!hasSnapshot ? (zh ? "还没有体检结果" : "No checkup yet") :
              filter === "high" ? (zh ? "先核对高风险项" : "Review high-risk items first") :
              filter === "protected" ? (zh ? "哪些内容需要保留？" : "What needs protection?") :
              (zh ? "有哪些待处理项？" : "What needs attention?")}</h2>
          </div>
          {hasSnapshot && <p className="chk-subtitle">
            {formatUtcMinute(checkup?.scannedAt)}
            {checkup?.overdue && (zh ? " · 快照已过期" : " · Out of date")}
          </p>}
        </div>
        <div className="chk-header-actions">
          <button
            type="button"
            data-action="run-checkup"
            className={hasSnapshot && !checkup?.overdue ? "wb-btn-ghost" : "wb-btn-primary"}
            disabled={scanning}
            onClick={() => void handleRunScan()}
          >
            <RefreshCw size={13} className={scanning ? "is-spinning" : ""} aria-hidden="true" />
            <span>{scanning ? (zh ? "正在体检..." : "Scanning...") : zh ? (hasSnapshot ? "重新体检" : "立即运行体检") : "Run Checkup"}</span>
          </button>
        </div>
      </header>

      {actionError && (
        <div className="inline-banner is-warn" role="alert">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>{actionError}</span>
        </div>
      )}

      {checkup && hasSnapshot && scanIncomplete && <ScanGaps data={checkup} />}

      {!hasSnapshot && !checkup?.regressionReview && <>
        <div className="chk-card">
          <strong>{zh ? "当前项目的历史修复" : "Fix history for this project"}</strong>
          <p className="chk-card-desc">{zh ? "只读启动本地服务时绑定的 Git 仓库，不保存周检快照。" :
            "Read the Git checkout bound to this server without saving a weekly snapshot."}</p>
          <button type="button" className="wb-btn-ghost" disabled={checkingHistory || scanning} onClick={checkHistory}>
            {checkingHistory ? (zh ? "读取中…" : "Reading…") : (zh ? "只看当前仓库" : "Check this repo only")}
          </button>
          {historyError && <p role="alert">{zh ? "无法读取服务绑定的 Git 仓库。" : "Cannot read the bound Git repository."}</p>}
        </div>
        {boundHistory && <RegressionCard bound review={boundHistory} copiedKey={copiedKey} onCopy={onCopy}/>}
      </>}
      {!hasSnapshot ? (
        <div className="chk-empty-card">
          <ShieldCheck size={20} aria-hidden="true" />
          <div className="chk-empty-copy">
            <strong>{zh ? "还没有全机体检记录" : "No weekly checkup yet"}</strong>
            <p className="text-muted">
              {zh
                ? "点「立即运行体检」可检查其他仓库、配置和本机运行记录。"
                : "Click Run Checkup above or run `backread checkup` in a terminal to build a compressed decision snapshot."}
            </p>
          </div>
        </div>
      ) : (
        <>
          <div className="chk-metrics-bar" role="group" aria-label={zh ? "按发现筛选" : "Filter findings"}>
            {filters.map(key => {
              const count = allItems.filter(item => matches(item,key)).length;
              if (key !== filter && key !== "all" && (!count || (key === "new" && !delta?.hasPrevious))) return null;
              return <button key={key} type="button" className="chk-metric" data-filter={key}
                disabled={!count && key !== "all" && key !== filter} aria-pressed={key === filter}
                onClick={() => setFilter(key === filter ? "all" : key)}>
                <span className="chk-metric-label">{names[key]}</span>
                <strong className="chk-metric-val">{count}</strong>
              </button>;
            })}
          </div>
          <div className="chk-scope-note">
            {delta?.hasPrevious && <span>{zh ? "较上次已解决 " : "Resolved since last scan · "}{delta.resolvedCount}</span>}
            {prof && filter === "all" && <span>{zh ? "每轮预载规则约 " : "Rules loaded per turn · ~"}{prof.rulesPreloadTokensPerTurn} tokens</span>}
            {summary && summary.totalActiveCount !== allItems.length &&
              <span role="status">{zh ? "快照总数和可查看的明细数量不一致。" : "Snapshot totals differ from the available details."}</span>}
            {hiddenSelection > 0 && <button type="button" onClick={() => setFilter("all")}>
              {zh ? "另有 "+hiddenSelection+" 项已选，查看全部" : "Show "+hiddenSelection+" selected outside this filter"}
            </button>}
          </div>
          {/* Low-Risk Bundle Card */}
          {lowRisk && lowRisk.count > 0 && (
            <section className="chk-card chk-low-risk" data-slot="checkup-low-risk-bundle">
              <div className="chk-card-head">
                <div className="chk-card-head-main">
                  <div className="chk-title-row">
                    <span className="chk-pill is-ready">{zh ? "低风险包" : "Low-Risk Bundle"}</span>
                    <h3 className="chk-card-title">
                      {zh
                        ? `${lowRisk.count}\u00A0项客观低风险清理与微修`
                        : `${lowRisk.count} objective low-risk items`}
                    </h3>
                    {lowRisk.reclaimableBytes > 0 && (
                      <span className="chk-size-tag">{formatBytes(lowRisk.reclaimableBytes)}</span>
                    )}
                  </div>
                  <p className="chk-card-desc">
                    {zh
                      ? "仅包含带备份白名单配置微修、已合并且干净的 worktree，以及无非缓存后缀且未在末次会话后修改的纯缓存目录。"
                      : "Strictly limited to backup-backed whitelist config fixes, merged & clean worktrees, and pure build/test caches with zero non-cache files or post-session edits."}
                  </p>
                </div>
                <div className="chk-card-actions">
                  {lowRisk.whitelistFixableCount > 0 && auditCount > 0 && (
                    <button type="button" className="wb-btn-ghost" onClick={onSwitchToConfigFixes}>
                      <Wrench size={12} aria-hidden="true" />
                      <span>
                        {zh
                          ? `白名单配置微修 (${lowRisk.whitelistFixableCount})`
                          : `Config Micro-Fixes (${lowRisk.whitelistFixableCount})`}
                      </span>
                    </button>
                  )}
                  {lowRiskHandoffKeys.length > 0 && (
                    <button
                      type="button"
                      className={allLowRiskHandoffSelected ? "wb-btn-primary" : "wb-btn-ghost"}
                      onClick={toggleLowRiskBundle}
                    >
                      <Check size={12} aria-hidden="true" />
                      <span>
                        {allLowRiskHandoffSelected
                          ? zh ? `已选入 Handoff (${lowRiskHandoffKeys.length})` : `Selected for Handoff (${lowRiskHandoffKeys.length})`
                          : zh ? `全选入 Handoff (${lowRiskHandoffKeys.length})` : `Select for Handoff (${lowRiskHandoffKeys.length})`}
                      </span>
                    </button>
                  )}
                </div>
              </div>
              <details className="chk-fold" open={filter !== "all" || undefined}>
                <summary>
                  {zh
                    ? `展开低风险包明细（${lowRisk.count}\u00A0项）`
                    : `Inspect low-risk items (${lowRisk.count})`}
                </summary>
                <div className="chk-item-list">
                  {lowRisk.items.map((item) => (
                    <div key={item.findingKey} className="chk-item-row">
                      {!item.fixable ? (
                        <input
                          type="checkbox"
                          className="chk-checkbox"
                          checked={selectedSet.has(item.findingKey)}
                          onChange={() => toggleKey(item.findingKey)}
                          aria-label={item.title}
                        />
                      ) : (
                        <Wrench size={13} className="chk-item-icon" aria-hidden="true" />
                      )}
                      <div className="chk-item-body">
                        <div className="chk-item-head">
                          <strong>{item.title}</strong>
                          {item.sizeBytes ? <span className="chk-size-tag">{formatBytes(item.sizeBytes)}</span> : null}
                          {item.fixable ? (
                            <span className="chk-pill is-info">{zh ? "带备份微修" : "Backed-up fix"}</span>
                          ) : (
                            <span className="chk-pill is-muted">{zh ? "仅导出 Handoff" : "Handoff only"}</span>
                          )}
                        </div>
                        <p className="chk-item-summary">{item.summary}</p>
                      </div>
                    </div>
                  ))}
                </div>
              </details>
            </section>
          )}

          {/* Compressed Manual Decision Cards */}
          {groups.length === 0 && !lowRisk.count && (filter !== "all" || !!summary?.totalActiveCount) ? (
            <div className="chk-scope-note" role="status">{zh ? "当前没有匹配的明细。" : "No matching details."}
              <button type="button" onClick={() => setFilter("all")}>{zh ? "查看全部" : "Show all"}</button>
            </div>
          ) : groups.length === 0 && !lowRisk.count ? (
            <div className="chk-empty-card">
              {scanIncomplete ? <AlertTriangle size={20} aria-hidden="true" /> : <ShieldCheck size={20} aria-hidden="true" />}
              <div className="chk-empty-copy">
                {scanIncomplete ? (
                  <>
                    <strong>
                      {zh
                        ? `本次体检未完整覆盖（${scanFailureCount}\u00A0项探测失败）`
                        : `Checkup incomplete (${scanFailureCount} probe failure(s))`}
                    </strong>
                    <p className="text-muted">
                      {zh
                        ? `部分配置、目录或 Git 仓库未能成功检查${unverifiedCount > 0 ? `，${unverifiedCount}\u00A0项历史异常仍处于待复核状态` : ""}；不可将当前空队列视为完全干净。`
                        : `Some configs, directories, or Git repositories could not be verified${unverifiedCount > 0 ? ` (${unverifiedCount} prior finding(s) remain unverified)` : ""}; do not treat this empty queue as clean.`}
                    </p>
                  </>
                ) : suppressed.length > 0 ? (
                  <>
                    <strong>
                      {zh
                        ? `待决策队列已清空（另有 ${suppressed.length}\u00A0项已暂缓）`
                        : `Active decision queue clear (${suppressed.length} suppressed)`}
                    </strong>
                    <p className="text-muted">
                      {zh
                        ? `仍有 ${suppressed.length}\u00A0项未解决项按状态指纹暂缓中，可在下方折叠列表查看或随时恢复。`
                        : `${suppressed.length} unresolved finding(s) remain snoozed by state fingerprint below; expand to review or restore.`}
                    </p>
                  </>
                ) : (
                  <>
                    <strong>{zh ? "本次体检未发现待处理异常" : "No active checkup issues detected"}</strong>
                    <p className="text-muted">
                      {zh
                        ? "多端配置、规则漂移、活跃仓与本工具存储均处于干净状态。"
                        : "Multi-agent configs, rules, active workspaces, and Backread storage look clean."}
                    </p>
                  </>
                )}
              </div>
            </div>
          ) : (
            <div className="chk-group-stack">
              {groups.map((grp) => (
                <section key={grp.id} className="chk-card" data-slot="checkup-decision-group" data-group-id={grp.id}>
                  <div className="chk-card-head">
                    <div className="chk-card-head-main">
                      <div className="chk-title-row">
                        <h3 className="chk-card-title">{zh ? grp.titleZh : grp.titleEn}</h3>
                        {groups.length > 1 && <span className="chk-pill is-muted">{grp.count}</span>}
                        {filter !== "high" && grp.highCount > 0 && (
                          <span className="chk-pill is-danger">
                            {zh ? `${grp.highCount}\u00A0高风险` : `${grp.highCount} high`}
                          </span>
                        )}
                        {filter !== "protected" && grp.lockedCount > 0 && (
                          <span className="chk-pill is-warn">
                            <Lock size={11} aria-hidden="true" />
                            <span>{zh ? `${grp.lockedCount}\u00A0受保护` : `${grp.lockedCount} protected`}</span>
                          </span>
                        )}
                        {grp.reclaimableBytes > 0 && (
                          <span className="chk-size-tag">{formatBytes(grp.reclaimableBytes)}</span>
                        )}
                      </div>
                      {filter === "all" && <p className="chk-card-desc">{zh ? grp.descZh : grp.descEn}</p>}
                    </div>
                  </div>

                  <div className="chk-item-list">
                    {grp.items.map((item) => {
                      const prov = item.provenance;
                      const suffixes = Object.entries(prov?.suffixDistribution ?? {});
                      const nonCacheSet = new Set(prov?.visibleNonCacheSuffixes ?? prov?.nonCacheSuffixes ?? []);
                      const isLocked = Boolean(prov?.reverseLocked);
                      const isBusy = busyKey === item.findingKey;
                      const copyKey = `chk-path-${item.findingKey}`;
                      return (
                        <article key={item.findingKey} className="chk-item-row" data-finding-key={item.findingKey}>
                          <input
                            type="checkbox"
                            className="chk-checkbox"
                            checked={selectedSet.has(item.findingKey)}
                            onChange={() => toggleKey(item.findingKey)}
                            aria-label={item.title}
                          />
                          <div className="chk-item-body">
                            <div className="chk-item-head">
                              <strong>{item.title}</strong>
                              {item.severity === "high" && (
                                <span className="chk-pill is-danger">{zh ? "高风险" : "High"}</span>
                              )}
                              {delta?.hasPrevious && item.deltaStatus === "new" && (
                                <span className="chk-pill is-info">{zh ? "新增" : "New"}</span>
                              )}
                              {item.deltaStatus === "woken" && (
                                <span className="chk-pill is-warn">
                                  {item.wakeupReason === "expired"
                                    ? zh ? "到期唤醒" : "Expired wakeup"
                                    : zh ? "状态已变化" : "State changed"}
                                </span>
                              )}
                              {item.sizeBytes ? <span className="chk-size-tag">{formatBytes(item.sizeBytes)}</span> : null}
                            </div>

                            <p className="chk-item-summary">{item.summary}</p>

                            {/* Provenance Reverse Lock & Non-cache Suffix Distribution */}
                            {(isLocked || suffixes.length > 0 || (item.wakeupChanges?.length ?? 0) > 0) && (
                              <div className="chk-evidence-strip">
                                {isLocked && (
                                  <div className="chk-lock-callout" data-slot="provenance-lock-badge">
                                    <Lock size={12} aria-hidden="true" />
                                    <span>
                                      {zh ? "需要手动确认 · " : "Manual review · "}
                                      {(prov?.lockReasons ?? []).join(" · ")}
                                    </span>
                                  </div>
                                )}
                                {suffixes.length > 0 && (
                                  <div className="chk-suffix-row" data-slot="dir-suffix-distribution">
                                    <span className="chk-suffix-meta">
                                      {zh ? "后缀分布：" : "Suffixes: "}
                                    </span>
                                    {suffixes.map(([suf, cnt]) => (
                                      <span
                                        key={suf}
                                        className={`chk-suffix-chip${nonCacheSet.has(suf) ? " is-noncache" : ""}`}
                                      >
                                        {suf} ×{cnt}
                                      </span>
                                    ))}
                                    {prov?.latestFileMtimeIso && (
                                      <span className="chk-suffix-meta">
                                        {zh
                                          ? `· 最新修改 ${formatUtcMinute(prov.latestFileMtimeIso)}`
                                          : `· Latest mtime ${formatUtcMinute(prov.latestFileMtimeIso)}`}
                                      </span>
                                    )}
                                  </div>
                                )}
                                {item.wakeupChanges && item.wakeupChanges.length > 0 && (
                                  <div className="chk-wakeup-note">
                                    {zh ? "跨桶变更：" : "Bucket change: "}
                                    {item.wakeupChanges.join(" ; ")}
                                  </div>
                                )}
                              </div>
                            )}

                            <div className="chk-item-footer">
                              <details className="chk-inline-details">
                                <summary>{zh ? "详情与建议" : "Details & action"}</summary>
                                <div className="chk-detail-box">
                                  {item.displayPath && (
                                    <div className="chk-detail-line">
                                      <span className="mono">{item.displayPath}{item.line ? `:${item.line}` : ""}</span>
                                      <button
                                        type="button"
                                        className="wb-btn-ghost"
                                        onClick={() => onCopy(copyKey, item.path || item.displayPath || "")}
                                      >
                                        {copiedKey === copyKey ? <Check size={11} aria-hidden="true" /> : <Copy size={11} aria-hidden="true" />}
                                        <span>{copiedKey === copyKey ? (zh ? "已复制" : "Copied") : zh ? "复制路径" : "Copy path"}</span>
                                      </button>
                                    </div>
                                  )}
                                  {item.suggestedAction && <p className="chk-item-summary">{item.suggestedAction}</p>}
                                  {item.stateFingerprint && (
                                    <div className="chk-fp-line mono">
                                      fp:{item.stateFingerprint} · matter={item.stateBuckets?.matterStatus || "none"}
                                      {item.stateBuckets?.sizeBucket ? ` · size=${item.stateBuckets.sizeBucket}` : ""}
                                    </div>
                                  )}
                                </div>
                              </details>
                              <button
                                type="button"
                                className="wb-btn-ghost"
                                disabled={isBusy}
                                title={zh ? "暂缓 14 天，状态变化时重新提醒" : "Pause for 14 days or until the state changes"}
                                onClick={() => void handleSuppress(item, 14)}
                              >
                                <EyeOff size={12} aria-hidden="true" />
                                <span>{zh ? "暂缓 14 天" : "Snooze 14d"}</span>
                              </button>
                            </div>
                          </div>
                        </article>
                      );
                    })}
                  </div>
                </section>
              ))}
            </div>
          )}

          {/* Suppressed Items Section */}
          <details className="chk-fold chk-history">
            <summary>{zh ? "历史故障与 CI 防护" : "Historical fixes and CI checks"}</summary>
            {checkup?.regressionReview ? (
              <RegressionCard review={checkup.regressionReview} copiedKey={copiedKey} onCopy={onCopy} />
            ) : <>
              <button type="button" className="wb-btn-ghost" disabled={checkingHistory || scanning} onClick={checkHistory}>
                {checkingHistory ? (zh ? "读取中…" : "Reading…") : (zh ? "只看当前仓库" : "Check this repo only")}
              </button>
              {historyError && <p role="alert">{zh ? "无法读取当前仓库。" : "Could not read the current checkout."}</p>}
              {boundHistory && <RegressionCard bound review={boundHistory} copiedKey={copiedKey} onCopy={onCopy} />}
            </>}
          </details>

          {suppressed.length > 0 && (
            <details className="chk-card chk-fold" data-slot="checkup-suppressed-list">
              <summary>
                {zh
                  ? `已暂缓（${suppressed.length}\u00A0项，状态变化或到期后重新提醒）`
                  : `Suppressed by state fingerprint (${suppressed.length} · auto-wakes on expiry or bucket change)`}
              </summary>
              <div className="chk-item-list">
                {suppressed.map((item) => (
                  <div key={item.findingKey} className="chk-item-row">
                    <div className="chk-item-body">
                      <div className="chk-item-head">
                        <strong>{item.title}</strong>
                        <span className="chk-pill is-muted">
                          {zh
                            ? `到期 ${formatUtcMinute(item.suppression?.expiresAt)}`
                            : `Expires ${formatUtcMinute(item.suppression?.expiresAt)}`}
                        </span>
                      </div>
                      <p className="chk-item-summary">{item.suppression?.reason || item.summary}</p>
                    </div>
                    <button
                      type="button"
                      className="wb-btn-ghost"
                      disabled={busyKey === item.findingKey}
                      onClick={() => void handleUnsuppress(item.findingKey)}
                    >
                      <RotateCcw size={12} aria-hidden="true" />
                      <span>{zh ? "恢复显示" : "Restore"}</span>
                    </button>
                  </div>
                ))}
              </div>
            </details>
          )}

          {/* Decision Handoff Action Bar & TOCTOU Output */}
          {selectedKeys.length > 0 && <section className="chk-handoff-bar" data-slot="checkup-handoff-panel">
            <div className="chk-handoff-head">
              <div>
                <strong>
                  {zh
                    ? `已选 ${selectedKeys.length}\u00A0项，准备交接`
                    : `${selectedKeys.length} selected for handoff`}
                </strong>
                <p className="chk-card-desc">
                  {zh
                    ? "导出前会重新核对目录和进程。目录已变动或进程编号被复用时，将阻止相关操作。"
                    : "Directories and processes are verified before export. Changes or reused process IDs block the affected actions."}
                </p>
              </div>
              <div className="chk-card-actions">
                <button
                    type="button"
                    className="wb-btn-ghost"
                    onClick={() => {
                      invalidateHandoff();
                      setSelectedKeys([]);
                    }}
                  >
                    <span>{zh ? "清空选择" : "Clear"}</span>
                </button>
                <button
                  type="button"
                  data-action="export-checkup-handoff"
                  className="wb-btn-primary"
                  disabled={selectedKeys.length === 0 || handoffLoading || scanning}
                  onClick={() => void handleBuildHandoff()}
                >
                  <Copy size={13} aria-hidden="true" />
                  <span>
                    {handoffLoading
                      ? zh ? "正在实时复核..." : "Verifying…"
                      : zh ? `复核并生成交接内容 (${selectedKeys.length})` : `Verify & Build Handoff (${selectedKeys.length})`}
                  </span>
                </button>
              </div>
            </div>

            {handoffResult && (
              <div className="chk-handoff-result">
                {handoffResult.blockedCount > 0 && (
                  <div className="chk-toctou-blocked" role="alert" data-slot="toctou-blocked-alert">
                    <div className="chk-title-row">
                      <AlertTriangle size={14} aria-hidden="true" />
                      <strong>
                        {zh
                          ? `重新核对时拦下 ${handoffResult.blockedCount}\u00A0项（已拒绝生成破坏性命令）`
                          : `Recheck blocked ${handoffResult.blockedCount} item(s) — destructive commands refused`}
                      </strong>
                    </div>
                    <ul className="chk-blocked-list">
                      {handoffResult.blockedItems.map((b) => (
                        <li key={b.findingKey}>
                          <span className="mono">[{b.code}]</span> {b.title} — {b.reason}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                <div className="chk-handoff-copy-row">
                  <span className="text-muted">
                    {zh
                      ? `已复核通过 ${handoffResult.verifiedCount}\u00A0项 · 阻断 ${handoffResult.blockedCount}\u00A0项`
                      : `Verified ${handoffResult.verifiedCount} · Blocked ${handoffResult.blockedCount}`}
                  </span>
                  <button
                    type="button"
                    className="wb-btn-primary"
                    onClick={() => onCopy("checkup-handoff-md", handoffResult.handoffMarkdown)}
                  >
                    {copiedKey === "checkup-handoff-md" ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
                    <span>
                      {copiedKey === "checkup-handoff-md"
                        ? zh ? "已复制 Handoff" : "Copied Handoff"
                        : zh ? "复制 Decision Handoff" : "Copy Decision Handoff"}
                    </span>
                  </button>
                </div>

                <details className="chk-fold" open>
                  <summary>{zh ? "预览 Handoff 内容" : "Preview Decision Handoff"}</summary>
                  <pre className="chk-handoff-pre">{handoffResult.handoffMarkdown}</pre>
                </details>
              </div>
            )}
          </section>}
        </>
      )}
    </div>
  );
}
