import { Component, type ReactNode } from "react";

/**
 * A local error boundary: a crash inside one panel must not blank the whole
 * page. It renders the error message in place of the panel and keeps the rest
 * of the dashboard alive.
 */
export class ErrorBoundary extends Component<
  { children: ReactNode; label?: string },
  { error: Error | null }
> {
  state = { error: null as Error | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: { componentStack?: string }) {
    // eslint-disable-next-line no-console
    console.error(`[${this.props.label ?? "panel"}] crashed:`, error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <div className="panel p-4">
          <div className="text-sm font-medium mb-1">
            {this.props.label ?? "Panel"} failed to render
          </div>
          <div className="text-xs text-red-400 mono">
            {this.state.error.message}
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
