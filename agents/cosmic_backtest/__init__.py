"""
cosmic_backtest - point-in-time backtest of the deterministic Cosmic engine (agents/cosmic_engine).

What it measures: the RULEBOOK, as the engine executes it, replayed over past trading days with
nothing but the decision timestamp as input. It does not measure the published Cosmic Macro report,
which is still written by the LLM (the engine runs in shadow mode); that needs a forward ledger of
live reports, because an LLM cannot be replayed into the past without knowing what happened.

Modules:
    instruments  engine target -> price series, with a quality label (direct / proxy / basket)
    prices       Yahoo closes cached on disk, baskets, point-in-time accessors
    replay       the engine as of a past date (02:30 UTC = 08:00 IST warmup time)
    scoring      forward returns, base rates, episodes, slices, block-bootstrap intervals
    runner       one run end to end, persisted under data/cosmic_backtest/runs/<run_id>/
    routes       admin API (separate worker process per run)
    cli          python -m agents.cosmic_backtest.cli --help
"""
