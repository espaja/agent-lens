import { useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  Clock3,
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
  runCheckupScan,
  suppressCheckupItem,
  unsuppressCheckupItem,
} from "../../api/checkupClient";
import { useLocale } from "../../i18n/locale";
import type {
  CheckupFinding,
  CheckupHandoffResponse,
  CheckupViewResponse,
} from "../../types/checkup";
import { normalizeManageError } from "../../utils/errorMessages";
import type { CopyHandler } from "./types";

function formatBytes(bytes?: number): string {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(1)}\u00A0GiB`;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)}\u00A0MiB`;
  if (n >= 1024) return `${Math.round(n / 1024)}\u00A0KiB`;
  return `${n}\u00A0B`;
}

function formatIsoShort(iso?: string): string {
  const s = (iso || "").trim();
  if (!s) return "—";
  return s.length >= 16 && s.includes("T") ? `${s.slice(0, 10)} ${s.slice(11, 16)} UTC` : s;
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
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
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

  const lowRiskHandoffKeys = useMemo(() => {
    const items = checkup?.lowRiskBundle?.items ?? [];
    return items.filter((it) => !it.fixable).map((it) => it.findingKey);
  }, [checkup]);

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
  const lowRisk = checkup?.lowRiskBundle;
  const prof = checkup?.profilerSummary;
  const groups = (checkup?.decisionGroups ?? []).filter((g) => g.count > 0);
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
            <h2 className="chk-title">{zh ? "每周环境与 AI 治理体检" : "Weekly Environment & AI Checkup"}</h2>
            {checkup?.overdue ? (
              <span className="chk-pill is-warn">
                <Clock3 size={12} aria-hidden="true" />
                <span>
                  {!hasSnapshot
                    ? zh ? "尚未运行" : "Never run"
                    : zh
                      ? `已过 ${Math.floor(checkup.ageDays ?? 0)}\u00A0天`
                      : `${Math.floor(checkup.ageDays ?? 0)}d old`}
                </span>
              </span>
            ) : scanIncomplete ? (
              <span className="chk-pill is-warn">
                <AlertTriangle size={12} aria-hidden="true" />
                <span>{zh ? "扫描不完整" : "Incomplete scan"}</span>
              </span>
            ) : (
              <span className="chk-pill is-ready">
                <ShieldCheck size={12} aria-hidden="true" />
                <span>{zh ? "快照有效" : "Fresh snapshot"}</span>
              </span>
            )}
          </div>
          <p className="chk-subtitle">
            {hasSnapshot
              ? zh
                ? `只读快照：${formatIsoShort(checkup?.scannedAt)} · 常规浏览不重扫，仅显式触发更新。`
                : `Read-only snapshot from ${formatIsoShort(checkup?.scannedAt)}. Browsing reads disk state without rescanning.`
              : zh
                ? "本地纯确定性扫描（零模型、零外网），覆盖多端配置、规则瘦身、活跃仓与本工具存储。"
                : "Deterministic local checkup (zero LLM, zero network) across multi-agent configs, rules, active repos, and Backread storage."}
          </p>
        </div>
        <div className="chk-header-actions">
          <button
            type="button"
            data-action="run-checkup"
            className="wb-btn-primary"
            disabled={scanning}
            onClick={() => void handleRunScan()}
          >
            <RefreshCw size={13} className={scanning ? "is-spinning" : ""} aria-hidden="true" />
            <span>{scanning ? (zh ? "正在体检..." : "Scanning...") : zh ? "立即运行体检" : "Run Checkup"}</span>
          </button>
        </div>
      </header>

      {actionError && (
        <div className="inline-banner is-warn" role="alert">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>{actionError}</span>
        </div>
      )}

      {hasSnapshot && scanIncomplete && (
        <div className="inline-banner is-warn" role="alert" data-slot="checkup-scan-incomplete-banner">
          <AlertTriangle size={14} aria-hidden="true" />
          <span>
            {zh
              ? `本次体检扫描不完整：${scanFailureCount}\u00A0项探测失败${unverifiedCount > 0 ? `，另有 ${unverifiedCount}\u00A0项历史发现未复核（未计为已解决）` : ""}。请排查失败项后重新运行体检。`
              : `Checkup scan incomplete: ${scanFailureCount} probe failure(s)${unverifiedCount > 0 ? `, ${unverifiedCount} prior finding(s) unverified (not counted as resolved)` : ""}. Resolve unreadable configs or failed probes and re-run.`}
          </span>
        </div>
      )}

      {!hasSnapshot ? (
        <div className="chk-empty-card">
          <ShieldCheck size={20} aria-hidden="true" />
          <div className="chk-empty-copy">
            <strong>{zh ? "还没有已落盘的周检快照" : "No persisted weekly checkup snapshot yet"}</strong>
            <p className="text-muted">
              {zh
                ? "点击上方「立即运行体检」或在终端执行 `backread checkup`，即可生成压缩决策视图与 TOCTOU 防护 Handoff。"
                : "Click Run Checkup above or run `backread checkup` in a terminal to build a compressed decision snapshot."}
            </p>
          </div>
        </div>
      ) : (
        <>
          {/* Weekly Delta + Session Evidence Strip */}
          <div className="chk-metrics-bar">
            <div className="chk-metric">
              <span className="chk-metric-label">{zh ? "待决策" : "Active"}</span>
              <strong className="chk-metric-val">{summary?.totalActiveCount ?? 0}</strong>
            </div>
            <div className="chk-metric">
              <span className="chk-metric-label">{zh ? "本周新增" : "New"}</span>
              <strong className="chk-metric-val">{delta?.newCount ?? 0}</strong>
            </div>
            <div className="chk-metric">
              <span className="chk-metric-label">{zh ? "状态唤醒" : "Woken"}</span>
              <strong className="chk-metric-val">{delta?.wokenCount ?? 0}</strong>
            </div>
            <div className="chk-metric">
              <span className="chk-metric-label">{zh ? "已解决" : "Resolved"}</span>
              <strong className="chk-metric-val">{delta?.resolvedCount ?? 0}</strong>
            </div>
            <div className="chk-metric">
              <span className="chk-metric-label">{zh ? "血缘保护锁" : "Protected"}</span>
              <strong className="chk-metric-val">{summary?.reverseLockedCount ?? 0}</strong>
            </div>
            <div className="chk-metric">
              <span className="chk-metric-label">{zh ? "常驻规则税" : "Rule tax"}</span>
              <strong className="chk-metric-val">
                ~{prof?.rulesPreloadTokensPerTurn ?? 0}{zh ? "\u00A0tok/轮" : "\u00A0tok/turn"}
              </strong>
            </div>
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
              <details className="chk-fold">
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
          {groups.length === 0 && (lowRisk?.count ?? 0) === 0 ? (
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
                        <span className="chk-pill is-muted">{grp.count}</span>
                        {grp.highCount > 0 && (
                          <span className="chk-pill is-danger">
                            {zh ? `${grp.highCount}\u00A0高风险` : `${grp.highCount} high`}
                          </span>
                        )}
                        {grp.lockedCount > 0 && (
                          <span className="chk-pill is-warn">
                            <Lock size={11} aria-hidden="true" />
                            <span>{zh ? `${grp.lockedCount}\u00A0受血缘保护` : `${grp.lockedCount} protected`}</span>
                          </span>
                        )}
                        {grp.reclaimableBytes > 0 && (
                          <span className="chk-size-tag">{formatBytes(grp.reclaimableBytes)}</span>
                        )}
                      </div>
                      <p className="chk-card-desc">{zh ? grp.descZh : grp.descEn}</p>
                    </div>
                  </div>

                  <div className="chk-item-list">
                    {grp.items.map((item) => {
                      const prov = item.provenance;
                      const suffixes = Object.entries(prov?.suffixDistribution ?? {});
                      const nonCacheSet = new Set(prov?.nonCacheSuffixes ?? []);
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
                              {item.deltaStatus === "new" && (
                                <span className="chk-pill is-info">{zh ? "新增" : "New"}</span>
                              )}
                              {item.deltaStatus === "woken" && (
                                <span className="chk-pill is-warn">
                                  {item.wakeupReason === "expired"
                                    ? zh ? "到期唤醒" : "Expired wakeup"
                                    : zh ? "状态跨桶唤醒" : "State changed"}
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
                                      {zh ? "血缘反向保护锁（强制人工决策）：" : "Provenance lock (manual decision): "}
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
                                          ? `· 最新修改 ${formatIsoShort(prov.latestFileMtimeIso)}`
                                          : `· Latest mtime ${formatIsoShort(prov.latestFileMtimeIso)}`}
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
                                title={zh ? "14 天内若状态指纹未跨桶则不再提醒" : "Suppress for 14d; auto-wakes if state bucket changes"}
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
          {suppressed.length > 0 && (
            <details className="chk-card chk-fold" data-slot="checkup-suppressed-list">
              <summary>
                {zh
                  ? `已按分桶指纹暂缓（${suppressed.length}\u00A0项，状态跨桶或到期将自动唤醒）`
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
                            ? `到期 ${formatIsoShort(item.suppression?.expiresAt)}`
                            : `Expires ${formatIsoShort(item.suppression?.expiresAt)}`}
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
          <section className="chk-handoff-bar" data-slot="checkup-handoff-panel">
            <div className="chk-handoff-head">
              <div>
                <strong>
                  {zh
                    ? `已选 ${selectedKeys.length}\u00A0项准备导出 Decision Handoff`
                    : `${selectedKeys.length} item(s) selected for Decision Handoff`}
                </strong>
                <p className="chk-card-desc">
                  {zh
                    ? "导出前将实时复核进程指纹与目录修改时间；任何漂移或 PID 复用项都会标红阻断并拒绝生成破坏性命令。"
                    : "Live TOCTOU check runs before export; drifted directories or reused PIDs are blocked with zero destructive commands."}
                </p>
              </div>
              <div className="chk-card-actions">
                {selectedKeys.length > 0 && (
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
                )}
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
                      ? zh ? "正在实时复核..." : "Verifying TOCTOU..."
                      : zh ? `复核并生成 Handoff (${selectedKeys.length})` : `Verify & Build Handoff (${selectedKeys.length})`}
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
                          ? `TOCTOU 实时复核阻断 ${handoffResult.blockedCount}\u00A0项（已拒绝生成破坏性命令）`
                          : `TOCTOU check blocked ${handoffResult.blockedCount} item(s) — destructive commands refused`}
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
          </section>
        </>
      )}
    </div>
  );
}
