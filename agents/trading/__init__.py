"""
Trading: your own Dhan account following one live dip strategy (admin only).

    store.py    SQLite: settings, the broker token (encrypted), your lots, order batches, orders, events
    dhan.py     DhanHQ v2 REST client (plain requests) + the scrip master
    sim.py      a simulated broker with the same methods, for dry runs
    etfs.py     which ETF to trade for each index (liquidity, tracking error, tracking difference)
    planner.py  the strategy's open lots and signals -> orders for your account, and the cash check
    notify.py   email (Resend) and optional Telegram
    service.py  the daily batch after each close, approvals, placement, fills, the watcher thread
    routes.py   /api/admin/trading/* endpoints

Nothing places an order without your approval in the admin page. Orders need a static IP whitelisted on Dhan;
reads (holdings, funds, order status) work from anywhere.
"""
