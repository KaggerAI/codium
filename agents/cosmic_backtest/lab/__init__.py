"""
Rule lab: fast, pre-registered tests of individual astrological rules against long price histories.

The main backtest (agents/cosmic_backtest/runner.py) replays the whole engine day by day. That
answers "how good is the engine as built", but it is too slow to try many rule ideas, and trying
many ideas on one sample manufactures false discoveries. The lab exists for the second job:

    sky.py       the sky for every day 1990-2027, computed once and cached
    natal.py     India's 1947 chart and its Ashtakavarga
    prices.py    long price histories (Sensex 1997, S&P 500 1990, commodities 2000, ...)
    rules.py     every rule, each a fixed function of the sky -> (instrument, direction, window)
    evaluate.py  scoring with development / validation / holdout periods, month-block bootstrap,
                 Benjamini-Hochberg, and a registry of everything ever evaluated
    run.py       CLI

See docs/COSMIC_BACKTEST_IMPROVEMENT_PLAN.md for the protocol and the pre-registered rule list.
"""
