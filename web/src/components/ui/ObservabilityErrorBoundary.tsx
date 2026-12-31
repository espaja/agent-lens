import { Component, type ErrorInfo, type ReactNode } from "react";
import type { Locale } from "../../i18n/locale";
import { recordClientError } from "../../utils/observability";

export interface ObservabilityErrorBoundaryProps {
  locale: Locale;
  resetKey: string;
  children: ReactNode;
}

interface ObservabilityErrorBoundaryState {
  hasError: boolean;
  errorName: string;
  prevResetKey: string;
}

function extractSafeComponentName(componentStack?: string | null): string {
  if (!componentStack) return "RouteStage";
  const lines = componentStack.split(/\r?\n/);
  for (const rawLine of lines) {
    const match = /^\s*at\s+([A-Za-z0-9_.-]{1,48})\b/.exec(rawLine);
    if (match?.[1] && match[1] !== "ObservabilityErrorBoundary") {
      return match[1];
    }
  }
  return "RouteStage";
}

export class ObservabilityErrorBoundary extends Component<
  ObservabilityErrorBoundaryProps,
  ObservabilityErrorBoundaryState
> {
  state: ObservabilityErrorBoundaryState = {
    hasError: false,
    errorName: "",
    prevResetKey: this.props.resetKey,
  };

  static getDerivedStateFromError(error: Error): Partial<ObservabilityErrorBoundaryState> {
    return {
      hasError: true,
      errorName: error?.name ? String(error.name).slice(0, 48) : "RenderError",
    };
  }

  static getDerivedStateFromProps(
    props: ObservabilityErrorBoundaryProps,
    state: ObservabilityErrorBoundaryState,
  ): Partial<ObservabilityErrorBoundaryState> | null {
    if (props.resetKey !== state.prevResetKey) {
      return {
        hasError: false,
        errorName: "",
        prevResetKey: props.resetKey,
      };
    }
    return null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    recordClientError({
      errorName: error?.name || "RenderError",
      message: error?.message || "View failed to render",
      source: "error_boundary",
      component: extractSafeComponentName(info?.componentStack),
    });
  }

  private handleRetry = () => {
    this.setState({ hasError: false, errorName: "" });
  };

  private handleReload = () => {
    if (typeof window !== "undefined") {
      window.location.reload();
    }
  };

  render(): ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }
    const zh = this.props.locale === "zh-CN";
    return (
      <div className="state-panel" role="alert" data-slot="error-boundary-fallback">
        <p>
          {zh
            ? "当前视图渲染时遇到意外错误，顶部导航仍可切换其他页面。"
            : "This view ran into an unexpected error. You can retry or switch views from the top bar."}
        </p>
        <div className="obs-error-actions">
          <button type="button" className="mt-btn" onClick={this.handleRetry}>
            {zh ? "重试此视图" : "Retry view"}
          </button>
          <button type="button" className="wb-btn-ghost" onClick={this.handleReload}>
            {zh ? "重新加载页面" : "Reload page"}
          </button>
        </div>
      </div>
    );
  }
}
