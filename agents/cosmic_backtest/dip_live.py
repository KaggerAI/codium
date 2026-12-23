"""
dip_live.py - the account strategies from dip_lab (Selective = FINAL, Scaled = BLENDED, Scaled + 6-month calls = WIDE,
Balanced, 1.5% trigger, ticket grows = BALANCED15_GROW, Other sectors: buy when a 6-month call starts = CALLSTART,
and WIDE + CALLSTART on one account = COMBO_WIDE_OTHER)
for the admin "Dip strategy" tab,
run to the latest close, with the next session's signal and a forward log.

    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_live --draws 200
    (the admin page starts the same module as a child process)

One refresh:
  1. TradingView index prices are refreshed if older than 18 hours; the engine replay gets any new trading day
     (both from dip_runner, the same inputs the variant runs use).
  2. dip_lab.prepare rebuilds the events, so the backtest runs through the latest close.
  3. For each strategy: the account backtest (Rs 1 cr, idle cash at 6.5%), its trades and open positions,
     year and month tables, curves against Nifty 50 / Nifty 500, the random-timing control, the same filters
     with no Cosmic calls, the page's other sections (dip_sections: benchmarks, sectors, groups, costs), and the
     signal for the next session.
  4. The next-session signal is appended to signal_log.jsonl once per close, so the page keeps a record of
     what the rules said on each day from the freeze date on.

The engine replay is a pure function of the date, so the backtest run through today IS the paper account:
the page reports trades after each strategy's freeze date separately.

Output: data/cosmic_backtest/dip_live/{status.json, latest.json, signal_log.jsonl, log.txt}
"""

import argparse
import datetime
import json
import os
import sys
import time
import traceback

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_lab as L, dip_gold, dip_prices, dip_sections, dip_strategy as ds
from agents.cosmic_backtest.dip_runner import Status, _clean, ensure_replay, read_json, refresh_prices, write_json
from agents.cosmic_backtest.prices import data_dir

FROZEN_ON = "2026-12-05"   # the rules were chosen on data up to this day; later trades are out of sample
HYBRID_FROZEN_ON = "2026-12-14"

# Each rule is {"rule": what it says, "why": the reason}. The figures in "why" come from re-running the
# 2008-2026 backtest with that one rule removed or changed (scratch ablation, 2026-12-05). The rules were picked
# on the same data, so they explain why a rule is there, not how much it will add from here on.
_R = lambda rule, why="": {"rule": rule, "why": why}

_VOL_RULE = ("The volatility multiplier is 20% divided by the index's volatility (how much it typically swings in "
             "a year, measured over the last 60 sessions), kept between 0.5x and 2x.")
_VOL_WHY = ("A rupee in a jumpy index moves the account more than a rupee in a calm one. The multiplier buys less of "
            "the jumpy one and more of the calm one, so each buy carries about the same risk. On a Rs 1 crore account "
            "a base buy of 5% is Rs 5 lakh; IT at 30% volatility gets 0.67x (Rs 3.3 lakh); Bank Nifty at 16% gets "
            "1.25x (Rs 6.25 lakh); any index at 20% gets exactly Rs 5 lakh. The 0.5x-2x limits stop a noisy estimate "
            "from producing a tiny or a huge buy.")

STRATEGIES = [
    {"id": "core", "kind": "account", "label": "Selective", "cfg": L.FINAL_STRATEGY, "rules": [
        _R("Trade only the 17 indices picked on 5 Dec as having a liquid ETF. In practice 6 trade: Bank Nifty, Fin "
           "Services, Metal, IT, Pharma and Healthcare, the only sectors the engine has given long calls.",
           "A 13 Dec recheck of every NSE ETF found 6 more indices with a liquid ETF (Infrastructure, Midcap 100, "
           "Smallcap 100, Consumption, Energy, EV); the frozen rule keeps the 17. Adding the 6 does worse: Sharpe 0.78 "
           "instead of 0.90, worst fall -26% instead of -13%, almost all from Infrastructure, the only one of them with "
           "long calls. So leaving them out now rests on the backtest, not on what can be traded."),
        _R("Wait for a bullish HIGH or MEDIUM Cosmic call whose window runs at least 201 days from the day it is "
           "made. The window comes from the call's horizon, worked out with astronomy, never from prices.",
           "Only the long calls (Saturn, Rahu/Ketu and Jupiter cycles) beat random timing; the 1-month tactical "
           "calls earned about nothing. Allowing any length: Sharpe 0.86, worst fall -20%."),
        _R("The index closes 3% or more below the previous session's close, on a day inside the window before its "
           "last session.",
           "A bigger fall is a cheaper entry. Buying 2% falls: Sharpe 0.79; 1% falls: 0.74."),
        _R("Nifty 50 closes below its 200-day average that day.",
           "Sector dips bought while the whole market is weak recovered better than dips in a strong market. "
           "Without this filter: Sharpe 0.77, worst fall -18%."),
        _R("The sector's return over the last 126 sessions (about 6 months) trails Nifty 50's.",
           "It favours sectors that have lagged, which had more room to catch up while the call ran. This filter "
           "matters most: without it Sharpe drops to 0.69 and the worst fall more than doubles, to -32%."),
        _R("Buy at the next session's open.",
           "The fall is known only at the close, so an order placed then fills at the next open. Buying at the "
           "dip day's own close would use a price nobody could trade at."),
        _R("Size: 5% of the account (valued at the previous close) x the volatility multiplier, so each buy is "
           "2.5% to 10% of the account. " + _VOL_RULE,
           _VOL_WHY + " Without it: Sharpe 0.87, worst fall -15%."),
        _R("At most 25% of the account in any one index; one buy per index per day; never more than the cash "
           "available (no borrowing).",
           "Keeps one sector from taking over the account. Without the cap the worst fall is -22%. Bank Nifty and "
           "Fin Services always get the same calls, so between them they can reach 50%."),
        _R("Skip a buy that comes to less than 1% of the account after those limits.",
           "Too small to matter once costs are paid."),
        _R("Sell each buy at the close of its call's last trading day.",
           "That is where the call's view ends."),
        _R("Stop: if a close is 25% or more below a buy's entry price, sell that buy at the next open. The call "
           "stays open, so a later dip that passes the rules can buy again.",
           "Insurance for a call that is wrong in a crash. It changes little in the backtest (no stop: Sharpe "
           "0.89, worst fall -14%); a tighter 15% stop cut returns more than it cut risk."),
        _R("Idle cash sits in a liquid fund (6.5% a year assumed) and holdings earn a 1% a year dividend allowance. "
           "Costs: about 0.07% per buy and 0.06% + Rs 15 per sell.",
           "Selective is about 80% in cash on average, so what the cash earns matters."),
    ]},
    {"id": "blended", "kind": "account", "label": "Scaled", "cfg": L.BLENDED_STRATEGY,
     "frozen_on": HYBRID_FROZEN_ON, "rules": [
        _R("Trade only the 17 indices picked on 5 Dec as having a liquid ETF (in practice the same 6 as Selective).",
           "Keeping the original list isolates the effect of changing purchase sizes."),
        _R("Wait for a bullish HIGH or MEDIUM Cosmic call whose window runs at least 201 days from the day it is made.",
           "These longer windows allow time for a sector to recover."),
        _R("The index closes 1.5% or more below the previous session's close, on a day inside the window before "
           "its last session.",
           "Half of Selective's 3%, so more dips trade and less money sits idle. The sizing rule below keeps small dips small."),
        _R("Hybrid sizing uses the invested share at the dip day's close. For a 3% fall, the base is 1.5% of "
           "equity up to 20% invested, rises linearly to 3% at 40% invested and stays there above 40%. "
           "Multiply by the fall divided by 3%, capped at 3 times the base for a fall of 9% or more.",
           "At 30% invested the base is 2.25%. It falls again as exposure drops. All buys at the same open "
           "share this base. Existing positions keep their units."),
        _R("Full size when both of Selective's filters hold (Nifty 50 below its 200-day average, and the sector trailing "
           "Nifty 50 over 126 sessions); a quarter of the size otherwise.",
           "The quarter-size rule limits exposure to dips that fail either filter."),
        _R("Apply the volatility multiplier. The largest possible buy is 18% of the account. " + _VOL_RULE,
           "For a 3% base, a 9% fall and a 2x volatility multiplier, a full-size order reaches 18% before limits."),
        _R("Buy at the next session's open.",
           "The fall is known only at the close, so the next open is the first price you can trade at."),
        _R("At most 50% of the account in any one index; one buy per index per day; never more than the cash "
           "available. If two calls on the same index qualify the same day, the one that passes the filters "
           "wins, and its window decides when that buy is sold.",
           "Scaled buys more often than Selective, so its cap is looser; in the backtest it was rarely hit."),
        _R("After limits, skip buys below 20% of the Hybrid base (0.30% to 0.60% of equity).",
           "At 30% invested the minimum is 0.45% of equity. The minimum applies to every buy, including quarter-size orders."),
        _R("Sell each buy at the close of its call's last trading day.",
           "That is where the call's view ends."),
        _R("Stop: if a close is 25% or more below a buy's entry price, sell that buy at the next open. The call "
           "stays open, so a later dip can buy again.",
           "This limits the risk from an individual entry during a prolonged decline."),
        _R("Idle cash sits in a liquid fund (6.5% a year assumed) and holdings earn a 1% a year dividend allowance. "
           "Costs: about 0.07% per buy and 0.06% + Rs 15 per sell.",
           "Scaled is about two-thirds in cash on average, so what the cash earns matters."),
    ]},
]

_B = STRATEGIES[1]["rules"]
STRATEGIES.append({
    "id": "wide", "kind": "account", "label": "Scaled + 6-month calls", "cfg": L.WIDE_STRATEGY,
    "frozen_on": HYBRID_FROZEN_ON, "rules": [
        _R("Trade only the 17 indices picked on 5 Dec as having a liquid ETF. The shorter calls bring in up to 11 of "
           "them; Scaled trades 6.",
           "Every eligible index uses the same shorter-call rule. Picking indices by their future call history would use hindsight."),
        _R("Long calls: a bullish HIGH or MEDIUM Cosmic call whose window runs at least 201 days from the day it is "
           "made buys at the sizes below.", _B[1]["why"]),
        _R("Shorter calls: a window of 32 to 200 days also buys, at half the size a long call would. In practice "
           "these are the engine's 6-month 'sustained' calls and some Mars calls; 1-month tactical calls (28-31 days) "
           "and Moon calls (0-2 days) stay out.",
           "These calls reach more sectors. The half-size multiplier applies after calculating the shared Hybrid base."),
    ] + _B[2:7] + [
        _R("At most 50% of the account in any one index; one buy per index per day; never more than the cash "
           "available. If several calls qualify on one index the same day, a long call wins over a shorter one, then "
           "one that passes the filters; that call's window decides when the buy is sold.", _B[7]["why"]),
    ] + _B[8:],
})

# The Flat 'Balanced' rule with the ticket growing with the account (2026-12-13, at the user's request; minimum window
# 400 -> 365 days on 2026-12-14, also at the user's request, re-frozen that day). Figures in "why" come from dip_lab
# runs of 2026-12-14 (scratch whatif_1214.py / bal365_rules.py), not from ablations.
STRATEGIES.append({
    "id": "balanced15", "kind": "account", "label": "Balanced, 1.5% trigger, ticket grows",
    "cfg": L.BALANCED15_GROW_STRATEGY, "frozen_on": "2026-12-14", "rules": [
        _R("Trade any of the 37 NSE indices (each from its launch date).",
           "This is the Flat Rs 1 lakh family's universe. In practice only 7 ever trade, all with a liquid ETF: Metal "
           "(50% of the backtest profit), IT (15%), Infrastructure (14%; INFRAIETF or INFRABEES), Bank Nifty (9%), Fin "
           "Services (6%), Pharma (4%) and Healthcare (3%). None of the 10 indices without an ETF ever traded. Leaving "
           "Infrastructure out (the old 17-index list) gives Sharpe 0.84, CAGR 13.8%, worst fall -13.2%."),
        _R("Wait for a bullish HIGH or MEDIUM Cosmic call whose window runs at least 365 days from the day it is made: "
           "Saturn, Rahu and Ketu transits, and the 1-year Jupiter calls on Bank Nifty and Fin Services.",
           "Changed from 400 days on 14 Dec, to bring in Bank Nifty and Fin Services: Sharpe 0.69 -> 0.75, CAGR 13.0% "
           "-> 14.5%, worst fall -16.6% -> -18.5%. It sits on a knife-edge: the Jupiter calls are mostly exactly 365 "
           "days, so a 366-day cut-off gives Sharpe 0.68. Shorter is worse: at 201 days one 337-day Jupiter call on "
           "banks (Jan-Dec 2008) buys all through the 2008 crash and sells near the bottom (Sharpe 0.65, worst fall "
           "-28%); at 6 months the 184-day calls come in, whose buys earned 3.5% each against 24% for 400+ day calls "
           "(Sharpe 0.61, worst fall -35%)."),
        _R("The index closes 1.5% or more below the previous session's close, on a day inside the window before its "
           "last session.",
           "Your choice over the 2% trigger, which does about the same (CAGR 14.46%, Sharpe 0.76, worst fall -18.8%, "
           "1,373 buys against 14.48%, 0.75, -18.5% and 2,329): close enough to be noise, and more trades rest on "
           "more evidence."),
        _R("Size: 0.21% of the account (valued at the previous close) for a 1.5% fall, growing in proportion to the "
           "fall (3% buys 0.42%) and capped at 6x (1.27%) from a 9% fall. No market filter, no sector filter, no "
           "volatility sizing.",
           "Proportional sizing up to 6x gave the best CAGR and Sharpe together in the search over Flat sizing "
           "rules. A share of the account instead of a fixed Rs 1 lakh keeps profits invested: with fixed tickets "
           "the invested share decays as the pot grows, and this rule made CAGR 10.35% and Sharpe 0.56 that way. "
           "0.21% is Rs 1 lakh on Rs 4.72 crore, the most the 400-day fixed-ticket rule ever had in trades at once, "
           "which is known only from the whole history, so the size uses hindsight. It was kept when the cut-off "
           "moved to 365 days."),
        _R("Buy at the next session's open.",
           "The fall is known only at the close, so the next open is the first price you can trade at."),
        _R("One buy per index per day; if several calls are open on that index, the one with the longest window "
           "takes it and decides when the buy is sold. No limit per index or sector; never more than the cash "
           "available (no borrowing), and a buy under 0.04% of the account is skipped.",
           "Same as the Flat rule it comes from. Cash is the only limit, so in a run of dips the pot can run "
           "short: in the backtest 78 buys ran into it; 8 were cut to the cash left and 70 skipped because too little "
           "was left."),
        _R("Sell each buy at the close of its call's last trading day. No stop loss.",
           "That is where the call's view ends. The Flat rules never had a stop, and one wasn't tested for this rule."),
        _R("Idle cash sits in a liquid fund (6.5% a year assumed) and holdings earn a 1% a year dividend allowance. "
           "Costs: about 0.07% per buy and 0.06% + Rs 15 per sell.",
           "About two-thirds of the account is in cash on average, so what the cash earns matters."),
    ]})

# The sectors the strategies above never trade (2026-12-14, at the user's request). Figures in "why" come from the
# 2026-12-14 search (scratch rest_lab.py / rest_grid.py / rest_check2.py): ~35,000 setups on 2008-2026.
STRATEGIES.append({
    "id": "callstart6", "kind": "account", "label": "Other sectors: buy when a 6-month call starts",
    "cfg": L.CALLSTART_STRATEGY, "frozen_on": "2026-12-14", "rules": [
        _R("Trade only Auto, FMCG, Realty, Energy, Oil & Gas and Defence: sectors the other strategies never trade, "
           "each with a liquid ETF.",
           "The engine never gives these sectors a call of 201+ days, so the long-call strategies can't buy them. Chemicals "
           "and Railways have no index; Tourism and Commodities have thin ETFs and Housing has none. Adding PSU Bank, "
           "Private Bank, Fin Services ex-Bank, Consumption and EV gives Sharpe 0.83 against 0.86. In the backtest 5 "
           "trade: Oil & Gas's calls came before its price history starts. Defence carries a lot: without it Sharpe "
           "0.65. Mirae's ENERGY ETF trades only about Rs 1 crore a day, so split a large Energy buy."),
        _R("Wait for a bullish HIGH or MEDIUM Cosmic call whose window runs at least 32 days from the day it is made: in "
           "practice the engine's 6-month (about 182-day) calls on these sectors, and Mars calls on Defence.",
           "Adding the 1-month calls (3-31 days) drops Sharpe to 0.42 and deepens the worst fall to -24%; on their "
           "own, 1-month calls bought at the start made a median Sharpe of 0.39 across setups. HIGH calls only: 0.74."),
        _R("Buy at the open of the session after the call's first day. No dip is needed.",
           "Waiting for a dip did worse. Dips bought inside these calls and sold when the window ended made at best "
           "Sharpe 0.49 (1-month calls lost money). Held 18 months they reached 0.72, but random call dates did nearly "
           "as well (the real ones beat 79% of them), so that gain came from the sectors, not the timing."),
        _R("Size: 10% of the account (valued at the previous close) times a volatility multiplier: 20% divided by the "
           "index's volatility over the last 60 sessions, kept between 0.5x and 2x. At most 25% of the account in "
           "one sector; one buy per index per day; never more than the cash available, and a buy under 2% of the "
           "account is skipped.",
           "5% a buy gives Sharpe 0.81 and 15% gives 0.82 (worst fall -7.4%); a 15% sector cap gives 0.80 and a 50% "
           "cap 0.81 (worst fall -10.7%). Without the volatility multiplier, 0.74."),
        _R("Sell at the close of the last trading day on or before 182 days after the buy, whatever the call does. No "
           "stop loss, no market filter.",
           "Holding 91 days gives Sharpe 0.75 and 365 days 0.81 (worst fall -9.0%). A 25% stop gives 0.80. Buying only "
           "when Nifty 50 is below its 200-day average lifts XIRR from 22% to 34% but cuts Sharpe to 0.73, on 25 buys."),
        _R("Idle cash sits in a liquid fund (6.5% a year assumed) and holdings earn a 1% a year dividend allowance. "
           "Costs: about 0.07% per buy and 0.06% + Rs 15 per sell.",
           "About 80% of the account is in cash on average, so this is a small add-on: about 10% a year, under 4 "
           "points above cash, with a worst fall of -6%."),
    ]})

# The merged account has its own entry filters, holding period and sizing. Retain its original ID for the log.
STRATEGIES.append({
    "id": "wide_other", "kind": "account", "label": "Scaled + 6-month calls and Other sectors, one account",
    "cfg": L.COMBO_WIDE_OTHER, "frozen_on": "2026-12-20", "parts": ["wide", "callstart6"],
    "rules": [
        _R("Scaled and Other sectors share one account without borrowing. Both size purchases on the whole account. "
           "Scaled buys first at the open. Each index cap includes both strategies' holdings.",
           "Sharing cash lets one strategy invest when the other has few signals."),
        _R("Scaled buys dips of at least 1.5% at the next open during bullish HIGH or MEDIUM calls on the 17 eligible "
           "indices. Calls lasting 201 days or more take priority. Calls lasting 32 to 200 days qualify at half size "
           "outside the six Other sectors indices only.",
           "Reserving those shorter calls for Other sectors avoids repeated dip purchases in the same sectors."),
        _R("Scaled uses its own holdings as a share of the account for Hybrid sizing. The base rises linearly from "
           "1.5% at 20% exposure to 3% at 40% exposure and stays at those limits outside that range. Multiply by "
           "the dip divided by 3% (up to 3 times) and by the sector volatility multiplier. " + _VOL_RULE),
        _R("Scaled uses full size when Nifty 50 is below its 200-day average and the sector trails Nifty over "
           "126 sessions. Otherwise it uses quarter size only if the sector closes above its own 200-day average "
           "or has less than 200 sessions of history.",
           "A failed quarter-size dip is discarded. A recovery alone cannot trigger an order. A fresh qualifying "
           "dip is required. The sector average does not restrict full-size signals."),
        _R("Scaled buys at most once per index per day, up to 50% per index. Skip orders below 20% of the Hybrid "
           "base. Sell at the last close of the call window or at the next open after a close 25% below entry."),
        _R("Other sectors buys Auto, Energy, FMCG, Realty, Defence or Oil & Gas at the open after a bullish HIGH or "
           "MEDIUM call of at least 32 days starts. No dip is required."),
        _R("Other sectors starts at 10% of the account. Apply the sector volatility multiplier, then multiply by "
           "20% divided by Nifty 50's annualised volatility over 60 sessions, capped at 1.5 times.",
           "Higher market volatility leaves more cash available for Scaled. Both volatility estimates use the "
           "signal day's close."),
        _R("Other sectors buys at most once per index per day. Limit each buy to 20% of the account and combined "
           "holdings to 25% per index for these orders. Skip purchases below 2% after limits."),
        _R("Other sectors sells at the last trading close on or before 155 calendar days after purchase. "
           "There is no stop loss on these holdings."),
        _R("Idle cash earns an assumed 6.5% per year and holdings earn a 1% annual dividend allowance. "
           "Costs are about 0.07% per buy and 0.06% plus Rs 15 per sale."),
    ],
})

_merged = next(s for s in STRATEGIES if s["id"] == "wide_other")
STRATEGIES.append(dict(
    _merged, id=dip_gold.STRATEGY, label="Scaled + 6-month calls and Other sectors + Gold (25% reserve)",
    cfg=L.COMBO_WIDE_OTHER_GOLD, frozen_on="2026-12-23",
    rules=[
        _R("Equity orders have priority. Allocate remaining cash above 25% of the account to GOLDBEES. "
           "Equity buys can use the reserve. A gold sale at the close cannot fund that morning’s trades."),
        _R("Each of three trends contributes one third. Check for a positive 189-session return at week end. "
           "If Friday is a holiday, use the prior week's final close at the first close of the new week. "
           "Turn the second vote on 2% above the 200-day average and off 2% below it. "
           "Turn the third on at a 200-day closing high and off at a 100-day closing low."),
        _R("Multiply by 15% divided by 60-session annualised gold volatility, capped at 1. "
           "Count HIGH and MEDIUM bullish calls minus bearish calls across all markets each day. "
           "Keep full size when the 5-day average is below the 252-session median, otherwise halve it."),
        _R("Rebalance gold at the next close. Ignore same-direction adjustments under 2% of the account. "
           "Exits still apply. Cap each fill at 10% of the smaller of that day’s volume and the prior "
           "20-session median. Reassess any remaining gap at the next close."),
    ] + _merged["rules"][:-1] + [
        _R("Idle cash earns 6.5% a year. Only equity holdings receive the 1% dividend allowance. "
           "Gold uses NSE GOLDBEES prices and the same ETF cost assumptions as equity.")
    ]))

# The Rs 1 lakh-per-dip family as the backtest tab runs it (12 variants), for the rules list there.
LAKH_RULES = [
    _R("Any bullish Cosmic call with a time window, of any length, on any of the 37 NSE indices (each from its "
       "launch date).",
       "The plainest test of the calls: do dips bought inside them beat the same dips bought at random times?"),
    _R("Variant: HIGH and MEDIUM calls, or HIGH only.",
       "Tests whether HIGH confidence is worth more. HIGH-only earned more per trade (8.5% against 7.0%) but no "
       "better Sharpe."),
    _R("The index closes 1% or more below the previous session's close, on a day inside the window before its last session."),
    _R("Buy Rs 1 lakh. Variant: one Rs 1 lakh buy for every open call on that index ('one buy per call'), or at "
       "most one per index per day however many calls are open ('one buy per index a day').",
       "Overlapping calls on one sector multiply buys under 'one buy per call'; the cap tests whether piling in helps. It "
       "doesn't: the cap earned more per rupee (9.6% per trade against 7.0%)."),
    _R("Variant: buy at the dip day's close, the next open or the next close.",
       "The dip day's close is the theoretical best but can't be traded, because the fall is known only at that "
       "close; the live tab leaves it out. The next open is what a real order gets, and earned about the same."),
    _R("Sell all of a call's buys at the close of its window's last trading day. No stop, no market filter, no "
       "volatility sizing, no limit on capital.",
       "It measures the calls' raw timing, not portfolio management, so it needs a lot of capital (several crore "
       "at its peak). Selective and Scaled are the versions built to trade from a fixed account."),
]

# The explorer's Rs 1 lakh-per-dip strategies, live. Same-day-close fills are left out: the signal is known only
# at that close, so no order could have filled there. Next-day close is the market-on-close equivalent.
LAKH_CORES = {
    "all_separate": ("HIGH + MEDIUM calls · one buy per call", ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), False),
    "high_separate": ("HIGH calls · one buy per call", ("HIGH CONFIDENCE",), False),
    "all_cap1L": ("HIGH + MEDIUM calls · one buy per index a day", ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), True),
    "high_cap1L": ("HIGH calls · one buy per index a day", ("HIGH CONFIDENCE",), True),
}
LAKH_FILLS = {"nextopen": "next open", "next": "next close"}
for _c, (_lab, _confs, _cap) in LAKH_CORES.items():
    for _f, _flab in LAKH_FILLS.items():
        STRATEGIES.append({
            "id": "%s__%s" % (_c, _f), "kind": "lakh", "core": _c, "fill": _f, "confs": _confs, "cap": _cap,
            "label": "Flat Rs 1L · %s · buys %s" % (_lab, _flab),
            "rules": [
                _R("Any bullish %s Cosmic call with a time window, of any length, on any of the 37 NSE indices "
                   "(each from its launch date)." % ("HIGH" if len(_confs) == 1 else "HIGH or MEDIUM"),
                   "HIGH-only calls earned more per trade (8.5% against 7.0%) but no better Sharpe." if len(_confs) == 1
                   else "The plainest test of the calls: every confidence the engine stands behind."),
                _R("The index closes 1% or more below the previous session's close, on a day inside the window "
                   "before its last session."),
                _R("Buy Rs 1 lakh at the %s; %s." % (
                    _flab, "at most one Rs 1 lakh buy per index per day, however many calls are open" if _cap
                    else "one Rs 1 lakh buy for every open call on that index"),
                   ("Overlapping calls don't pile into one sector; the cap earned more per rupee (9.6% per trade "
                    "against 7.0%)." if _cap else "Overlapping calls on one sector each buy, so a sector the engine "
                    "likes from several angles gets more money.") + " " +
                   ("The next open is the first price you can trade at once the fall is known at the close."
                    if _f == "nextopen" else "NSE's closing price is the average of the last half hour's trades, so buying through the "
                    "last half hour of the next session gets close to it.")),
                _R("Sell all of that call's buys at the close of its window's last trading day. No stop, no market "
                   "filter, no volatility sizing, no limit on capital.",
                   "It measures the calls' raw timing, so it needs a lot of capital: several crore at its peak in the "
                   "backtest. 10 of the 37 indices have no ETF at all."),
            ]})
STRATEGY_IDS = [x["id"] for x in STRATEGIES]

# NSE ETFs tracking each index, rechecked 2026-12-13 against NSE's full list of 368 ETFs (every fund house: Nippon,
# ICICI Pru, HDFC, SBI, UTI, Motilal, Zerodha, Groww, Mirae, Kotak, DSP, Axis, Aditya Birla, Edelweiss, ...). An ETF is
# kept only if its 1-year return matched the index. Numbers are the median Rs crore traded a day over Jun-Dec 2026
# (tvDatafeed volume x close); most-traded first, alternates listed only if at least Rs 0.5 cr a day. Under Rs 0.5 cr
# the ETF is "thin": usable in small sizes with a limit order near its iNAV. No ETF tracks Media, Consumer Durables,
# Rural, Housing, Core Housing, Microcap 250, Fin Services 25/50, MidSmall IT & Telecom, MidSmall Fin Services or
# Non-Cyclical Consumer. Note FINIETF is Fin Services ex-Bank and BFSI is Fin Services (shown swapped before 13 Dec).
ETF_CHECKED = "2026-12-13"
ETF_THIN_CR = 0.5
ETFS = {
    "NIFTY": [("NIFTYBEES", "Nippon", 183.3)],
    "BANKNIFTY": [("BANKBEES", "Nippon", 43.3)],
    "NIFTYJR": [("JUNIORBEES", "Nippon", 26.1)],
    "CNXIT": [("ITBEES", "Nippon", 43.4), ("ITIETF", "ICICI Pru", 2.75), ("IT", "Kotak", 1.69),
              ("ITETF", "Mirae", 1.52), ("HDFCNIFIT", "HDFC", 0.65)],
    "CNXPSUBANK": [("PSUBNKBEES", "Nippon", 17.6), ("PSUBANK", "Kotak", 2.10), ("PSUBNKIETF", "ICICI Pru", 1.10)],
    "NIFTY_IND_DEFENCE": [("MODEFENCE", "Motilal Oswal", 13.4), ("GROWWDEFNC", "Groww", 2.25)],
    "CNXPHARMA": [("PHARMABEES", "Nippon", 12.4)],
    "NIFTYPVTBANK": [("PVTBANIETF", "ICICI Pru", 8.59), ("HDFCPVTBAN", "HDFC", 0.53)],
    "CNXMETAL": [("METALIETF", "ICICI Pru", 8.29), ("METAL", "Mirae", 2.71)],
    "CNXFMCG": [("FMCGIETF", "ICICI Pru", 6.94)],
    "CNXREALTY": [("MOREALTY", "Motilal Oswal", 5.37)],
    "CNXAUTO": [("AUTOBEES", "Nippon", 5.36), ("AUTOIETF", "ICICI Pru", 1.70)],
    "CNXMIDCAP": [("MOM100", "Motilal Oswal", 2.07)],
    "NIFTY_HEALTHCARE": [("HEALTHIETF", "ICICI Pru", 1.89), ("HEALTHY", "Aditya Birla", 0.56)],
    "CNXSMALLCAP": [("SML100CASE", "Zerodha", 1.63)],
    "NIFTY_OIL_AND_GAS": [("OILIETF", "ICICI Pru", 1.45)],
    "CNX500": [("MONIFTY500", "Motilal Oswal", 1.30)],
    "CNXINFRA": [("INFRAIETF", "ICICI Pru", 1.08), ("INFRABEES", "Nippon", 0.90)],
    "CNXCONSUMPTION": [("CONSUMBEES", "Nippon", 1.04)],
    "CNXENERGY": [("ENERGY", "Mirae", 1.03)],
    "NIFTY_FINSEREXBNK": [("FINIETF", "ICICI Pru", 1.03)],
    "NIFTY_EV": [("GROWWEV", "Groww", 0.82), ("EVINDIA", "Mirae", 0.66)],
    "CNXFINANCE": [("BFSI", "Mirae", 0.72)],
    # thin
    "CNXCOMMODITIES": [("COMMOIETF", "ICICI Pru", 0.48)],
    "NIFTY_IND_TOURISM": [("MOTOUR", "Motilal Oswal", 0.20)],
    "CNXPSE": [("ABSLPSE", "Aditya Birla", 0.12)],
    "CNXSERVICE": [("MOSERVICE", "Motilal Oswal", 0.02)],
}
ETF = {k: v[0][0] for k, v in ETFS.items()}


def live_dir():
    d = os.path.join(data_dir(), "dip_live")
    os.makedirs(d, exist_ok=True)
    return d


def _d(ts):
    return pd.Timestamp(ts).date().isoformat()


def _next_weekday(day):
    n = pd.Timestamp(day) + pd.Timedelta(days=1)
    while n.weekday() >= 5:
        n += pd.Timedelta(days=1)
    return n


# ---------------------------------------------------------------------------
# Tables and curves
# ---------------------------------------------------------------------------

def _series(eq, data):
    return pd.Series(eq, index=data["cal"]).iloc[data["first_t"] - 1:]


def year_rows(series):
    out = []
    names = list(series)
    s0 = series[names[0]]
    for y in sorted(set(s0.index.year)):
        prev = s0.index[s0.index.year < y]
        if not len(prev):
            continue
        row = {"year": int(y)}
        for k in names:
            s = series[k]
            row[k] = float(s[s.index.year == y].iloc[-1] / s[s.index.year < y].iloc[-1] - 1)
        out.append(row)
    return out


def month_returns(s):
    m = s.resample("ME").last()
    r = m / m.shift(1) - 1
    return {d.strftime("%Y-%m"): float(v) for d, v in r.dropna().items()}


def weekly_curves(series, exposure, data):
    last = data["cal"][-1]
    dates = pd.date_range(L.START, last, freq="W-FRI")
    if not len(dates) or dates[-1] != last:
        dates = dates.append(pd.DatetimeIndex([last]))
    out = {"dates": [d.date().isoformat() for d in dates]}
    for k, s in series.items():
        out[k] = [round(float(x) * 100, 3) for x in s.reindex(dates, method="ffill").values]  # growth of Rs 100
    ex = pd.Series(exposure, index=data["cal"]).reindex(dates, method="ffill").values
    out["exposure"] = [round(float(x), 4) for x in ex]
    return out


# ---------------------------------------------------------------------------
# One strategy
# ---------------------------------------------------------------------------

def strategy_report(data, market, spec, draws, log):
    cfg = spec["cfg"]
    if cfg.get("gold") and "gold" not in data:
        dip_gold.prepare(data, live_dir(), log)
    parts = cfg.get("parts") or [cfg]          # a combo runs several rule sets on one account
    combo = len(parts) > 1
    start = cfg.get("entry") == "call_start"
    cal, names, C = data["cal"], data["names"], data["C"]
    T, t0 = len(cal), data["first_t"]
    out = L.simulate(data, cfg, record=True)
    eq = out["equity"]
    m = L.metrics(eq, data)
    m.update(exposure=out["exposure"], buys=out["n_buys"],
             turnover_pa=out["turnover"] / ((T - t0) / L.SESSIONS))
    bh = {"nifty50": L.buy_and_hold(data, "NIFTY"), "nifty500": L.buy_and_hold(data, "CNX500")}
    bench = {k: L.metrics(v, data) for k, v in bh.items()}

    # forward period: sessions after the freeze day (each strategy's own; later additions froze later)
    frozen = spec.get("frozen_on", FROZEN_ON)
    f_t = int(cal.searchsorted(pd.Timestamp(frozen), side="right"))
    fwd = {"from": frozen, "sessions": int(max(0, T - f_t))}
    if T - f_t >= 1:
        fwd["return"] = float(eq[-1] / eq[f_t - 1] - 1)
        fwd["nifty50"] = float(bh["nifty50"][-1] / bh["nifty50"][f_t - 1] - 1)
        fwd["nifty500"] = float(bh["nifty500"][-1] / bh["nifty500"][f_t - 1] - 1)
        fwd["max_dd"] = float((eq[f_t - 1:] / np.maximum.accumulate(eq[f_t - 1:]) - 1).min())

    series = {"strategy": _series(eq, data), "nifty50": _series(bh["nifty50"], data),
              "nifty500": _series(bh["nifty500"], data)}

    # trades
    S = out["selected"]
    buckets = data["buckets"]
    buy_cost = ds.cost_model(L.HS)[0](1.0)
    trades, opened = [], []
    for tr in out["trades"]:
        n = tr["n"]
        pc = parts[tr.get("part", 0)]          # the rule set this buy follows
        pstart = pc.get("entry") == "call_start"
        stop = pc.get("stop")
        skey = None if stop is None else "exitopen_s%d" % int(-stop * 100)
        row = S.iloc[n]
        b = buckets[int(row["bucket"])]
        i = int(tr["col"])
        k = names[i]
        eq_before = eq[tr["fill_t"] - 1] * L.CAPITAL
        rec = {
            "fill_day": _d(cal[tr["fill_t"]]), "dip_day": _d(cal[int(row["t"])]), "index": k, "etf": ETF.get(k, ""),
            "dip": float(row["dip"]), "size_pct": float(tr["amt"] / eq_before), "mult": float(tr["mult"]),
            "full_size": bool(row["_core"]), "short_call": int(tr["wlen"]) < pc.get("min_wlen", 0),
            "entry": float(tr["px"]), "window_end": b["window_end"],
            "window_days": int(tr["wlen"]), "driver": b.get("driver"), "target": b.get("target"),
            "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", ""),
            "forward": _d(cal[tr["fill_t"]]) > frozen,
        }
        if combo:
            # Use the actual sizing equity, which includes cash interest and dividends credited before the open.
            rec.update(part=int(tr["part"]), rules=spec["parts"][tr["part"]], call_start=pstart, size_pct=tr["size_pct"])
        if pc.get("sizing") == "hybrid":   # the part's own holdings as a share of the account (all of it, alone)
            invested = float(out["part_exposure"][tr.get("part", 0)][tr["fill_t"] - 1])
            rec.update(invested_before=invested, base_pct=L.base_fraction(pc, invested))
        if pstart:   # sold at the last close on or before this date
            rec["sell_by"] = _d(cal[tr["fill_t"]] + pd.Timedelta(days=pc["hold"]))
        if tr["proceeds"] is not None:
            rec["exit_day"] = _d(cal[int(tr["exit_t"])])
            rec["ret"] = float(tr["proceeds"] / (tr["amt"] * (1 + buy_cost)) - 1)
            rec["exit_reason"] = "stop" if (skey and bool(row[skey]) and int(tr["exit_t"]) == int(row["exit_s%d" % int(-stop * 100)])) \
                else "%d days held" % pc["hold"] if pstart else "window end"
            rec["hold_days"] = int((cal[int(tr["exit_t"])] - cal[tr["fill_t"]]).days)
        else:
            units = tr["amt"] / tr["px"]
            rec["exit_reason"] = "open"
            rec["ret"] = float(C[T - 1, i] / tr["px"] - 1)
            rec["weight"] = float(units * C[T - 1, i] / (eq[T - 1] * L.CAPITAL))
            rec["stop_level"] = float(tr["px"] * (1 + stop)) if stop is not None else None
            rec["hold_days"] = int((cal[T - 1] - cal[tr["fill_t"]]).days)
            opened.append(rec)
        trades.append(rec)
    if combo:   # the simulator lists each rule set's buys in turn; the page wants them by date
        trades.sort(key=lambda r: r["fill_day"])
        opened.sort(key=lambda r: r["fill_day"])

    closed = [t for t in trades if t["exit_reason"] != "open"]
    fills = pd.to_datetime(pd.Series([t["fill_day"] for t in trades])).sort_values()
    stats = {
        "buys": len(trades), "closed": len(closed),
        "win_rate": float(np.mean([t["ret"] > 0 for t in closed])) if closed else None,
        "avg_ret": float(np.mean([t["ret"] for t in closed])) if closed else None,
        "median_hold": float(np.median([t["hold_days"] for t in closed])) if closed else None,
        "episodes": int((fills.diff().dt.days.fillna(999) > 30).sum()) if len(fills) else 0,
        "months_active": int(fills.dt.to_period("M").nunique()) if len(fills) else 0,
        "indices": sorted({t["index"] for t in trades}),
    }

    # same filters, no Cosmic calls: best of the fixed holds (generous to the comparison). A call-start strategy has no
    # dip rule of its own, so its version buys every 1.5%+ dip in the same sectors with the same sizing.
    # A combo does this for each of its rule sets on the one account.
    def no_calls(p, h):
        c2 = dict(p, hold=h, nocosmic=True)
        for key in ("min_wlen", "conf", "short_w", "short_min", "short_exclude", "entry"):
            c2.pop(key, None)
        if p.get("entry") == "call_start":
            c2["dip"] = -0.015
        return c2

    nocosmic, best_hold = [], None
    for h in L.NOCOSMIC_HOLDS:
        control = dict(cfg, parts=[no_calls(p, h) for p in parts], no_gold_astro=True) if combo else no_calls(cfg, h)
        o2 = L.simulate(data, control, events=[data["nocosmic"]] * len(parts) if combo else data["nocosmic"], record=True)
        m2 = L.metrics(o2["equity"], data)
        if best_hold is None or m2["sharpe"] > best_hold[0]:
            best_hold = (m2["sharpe"], h, o2, control)
        nocosmic.append({"hold": h, "buys": o2["n_buys"], "sharpe": m2["sharpe"], "cagr": m2["cagr"], "max_dd": m2["max_dd"]})

    # random timing: the same windows moved to random dates (a combo moves both rule sets' calls in each draw)
    placebo = None
    rand = dip_sections.RandomTrades(dip_sections.dimensions(cfg, spec.get("parts")))
    if draws:
        rng = np.random.default_rng(23)
        moved = lambda p: (L.callstart_events(data, holds=(p["hold"],), rng=rng) if p.get("entry") == "call_start"
                           else L.placebo_events(data, market, rng, p))
        sh = []
        for d in range(draws):
            ev = [moved(p) for p in parts] if combo else moved(cfg)
            sample = data
            if cfg.get("gold"):
                f = data["gold"]
                sentiment = f.astro.to_numpy().copy()
                sentiment[t0:] = np.roll(sentiment[t0:], rng.integers(T - t0))
                sample = dict(data, gold=f.assign(target=f.base * sentiment))
            o = L.simulate(sample, cfg, events=ev, record=True)
            try:
                rand.add(sample, cfg, o)
            except Exception as e:
                rand.error = e
            mm = L.metrics(o["equity"], data)
            sh.append(mm["sharpe"] if mm else 0.0)
            if (d + 1) % 25 == 0:
                log("%s: random timing %d/%d" % (spec["id"], d + 1, draws))
        sh = np.array(sh)
        placebo = {"draws": draws, "median": float(np.median(sh)), "p5": float(np.percentile(sh, 5)),
                   "p95": float(np.percentile(sh, 95)), "max": float(sh.max()),
                   "percentile": float(100 * (sh < m["sharpe"]).mean()),
                   "hist": np.histogram(sh, bins=24)[0].tolist(),
                   "hist_edges": [float(x) for x in np.histogram(sh, bins=24)[1]]}

    # The page's extra tables. The next session's signal must come out even if one of them fails.
    extra, more_curves = {}, {}
    try:
        if rand.error:
            raise rand.error
        extra["sections"], more_curves = dip_sections.build(data, spec, out, bh, best_hold[1:], rand,
                                                            {x["id"]: x["label"] for x in STRATEGIES})
    except Exception as e:
        log("%s: result sections failed: %s: %s" % (spec["id"], type(e).__name__, e))
        extra["sections_error"] = "%s: %s" % (type(e).__name__, e)
    if cfg.get("gold"):
        book = out["gold"]
        fills = [dict(side="BUY" if f["value"] > 0 else "SELL",
                      day=_d(cal[f["t"]]), signal_day=_d(cal[f["t"] - 1]),
                      price=f["price"], value=f["value"], units=f["units"], fee=f["fee"],
                      size_pct=f["size_pct"], forward=_d(cal[f["t"]]) > frozen)
                 for f in book.fills]
        extra["gold"] = dict(fills=fills, average=float(book.weights[t0:].mean()),
                             peak=float(book.weights[t0:].max()), buys=book.buys)
    return {
        **extra,
        "id": spec["id"], "kind": "account", "label": spec["label"], "rules": spec["rules"],
        "cfg": {k: v for k, v in cfg.items()},
        "metrics": m, "benchmarks": bench, "forward": fwd, "stats": stats,
        "years": year_rows(series), "months": month_returns(series["strategy"]),
        "curves": weekly_curves(dict(series, **{k: _series(v, data) for k, v in more_curves.items()}), out["exposure_series"], data),
        "trades": trades, "open_positions": opened,
        "nocosmic": nocosmic, "placebo": placebo,
        "signal": (next_signal_combo(data, spec, out, opened) if combo
                   else next_signal_callstart(data, spec, out, opened) if start else next_signal(data, spec, out, opened)),
    }


def _account_state(data, out):
    """The paper account at the last close, as shares of its value: per-index holdings, cash, total invested."""
    t = len(data["cal"]) - 1
    equity = out["equity"][t] * L.CAPITAL
    held_w = out["units"] * np.nan_to_num(data["C"][t]) / equity
    return {"held_w": held_w, "cash_w": out["cash"] / equity, "gross_w": float(held_w.sum())}


def next_signal_combo(data, spec, out, opened):
    """One account, several rule sets: each part's signal in turn on the shared account, as the backtest orders them
    (the first part's buys at the next open take cash before the second's). Hybrid reads the part's own holdings."""
    parts = spec["cfg"]["parts"]
    state = _account_state(data, out)
    invested, cash = state["gross_w"], state["cash_w"]
    subs, actions = [], []
    for k, p in enumerate(parts):
        sub_spec = dict(spec, id=spec["parts"][k], cfg=p)
        lots = [o for o in opened if o.get("part") == k]
        own = float(out["part_exposure"][k][-1])
        fn = next_signal_callstart if p.get("entry") == "call_start" else next_signal
        sig = fn(data, sub_spec, out, lots, state=state, own_invested=own)
        sig.update(part=k, rules=spec["parts"][k], own_invested=own)
        for a in sig["actions"]:
            a["rules"] = spec["parts"][k]
        actions += sig["actions"]
        subs.append(sig)
    extra = {}
    if spec["cfg"].get("gold"):
        nav = out["equity"][-1] * L.CAPITAL
        gold = out["gold"].signal(data, nav, state["cash_w"] * nav)
        extra["gold"] = gold
        invested += gold["held"]
        state["gross_w"] += gold["projected"]
        if abs(gold["change"]) * nav >= 1:
            actions.append(dict(type="BUY" if gold["change"] > 0 else "SELL", index="GOLD",
                                etf=dip_gold.SYMBOL, size_pct=abs(gold["change"]), rules="gold",
                                when="next close", why="Gold rebalance at the next close"))
    return {**extra, "as_of": subs[0]["as_of"], "next_session": subs[0]["next_session"],
            "nifty_below_200dma": subs[0]["nifty_below_200dma"], "invested": invested, "cash": cash,
            "invested_after": state["gross_w"], "actions": actions, "rows": [], "parts": subs}


def next_signal_callstart(data, spec, out, opened, state=None, own_invested=None):
    """Call-start rules for the next session: buy each sector whose qualifying call has its first day at the last close
    (the backtest's fill is the next open); sell lots whose hold ends before the session after next.
    state: a combo's shared account (_account_state), updated in place with this part's buys."""
    cfg = spec["cfg"]
    cal, names, C, F = data["cal"], data["names"], data["C"], data["feats"]
    T = len(cal)
    t = T - 1
    last = cal[t]
    nxt = _next_weekday(last)
    nifty = names.index("NIFTY")
    nifty_below = not (bool(F["above200"][t, nifty]) and bool(F["has200"][t, nifty]))
    st = state if state is not None else _account_state(data, out)
    held_w, cash_w, gross_w = st["held_w"], st["cash_w"], st["gross_w"]
    b_rate = ds.cost_model(L.HS)[0](1.0)
    frac = cfg["frac"]
    nifty_vol = F["vol60"][t, nifty]
    sell_by = {}
    for p in opened:
        sell_by.setdefault(p["index"], []).append(p["sell_by"])
    rows, actions = [], []
    for k in sorted(cfg["universe"]):   # column order, as the backtest processes same-day buys
        i = names.index(k)
        ret = float(C[t, i] / C[t - 1, i] - 1) if np.isfinite(C[t - 1, i]) and C[t - 1, i] else None
        calls = []
        for b in data["buckets"]:
            if b["index"] != k or (cfg.get("conf") == "high" and b["confidence"] != "HIGH CONFIDENCE"):
                continue
            eff = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))
            end = pd.Timestamp(b["window_end"])
            wlen = (end - eff).days
            ts = int(cal.searchsorted(max(eff, L.START)))
            if wlen < cfg.get("min_wlen", 0) or ts > t or end < last:   # not started yet, or over
                continue
            calls.append({"start": _d(cal[ts]), "end": b["window_end"], "days": wlen, "driver": b.get("driver"),
                          "target": b.get("target"), "new": ts == t,
                          "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", "")})
        calls.sort(key=lambda w: (w["new"], w["start"], w["days"]), reverse=True)
        vol = F["vol60"][t, i]
        row = {"index": k, "etf": ETF.get(k, ""), "close": float(C[t, i]), "ret": ret, "window": calls[0] if calls else None,
               "windows": len(calls), "vol60": None if not np.isfinite(vol) else float(vol), "held": float(held_w[i]),
               "sell_by": min(sell_by[k]) if k in sell_by else None, "action": None}
        new = [w for w in calls if w["new"]]
        if new:
            w = new[0]
            mult = float(L.volatility_multiplier(cfg, vol, nifty_vol)) if cfg.get("voltarget") else 1.0
            want = frac * mult
            limits = {"sector cap": cfg.get("sec_cap", 0.25) - held_w[i], "account cap": cfg.get("gross_cap", 1.0) - gross_w,
                      "cash": cash_w / (1 + b_rate)}
            amt = min(want, *limits.values())
            if amt >= 0.2 * frac:
                row["action"] = {"type": "BUY", "size_pct": float(amt), "when": "next open", "mult": mult}
                actions.append({"type": "BUY", "index": k, "etf": ETF.get(k, ""), "size_pct": float(amt), "mult": mult,
                                "call_days": w["days"], "driver": w["driver"], "target": w["target"],
                                "confidence": w["confidence"], "window_end": w["end"],
                                "sell_by": _d(nxt + pd.Timedelta(days=cfg["hold"]))})
                held_w[i] += amt
                gross_w += amt
                cash_w -= amt * (1 + b_rate)
            elif want < 0.2 * frac:
                row["action"] = {"type": "SKIP", "why": "volatility-adjusted size %.2f%% is under the %.0f%% minimum buy"
                                 % (want * 100, 0.2 * frac * 100)}
            else:
                name = min(limits, key=limits.get)
                row["action"] = {"type": "SKIP", "why": "a new %d-day call started, but the %s leaves room for only %.1f%% "
                                 "(minimum buy %.0f%%)" % (w["days"], name, max(limits[name], 0) * 100, 0.2 * frac * 100)}
        rows.append(row)
    after = _next_weekday(nxt)
    for p in opened:   # sold at the close of the last session on or before sell_by
        if pd.Timestamp(p["sell_by"]) < after:
            actions.append({"type": "SELL", "index": p["index"], "etf": p["etf"], "why": "%d days held" % cfg["hold"],
                            "when": "at the close on %s" % _d(nxt), "weight": p["weight"]})
    st["cash_w"], st["gross_w"] = cash_w, gross_w
    signal = {"as_of": _d(last), "next_session": _d(nxt), "nifty_below_200dma": nifty_below,
              "invested": float(held_w.sum()), "cash": float(cash_w), "actions": actions, "rows": rows}
    if cfg.get("market_vol_target"):
        signal.update(nifty_vol60=float(nifty_vol) if np.isfinite(nifty_vol) else None,
                      market_mult=float(L.market_multiplier(cfg, nifty_vol)))
    return signal


def next_signal(data, spec, out, opened, state=None, own_invested=None):
    """What the rules say for the next session, from the last close. Sizes are % of the account.
    state: a combo's shared account (_account_state), updated in place with this part's buys; own_invested: this
    part's own holdings as a share of the account, which Hybrid sizing reads in a combo."""
    cfg = spec["cfg"]
    cal, names, C, F = data["cal"], data["names"], data["C"], data["feats"]
    T = len(cal)
    t = T - 1
    last = cal[t]
    nxt = _next_weekday(last)
    nifty = names.index("NIFTY")
    nifty_below = not (bool(F["above200"][t, nifty]) and bool(F["has200"][t, nifty]))
    st = state if state is not None else _account_state(data, out)
    held_w, cash_w, gross_w = st["held_w"], st["cash_w"], st["gross_w"]
    b_rate = ds.cost_model(L.HS)[0](1.0)
    # Capture closing weights before reserving cash for any orders at the next open.
    close_invested, close_cash = gross_w, cash_w
    frac = L.base_fraction(cfg, close_invested if own_invested is None else own_invested)
    dip = cfg.get("dip", -0.01)
    min_buy = 0.2 * frac
    rows, actions = [], []
    # column order, as the backtest processes same-day buys
    keys = sorted(L.ETF17) if cfg.get("universe") == "etf17" else [k for k in names if k in dip_prices.TV_INDICES]
    for k in keys:
        i = names.index(k)
        ret = float(C[t, i] / C[t - 1, i] - 1) if np.isfinite(C[t - 1, i]) and C[t - 1, i] else None
        wins = []
        for b in data["buckets"]:
            if b["index"] != k:
                continue
            if cfg.get("conf") == "high" and b["confidence"] != "HIGH CONFIDENCE":
                continue
            eff = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))
            end = pd.Timestamp(b["window_end"])
            if eff > last or end <= nxt:   # a buy must fill before the window's last session
                continue
            wlen = (end - eff).days
            is_long = wlen >= cfg.get("min_wlen", 0)
            if not is_long and (not cfg.get("short_w") or wlen < cfg.get("short_min", 0)
                                or k in cfg.get("short_exclude", ())):
                continue
            wins.append({"end": b["window_end"], "days": wlen, "driver": b.get("driver"), "target": b.get("target"),
                         "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", ""), "long": is_long})
        if cfg.get("longest_wins"):   # the longest window takes the buy and decides its sale, as in the backtest
            wins.sort(key=lambda w: (w["long"], w["days"]), reverse=True)
        else:
            wins.sort(key=lambda w: (w["long"], w["end"]), reverse=True)   # a long call wins, as in the backtest
        mom = F["mom_rel"][t, i]
        lagging = bool(np.isfinite(mom) and mom < 0) if cfg.get("mom") == "neg" else True
        regime_ok = nifty_below if cfg.get("regime") == "nifty_down" else True
        core = regime_ok and lagging
        vol = F["vol60"][t, i]
        row = {"index": k, "etf": ETF.get(k, ""), "close": float(C[t, i]), "ret": ret, "window": wins[0] if wins else None,
               "windows": len(wins), "lagging": lagging, "mom_rel": None if not np.isfinite(mom) else float(mom),
               "vol60": None if not np.isfinite(vol) else float(vol), "full_size": core, "held": float(held_w[i]),
               "trigger_close": float(C[t, i] * (1 + dip)), "action": None}
        if cfg.get("tier_above200"):
            row["tier_blocked"] = bool(not core and F["has200"][t, i] and not F["above200"][t, i])
        if wins and ret is not None and ret <= dip and row.get("tier_blocked"):
            row["action"] = {"type": "SKIP", "why": "sector at or below its 200-day average. A new dip is required"}
        elif wins and ret is not None and ret <= dip and (core or cfg.get("tier_w")):
            mult = 1.0 if core else float(cfg.get("tier_w"))
            short_call = not wins[0]["long"]
            if short_call:
                mult *= float(cfg["short_w"])
            if cfg.get("prop"):
                mult *= float(np.clip((ret / cfg.get("prop_ref", -0.03)) ** cfg["prop"], 0, cfg.get("prop_cap", 3.0)))
            if cfg.get("voltarget"):
                mult *= float(L.volatility_multiplier(cfg, vol))
            want = frac * mult
            limits = {"sector cap": cfg.get("sec_cap", 0.25) - held_w[i], "account cap": cfg.get("gross_cap", 1.0) - gross_w,
                      "cash": cash_w / (1 + b_rate)}
            amt = min(want, *limits.values())
            if amt >= min_buy:
                row["action"] = {"type": "BUY", "size_pct": float(amt), "when": "next open", "full_size": core,
                                 "short_call": short_call, "mult": mult}
                actions.append({"type": "BUY", "index": k, "etf": ETF.get(k, ""), "size_pct": float(amt),
                                "dip": ret, "full_size": core, "short_call": short_call, "mult": mult})
                held_w[i] += amt
                gross_w += amt
                cash_w -= amt * (1 + b_rate)
            else:
                if want < min_buy:
                    why = "size %.2f%% is under the %.2f%% minimum buy" % (want * 100, min_buy * 100)
                else:
                    name = min(limits, key=limits.get)
                    why = "%s leaves room for only %.2f%% (minimum buy %.2f%%)" % (name, max(limits[name], 0) * 100, min_buy * 100)
                row["action"] = {"type": "SKIP", "why": why}
        rows.append(row)
    for p in opened:  # exits due at the next session
        i = names.index(p["index"])
        if p.get("stop_level") is not None and C[t, i] <= p["stop_level"]:
            actions.append({"type": "SELL", "index": p["index"], "etf": p["etf"], "why": "stop: closed 25% below entry",
                            "when": "next open", "weight": p["weight"]})
        elif pd.Timestamp(p["window_end"]) < _next_weekday(nxt):   # the next session is the window's last
            actions.append({"type": "SELL", "index": p["index"], "etf": p["etf"], "why": "window ends",
                            "when": "at the close on %s" % _d(nxt), "weight": p["weight"]})
    st["cash_w"], st["gross_w"] = cash_w, gross_w
    signal = {"as_of": _d(last), "next_session": _d(nxt), "nifty_below_200dma": nifty_below,
              "invested": float(held_w.sum()), "cash": float(cash_w), "actions": actions, "rows": rows}
    if cfg.get("sizing") == "hybrid":
        signal.update(invested=close_invested, cash=close_cash, base_pct=frac, min_buy_pct=min_buy)
    return signal


def lakh_report(spec, buckets, market):
    """A Rs 1 lakh-per-dip strategy: summary, open lots, trades since the freeze, next-session signal."""
    trades, _ = ds.simulate(buckets, market, mode=spec["fill"], half_spread=L.HS, cap_per_index_day=spec["cap"])
    last = market.last_day
    nxt = _next_weekday(last)
    for t in trades:
        t["etf"] = ETF.get(t["index"], "")
        t["forward"] = t["buy_day"] > FROZEN_ON
        b = buckets[t["bucket"]]
        t["window_end"], t["driver"] = b["window_end"], b.get("driver")
        if t["open"]:
            t["now_px"] = float(market.closes[t["index"]].iloc[-1])
            t["value"] = ds.BUY_AMOUNT / t["buy_px"] * t["now_px"]
            t["ret"] = float(t["value"] / t["invested"] - 1)
    summary = ds.summarize(trades)
    open_lots = [t for t in trades if t["open"]]
    fwd = [t for t in trades if t["forward"]]
    closed = sorted([t for t in trades if not t["open"]], key=lambda t: t["exit_day"])

    # next session: Rs 1 lakh per open window (or per index, with the cap) on a close down 1%+
    conf_ok = set(spec["confs"])
    rows, actions = {}, []
    for b in buckets:
        k = b["index"]
        if b["confidence"] not in conf_ok or k not in market.closes:
            continue
        eff = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[k])
        end = pd.Timestamp(b["window_end"])
        if eff > last or end <= nxt:   # a buy must fill before the window's last session
            continue
        r = market.daily_return(k)
        ret = float(r.iloc[-1]) if len(r) and r.index[-1] == last and np.isfinite(r.iloc[-1]) else None
        c = float(market.closes[k].iloc[-1])
        row = rows.setdefault(k, {"index": k, "etf": ETF.get(k, ""), "close": c, "ret": ret, "windows": 0, "window": None,
                                  "trigger_close": c * (1 + ds.DIP)})
        row["windows"] += 1
        w = {"end": b["window_end"], "days": int((end - eff).days), "driver": b.get("driver"),
             "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", "")}
        if row["window"] is None or w["end"] > row["window"]["end"]:
            row["window"] = w
    for k, row in sorted(rows.items()):
        row["action"] = None
        if row["ret"] is not None and row["ret"] <= ds.DIP:
            n = 1 if spec["cap"] else row["windows"]
            row["action"] = {"type": "BUY", "lots": n}
            actions.append({"type": "BUY", "index": k, "etf": row["etf"], "lots": n, "amount": n * ds.BUY_AMOUNT,
                            "dip": row["ret"], "when": "at the " + LAKH_FILLS[spec["fill"]]})
    ends = {}
    for t in open_lots:   # lots of a call whose window's last session is the next one are sold at that close
        if pd.Timestamp(t["window_end"]) < _next_weekday(nxt):
            e = ends.setdefault((t["index"], t["window_end"]), {"type": "SELL", "index": t["index"], "etf": t["etf"], "lots": 0,
                                                                 "why": "window ends", "when": "at the close on %s" % _d(nxt)})
            e["lots"] += 1
    actions += list(ends.values())
    held = {}
    for t in open_lots:
        held[t["index"]] = held.get(t["index"], 0) + 1
    for k, row in rows.items():
        row["held_lots"] = held.get(k, 0)

    value = sum(t["value"] for t in open_lots)
    cost = sum(t["invested"] for t in open_lots)
    fwd_pnl = sum((t["proceeds"] - t["invested"]) if not t["open"] else (t["value"] - t["invested"]) for t in fwd)
    keep = ("bucket", "index", "etf", "buy_day", "buy_px", "exit_day", "exit_px", "invested", "ret", "open", "forward",
            "window_end", "driver", "confidence", "now_px")

    def slim(ts):
        return [{k: t.get(k) for k in keep} for t in ts]

    recent = closed[-60:][::-1]
    return {
        "id": spec["id"], "kind": "lakh", "label": spec["label"], "rules": spec["rules"], "core": spec["core"],
        "fill": spec["fill"], "summary": summary,
        "open": {"lots": len(open_lots), "cost": cost, "value": value, "pnl": value - cost},
        "forward": {"from": FROZEN_ON, "buys": len(fwd), "closed": sum(1 for t in fwd if not t["open"]),
                    "invested": sum(t["invested"] for t in fwd), "pnl": fwd_pnl},
        "open_positions": slim(sorted(open_lots, key=lambda t: t["buy_day"], reverse=True)),
        "trades": slim(sorted(fwd, key=lambda t: t["buy_day"], reverse=True)) + slim([t for t in recent if not t["forward"]]),
        "signal": {"as_of": _d(last), "next_session": _d(nxt), "actions": actions,
                   "rows": sorted(rows.values(), key=lambda r: r["index"])},
    }


# ---------------------------------------------------------------------------
# Which strategy is being forward tested
# ---------------------------------------------------------------------------

def read_active():
    cfg = read_json(os.path.join(live_dir(), "config.json"), {}) or {}
    if cfg.get("active") not in STRATEGY_IDS:
        cfg = {"active": "core", "history": [{"id": "core", "from": FROZEN_ON, "set_at": None}]}
    return cfg


def set_active(sid):
    if sid not in STRATEGY_IDS:
        raise ValueError("unknown strategy")
    cfg = read_active()
    if cfg["active"] != sid:
        cfg["active"] = sid
        ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        cfg.setdefault("history", []).append({"id": sid, "from": ist.date().isoformat(), "set_at": time.time()})
        write_json(os.path.join(live_dir(), "config.json"), cfg)
    return cfg


# ---------------------------------------------------------------------------
# The refresh job
# ---------------------------------------------------------------------------

def _logged_early(r):
    """True for a log row written before its as_of close was final (a run during market hours, before prices
    dropped the part-day bar). Such a row read a part-day price as the close."""
    final = datetime.datetime.strptime(r["as_of"], "%Y-%m-%d").replace(
        hour=dip_prices.CLOSE_FINAL[0], minute=dip_prices.CLOSE_FINAL[1])
    return dip_prices.to_ist(r["logged_at"]) < final


def append_signal_log(res):
    """Append one row per strategy for this close, unless it is already logged. A row logged before its close
    was final is dropped first, so the scheduled run can record that close."""
    path = os.path.join(live_dir(), "signal_log.jsonl")
    active = read_active()["active"]
    seen = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = [x for x in f if x.strip()]
        keep = []
        for line in lines:
            try:
                r = json.loads(line)
                if _logged_early(r):
                    continue
                seen.add((r["strategy"], r["as_of"]))
            except Exception:
                pass
            keep.append(line)
        if len(keep) < len(lines):
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(keep)
    with open(path, "a", encoding="utf-8") as f:
        for s in res["strategies"]:
            sig = s["signal"]
            frozen = (s.get("forward") or {}).get("from") or FROZEN_ON
            # the freeze day's close gives the first forward session's orders, so it is logged
            if (s["id"], sig["as_of"]) in seen or sig["as_of"] < frozen:
                continue
            f.write(json.dumps(_clean({"strategy": s["id"], "as_of": sig["as_of"], "logged_at": time.time(),
                                       "trigger": res.get("trigger"), "active": s["id"] == active,
                                       "nifty_below_200dma": sig.get("nifty_below_200dma"), "actions": sig["actions"]})) + "\n")


def read_signal_log(limit=3000):
    path = os.path.join(live_dir(), "signal_log.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    return rows[-limit:][::-1]


def fresh_prices(log, accept=(), replace=()):
    """Update the traded indices now (the scheduled run must see today's close even if the cache is from this
    morning): their latest bars, merged into the stored history. Falls back to the usual 18-hour rule if that
    fails; a failed index keeps its cache. Balanced trades all 37 indices, so all of them are updated while it is
    listed. `accept` / `replace`: a person's fix for a held update (dip_prices.fetch_all)."""
    cfgs = [c for s in STRATEGIES if s["kind"] == "account" for c in (s["cfg"].get("parts") or [s["cfg"]])]
    every = any(c.get("universe") is None for c in cfgs)
    lists = [c["universe"] for c in cfgs if isinstance(c.get("universe"), list)]
    tickers = list(dip_prices.TV_INDICES) if every else sorted(set(L.ETF17).union(*lists))
    tickers += [t for t in tuple(accept) + tuple(replace) if t not in tickers]
    try:
        got = dip_prices.fetch_all(refresh=True, log=log, tickers=tickers, accept=tuple(accept), replace=tuple(replace))
        log("updated %d of %d traded indices" % (len(got), len(tickers)))
        if os.path.exists(os.path.join(dip_prices.cache_dir(), "NIFTY.csv")):
            return   # a second pass (refresh_prices) would only download the same bars again
    except Exception as e:
        log("fresh price download failed, using the cache: %s" % e)
    refresh_prices(log)


def price_check():
    """What this run's price update corrected or held (dip_prices.LAST_CHECK), for the Dip tabs; None if nothing."""
    c = dip_prices.LAST_CHECK or {}
    if not (c.get("corrected") or c.get("held")):
        return None
    return {"checked_at": c.get("checked_at"), "corrected": c.get("corrected") or [], "held": c.get("held") or []}


def execute(draws=200, workers=None, log=print, fresh=False, trigger="manual", accept=(), replace=()):
    d = live_dir()
    status = Status(d)
    workers = workers or max(1, min(6, (os.cpu_count() or 2) - 1))
    t0 = time.time()
    status.update(state="running", progress=1, message="Updating index prices", started_at=t0, error=None,
                  draws=draws, trigger=trigger)
    try:
        if fresh or accept or replace:
            fresh_prices(log, accept=accept, replace=replace)
        else:
            refresh_prices(log)
        status.update(progress=10, message="Checking the engine replay")
        ensure_replay(status, log, workers)
        status.update(progress=40, message="Building events from the engine replay")
        data = L.prepare(refresh=True, log=log)
        market = ds.Market(dip_prices.load_closes(), opens=dip_prices.load_opens())
        reports = []
        gold_error = None
        acct = [x for x in STRATEGIES if x["kind"] == "account"]
        for n, spec in enumerate(acct):
            status.update(progress=45 + int(42 * n / len(acct)), message="%s: backtest and %d random-timing draws (%ds)"
                          % (spec["label"], draws, time.time() - t0))
            if spec["cfg"].get("gold"):
                try:
                    dip_gold.prepare(data, live_dir(), log)
                except (OSError, ValueError, KeyError, ImportError) as e:
                    gold_error = str(e)
                    log("Gold strategy unavailable: %s" % e)
                    continue
            reports.append(strategy_report(data, market, spec, draws, log))
        status.update(progress=88, message="Rs 1 lakh-per-dip strategies (%ds)" % (time.time() - t0))
        bucket_sets = {}
        for spec in (x for x in STRATEGIES if x["kind"] == "lakh"):
            if spec["confs"] not in bucket_sets:
                bucket_sets[spec["confs"]] = ds.build_buckets(ds.load_bullish_days(confidences=spec["confs"]))[0]
            reports.append(lakh_report(spec, bucket_sets[spec["confs"]], market))
        res = _clean({
            "generated_at": time.time(), "prices_last_day": _d(data["cal"][-1]), "price_check": price_check(),
            "frozen_on": FROZEN_ON,
            "lakh_rules": LAKH_RULES, "gold_error": gold_error,
            "engine_replay": os.path.basename(ds.replay_file()), "capital": L.CAPITAL, "cash_rate": L.CASH_RATE,
            "div_yield": L.DIV_YIELD, "draws": draws, "trigger": trigger, "strategies": reports,
            "etf_checked": ETF_CHECKED, "etf_thin_cr": ETF_THIN_CR,
            "etfs": {k: [{"symbol": s, "amc": a, "cr": c} for s, a, c in v] for k, v in ETFS.items()},
        })
        write_json(os.path.join(d, "latest.json"), res)
        append_signal_log(res)
        try:   # your account's orders for the next session (agents/trading; does nothing while trading is off)
            from agents.trading.service import on_refresh
            on_refresh(log)
        except Exception as e:
            log("trading hook failed: %s" % e)
        status.update(state="complete", progress=100, finished_at=time.time(),
                      message="Complete in %ds" % int(time.time() - t0))
        log("complete in %ds" % int(time.time() - t0))
        return res
    except Exception as e:
        log("FAILED: %s: %s" % (type(e).__name__, e))
        log(traceback.format_exc())
        status.update(state="error", error="%s: %s" % (type(e).__name__, e), finished_at=time.time(), message="Failed")
        raise


def main(argv=None):
    p = argparse.ArgumentParser(description="Cosmic dip account strategies: backtest to the latest close + signal")
    p.add_argument("--draws", type=int, default=200)
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--fresh-prices", action="store_true", help="add the latest bars of the traded indices first")
    p.add_argument("--trigger", default="manual", help="manual or schedule (shown on the page)")
    p.add_argument("--accept", nargs="+", default=(), metavar="TICKER",
                   help="with --fresh-prices: take TradingView's bars where they disagree with the stored ones")
    p.add_argument("--replace", nargs="+", default=(), metavar="TICKER",
                   help="with --fresh-prices: replace these indices' stored history with TradingView's")
    args = p.parse_args(argv)

    def log(m):
        print("DIP_LIVE: %s" % str(m).encode("ascii", "replace").decode("ascii"), file=sys.stderr, flush=True)

    execute(draws=args.draws, workers=args.workers, log=log, fresh=args.fresh_prices, trigger=args.trigger,
            accept=tuple(args.accept), replace=tuple(args.replace))
    return 0


if __name__ == "__main__":
    sys.exit(main())
