# Common questions

[简体中文](zh/faq.md) · [Home](../README.md)

### Why is a session visible on Overview but missing from search?

Overview reads local event files. Search reads the last sync. Check the agent and automated-session filters, then sync again. Use `./scripts/backread sync-sessions --dry-run` to list available sources without importing.

### Does a failed call mean the session is blocked?

Check what happened next. A failed probe may be followed by a successful retry. The last-step filter selects sessions ending in a recorded failure or interruption. Any error also includes earlier failures. Neither is a process monitor.

### Why does replay differ from a matter?

Replay reconstructs a particular input snapshot. A matter can also include later decisions and manually linked notes. Compare source dates and open the cited turn. [Data and replay](architecture.md)

### Where are project settings?

Choose the project at the top of Config. Check the scan directories if it is absent. A skill in the library can be available for installation without being active there. [Configuration](config-guide.md)
