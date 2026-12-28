import { useCallback, useEffect, useRef, useState } from "react";
import { Radio, RefreshCw, Terminal } from "lucide-react";
import {
  consumeLiveInbox,
  fetchBridgeCapabilities,
  fetchObserverStatus,
  installObserver,
  uninstallObserver,
} from "../../api/attentionClient";
import { readUrlMockState } from "../../api/client";
import { t, useLocale } from "../../i18n/locale";
import type {
  BridgeCapabilitiesResponse,
  ObserverAgentStatus,
  ObserverInstallResponse,
  ObserverStatusResponse,
} from "../../types/attention";

const observerOrder = { codex: 0, claude: 1, pi: 2 };

export interface ObserverInitialData {
  status: ObserverStatusResponse | null;
  bridge: BridgeCapabilitiesResponse | null;
  error: string | null;
  loaded: boolean;
  onReload: () => Promise<void>;
}

export interface ObserverSettingsProps {
  mockState?: string | null;
  onMutated?: () => void;
  externalData?: ObserverInitialData;
}

type ObserverNoticeState =
  | { kind: "installed"; path: string; backupPath?: string }
  | { kind: "removed"; backupPath?: string }
  | { kind: "drained"; ingested: number; quarantined: number; duplicates: number }
  | null;

type ObserverErrorState =
  | { kind: "raw"; message: string }
  | { kind: "key"; key: "loadFailed" | "previewFailed" | "installFailed" | "uninstallFailed" | "drainFailed" }
  | null;

export function ObserverSettings({ mockState, onMutated, externalData }: ObserverSettingsProps) {
  const locale = useLocale();
  const effectiveMock = mockState === undefined ? readUrlMockState() : mockState;
  const [localStatus, setLocalStatus] = useState<ObserverStatusResponse | null>(null);
  const [localBridge, setLocalBridge] = useState<BridgeCapabilitiesResponse | null>(null);
  const [busyAgent, setBusyAgent] = useState<string | null>(null);
  const [preview, setPreview] = useState<ObserverInstallResponse | null>(null);
  const [confirmUninstall, setConfirmUninstall] = useState<ObserverAgentStatus | null>(null);
  const [notice, setNotice] = useState<ObserverNoticeState>(null);
  const [localError, setLocalError] = useState<ObserverErrorState>(null);
  const readSeq = useRef(0);

  const status = externalData ? externalData.status : localStatus;
  const bridge = externalData ? externalData.bridge : localBridge;
  const error: ObserverErrorState = localError ?? (externalData?.error ? { kind: "raw", message: externalData.error } : null);

  const load = useCallback(async () => {
    if (externalData) {
      setLocalError(null);
      await externalData.onReload();
      return;
    }
    const seq = ++readSeq.current;
    void fetchBridgeCapabilities(effectiveMock).catch(() => null).then((br) => {
      if (seq === readSeq.current) setLocalBridge(br);
    });
    try {
      const obs = await fetchObserverStatus(effectiveMock);
      if (seq !== readSeq.current) return;
      setLocalStatus(obs);
      setLocalError(null);
    } catch (err: unknown) {
      if (seq !== readSeq.current) return;
      setLocalStatus(null);
      setLocalError(err instanceof Error && err.message ? { kind: "raw", message: err.message } : { kind: "key", key: "loadFailed" });
    }
  }, [effectiveMock, externalData]);

  useEffect(() => {
    if (externalData) return;
    void load();
    return () => { readSeq.current += 1; };
  }, [load, externalData]);

  const handlePreviewInstall = async (ag: ObserverAgentStatus) => {
    if (effectiveMock) return;
    setBusyAgent(ag.agent);
    setLocalError(null);
    setNotice(null);
    setConfirmUninstall(null);
    try {
      const res = await installObserver({
        agent: ag.agent,
        dryRun: true,
        revision: ag.revision,
      });
      setPreview(res);
    } catch (err: unknown) {
      setLocalError(err instanceof Error && err.message ? { kind: "raw", message: err.message } : { kind: "key", key: "previewFailed" });
    } finally {
      setBusyAgent(null);
    }
  };

  const handleConfirmInstall = async () => {
    if (!preview || effectiveMock) return;
    setBusyAgent(preview.agent);
    setLocalError(null);
    try {
      const res = await installObserver({
        agent: preview.agent as "pi" | "claude" | "codex",
        dryRun: false,
        confirmed: true,
        revision: preview.revision,
      });
      setPreview(null);
      setNotice({
        kind: "installed",
        path: res.displayPath || res.agent,
        backupPath: res.backupPath || undefined,
      });
      await load();
      onMutated?.();
    } catch (err: unknown) {
      setLocalError(err instanceof Error && err.message ? { kind: "raw", message: err.message } : { kind: "key", key: "installFailed" });
    } finally {
      setBusyAgent(null);
    }
  };

  const handleConfirmUninstall = async () => {
    if (!confirmUninstall || effectiveMock) return;
    setBusyAgent(confirmUninstall.agent);
    setLocalError(null);
    try {
      const res = await uninstallObserver({
        agent: confirmUninstall.agent,
        confirmed: true,
        revision: confirmUninstall.revision,
      });
      setConfirmUninstall(null);
      setNotice({
        kind: "removed",
        backupPath: res.backupPath || undefined,
      });
      await load();
      onMutated?.();
    } catch (err: unknown) {
      setLocalError(err instanceof Error && err.message ? { kind: "raw", message: err.message } : { kind: "key", key: "uninstallFailed" });
    } finally {
      setBusyAgent(null);
    }
  };

  const handleDrain = async () => {
    if (effectiveMock) return;
    setBusyAgent("drain");
    setLocalError(null);
    setNotice(null);
    try {
      const res = await consumeLiveInbox();
      if (!res.ok) {
        setLocalError(res.error ? { kind: "raw", message: res.error } : { kind: "key", key: "drainFailed" });
      } else {
        setNotice({
          kind: "drained",
          ingested: res.ingested,
          quarantined: res.quarantined,
          duplicates: res.duplicates,
        });
      }
      await load();
    } catch (err: unknown) {
      setLocalError(err instanceof Error && err.message ? { kind: "raw", message: err.message } : { kind: "key", key: "drainFailed" });
    } finally {
      setBusyAgent(null);
    }
  };

  const noticeText = (() => {
    if (!notice) return "";
    if (notice.kind === "installed") {
      return notice.backupPath
        ? t("attention.observer.noticeInstalledBackup", { path: notice.path, backup: notice.backupPath }, locale)
        : t("attention.observer.noticeInstalled", { path: notice.path }, locale);
    }
    if (notice.kind === "removed") {
      return notice.backupPath
        ? t("attention.observer.noticeRemovedBackup", { backup: notice.backupPath }, locale)
        : t("attention.observer.noticeRemoved", undefined, locale);
    }
    return t(
      "attention.observer.noticeDrained",
      { ingested: notice.ingested, quarantined: notice.quarantined, duplicates: notice.duplicates },
      locale,
    );
  })();

  const errorText = error
    ? error.kind === "raw"
      ? error.message
      : t(`attention.observer.${error.key}`, undefined, locale)
    : "";

  const processingCount = status?.liveInbox.processingCount ?? 0;
  const canDrain = Boolean(!effectiveMock && status && (status.liveInbox.pendingCount > 0 || processingCount > 0));
  const readyLabel = t("attention.observer.bridgeReady", undefined, locale);
  const offLabel = t("attention.observer.bridgeOff", undefined, locale);

  return (
    <section className="br-observer-panel" data-slot="observer-settings">
      <div className="br-observer-head">
        <div>
          <h3 className="br-observer-title">
            <Radio size={13} aria-hidden="true" />{" "}
            {t("attention.observer.title", undefined, locale)}
          </h3>
          <p className="br-observer-sub">{t("attention.observer.subtitle", undefined, locale)}</p>
        </div>
        <button
          type="button"
          className="wb-btn-ghost"
          aria-label={t("attention.observer.refresh", undefined, locale)}
          title={t("attention.observer.refresh", undefined, locale)}
          onClick={() => void load()}
        >
          <RefreshCw size={12} aria-hidden="true" />
        </button>
      </div>

      {effectiveMock && <p className="br-observer-sub">{t("attention.observer.mockNotice", undefined, locale)}</p>}
      {errorText && <p role="alert" className="br-alert">{errorText}</p>}
      {noticeText && <p role="status" className="br-observer-notice">{noticeText}</p>}

      {status && (
        <>
          <div className="br-observer-inbox-bar">
            <span>
              {t(
                "attention.observer.inbox",
                {
                  stored: status.liveInbox.storedEvents,
                  pending: status.liveInbox.pendingCount,
                  processing: processingCount,
                  quarantine: status.liveInbox.quarantineCount,
                },
                locale,
              )}
            </span>
            {canDrain && (
              <button
                type="button"
                className="wb-btn-ghost"
                disabled={busyAgent === "drain"}
                onClick={() => void handleDrain()}
              >
                {t("attention.observer.drain", undefined, locale)}
              </button>
            )}
          </div>

          <div className="br-observer-grid">
            {[...status.agents].sort((a, b) => observerOrder[a.agent] - observerOrder[b.agent]).map((ag) => (
              <article key={ag.agent} className="br-observer-card">
                <div className="br-observer-card-top">
                  <strong>{ag.label}</strong>
                  <span className={`br-observer-badge${ag.installed ? " is-on" : ""}`}>
                    {t(
                      ag.installed ? "attention.observer.installed" : "attention.observer.notInstalled",
                      undefined,
                      locale,
                    )}
                  </span>
                </div>
                <code className="br-observer-path">{ag.displayPath}</code>
                <p className="br-observer-note">{t("attention.observer.note." + ag.agent, undefined, locale)}</p>
                <div className="br-observer-actions">
                  {!ag.installed ? (
                    <button
                      type="button"
                      className="pb-action-btn"
                      disabled={Boolean(effectiveMock) || busyAgent !== null}
                      onClick={() => void handlePreviewInstall(ag)}
                    >
                      {t("attention.observer.previewInstall", undefined, locale)}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="wb-btn-ghost"
                      disabled={Boolean(effectiveMock) || busyAgent !== null}
                      onClick={() => {
                        setPreview(null);
                        setConfirmUninstall(ag);
                      }}
                    >
                      {t("attention.observer.uninstall", undefined, locale)}
                    </button>
                  )}
                </div>
              </article>
            ))}
          </div>
        </>
      )}

      {preview && (
        <div className="br-observer-preview" role="region">
          <div className="br-observer-card-top">
            <strong>{preview.displayPath}</strong>
            <div className="br-observer-actions">
              <button type="button" className="wb-btn-ghost" onClick={() => setPreview(null)}>
                {t("common.action.cancel", undefined, locale)}
              </button>
              <button
                type="button"
                className="pb-action-btn"
                disabled={busyAgent !== null}
                onClick={() => void handleConfirmInstall()}
              >
                {t("attention.observer.confirmInstall", undefined, locale)}
              </button>
            </div>
          </div>
          <pre className="br-pm-code">{preview.previewContent}</pre>
        </div>
      )}

      {confirmUninstall && (
        <div className="br-observer-preview" role="region">
          <div className="br-observer-card-top">
            <strong>{confirmUninstall.label} · {confirmUninstall.displayPath}</strong>
            <div className="br-observer-actions">
              <button type="button" className="wb-btn-ghost" onClick={() => setConfirmUninstall(null)}>
                {t("common.action.cancel", undefined, locale)}
              </button>
              <button
                type="button"
                className="pb-action-btn"
                disabled={busyAgent !== null}
                onClick={() => void handleConfirmUninstall()}
              >
                {t("attention.observer.confirmUninstall", undefined, locale)}
              </button>
            </div>
          </div>
        </div>
      )}

      {bridge && (
        <div className="br-observer-bridge-bar">
          <Terminal size={13} aria-hidden="true" />
          <span>{t("attention.observer.bridge", undefined, locale)}</span>
          <span className="br-observer-bridge-chips">
            {t(
              "attention.observer.bridgeSummary",
              {
                tmux: bridge.adapters.tmux.installed
                  ? t("attention.observer.bridgePanes", { count: bridge.adapters.tmux.activePaneCount }, locale)
                  : offLabel,
                ghostty: bridge.adapters.ghostty.installed ? readyLabel : offLabel,
                iterm2: bridge.adapters.iterm2.installed ? readyLabel : offLabel,
                terminal: bridge.adapters.terminalApp.installed ? readyLabel : offLabel,
              },
              locale,
            )}
          </span>
        </div>
      )}
    </section>
  );
}
