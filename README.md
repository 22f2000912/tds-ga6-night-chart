# TDS GA6 - The chart without a CSV

`report.json` was produced unattended by an agent (`agent/night_agent_v4.py`).

- It polls the GA6 status endpoint every 30 seconds.
- When a chart opens it loads the chart in headless Chromium and reads the exact
  series values from the chart's own data (chart-library objects, network
  responses, SVG/ARIA labels, tooltips), rounds them to whole dollars and
  writes `report.json`.
- It commits, pushes and submits the commit permalink automatically.

See `extract.txt` for the full extraction script and how to reproduce.
No sign-in links, tokens or emails are stored in this repository.

Last run: 2026-12-18 01:44:02 IST  -  candidate source: `script-json:$.points[*].image`
