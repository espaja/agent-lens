"""Read-only local terminal bridge adapters (zero PTY ownership, no keystroke injection)."""

from .capabilities import probe_bridge_capabilities
from .mirror import capture_tmux_snapshot, focus_host_terminal

__all__ = ["probe_bridge_capabilities", "capture_tmux_snapshot", "focus_host_terminal"]
