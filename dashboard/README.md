# Private dashboards (claude.ai)

Both are claude.ai "Data" artifacts, private to the owner.

- **Live (current):** https://claude.ai/artifact/6cQ9gsehWhRLv3ooh9jUH4. Real-money orders, fills, hedges and limits, plus the
  paper results the bot still bases its decisions on. Reference copy of the page: `live/`.
  Data: `scripts/live_export.py` (live_*.csv) and `scripts/dashboard_export.py` (summary as paper_summary, learning, postmortem).
- **Paper (archived 2026-12-17, the day the bot went live):** https://claude.ai/artifact/EJAd4JYHaQT9C4o3o5k9pT. Frozen, not
  refreshed. Reference copy of the page: `index.html`.

Archiving the paper page changed nothing in the bot. The collector still runs the paper tests, and the learner, the fill-rate
ranking and the post-mortems read that data straight from the `price-data` branch, never from a dashboard.

The live logs stay on the Oracle server (this repo is public), so:

- the hourly cloud routine refreshes the three paper datasets (paper_summary, learning, postmortem)
- the six live_* datasets have no automatic refresh yet; update them by hand as below. Any automatic refresh must run in the
  cloud, not on the owner's Mac.

By hand:

    scp 'ubuntu@SERVER:~/hedger-data/live_*' /tmp/live-logs/
    git fetch --depth 1 --filter=blob:none origin +price-data:refs/remotes/origin/price-data +hedger-data:refs/remotes/origin/hedger-data
    mkdir -p /tmp/pd/data/paper && git archive origin/price-data:data/paper | tar -x -C /tmp/pd/data/paper
    python scripts/dashboard_export.py --data /tmp/pd/data --out /tmp/dash
    python scripts/live_export.py --data /tmp/pd/data --hedger /tmp/live-logs --out /tmp/live

Live orders, fills, status and account balances are never written to this repo (it is public).
