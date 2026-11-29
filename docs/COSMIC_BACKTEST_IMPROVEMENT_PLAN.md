# Cosmic engine backtest: improvement plan

Status: plan written and Phase 1 executed 2026-11-28. No rule passed development, so Phase 2
(validation) had nothing to confirm. Results are in section 7.

## 1. Goal and the trap to avoid

The first full backtest (run `bt_20261128_101757_2480`, 2008–2026, every NSE day) found the
rulebook engine has no measurable edge: 49.8% hit against a 50.3% base rate over 9,415 published
calls, with HIGH/MEDIUM/LOW all near 50%. The goal now is to find rules that do better.

The trap is that searching is itself a source of false results. Try 40 rule variants on the same
18 years and, by chance alone, two or three will look "significant" at the 5% level. If those are
adopted, the backtest number improves and real-world accuracy does not. So every improvement is
judged under a protocol fixed before any result is seen:

| Period | Dates | Used for |
|---|---|---|
| Development | each instrument's history start (1990–2011) to 2018-12-31 | trying rules and variants freely |
| Validation | 2019-01-01 to 2022-12-31 | confirming only the rules that passed development |
| Holdout | 2023-01-01 to 2026-05-29 | one final look at the finalists; never used to choose |

- Every rule and variant evaluated is appended to a registry (`data/cosmic_backtest/lab/registry.jsonl`),
  so the number of things tried is always on record.
- Development pass: Benjamini–Hochberg false-discovery rate ≤ 10% across *all* rules tried, a
  positive hit-rate edge, and calls spread over at least 24 distinct months.
- Validation pass: one-sided p ≤ 0.05 in the validation period, same direction.
- Holdout is reported once for the finalists. A rule that fails it is not tuned and re-tried.
- A call whose outcome window crosses a period boundary is dropped, so no outcome leaks between
  periods.

## 2. What is wrong with the measurement today

1. **One shared sample.** All tuning and all reporting use the same 2008–2026 window (fixed by
   section 1).
2. **Short histories.** Nifty data starts in 2007. Sensex goes back to 1997, S&P 500 to 1990,
   commodity futures to 2000, USD/INR to 2003, the dollar index and US 10-year yield to 1990. Longer
   histories roughly double the evidence for India-wide and commodity rules.
3. **Entry one session late for astronomical calls.** The main backtest enters at the first close
   on or after the decision day. For a rule that depends only on the sky, the call is known in
   advance, so the fair entry is the close *before* the window opens. For a one-day Moon rule the
   current method scores the wrong day.
4. **Hit rate only.** Hit rate throws away magnitude. The lab adds a volatility-normalised
   directional return (a call's return in the claimed direction, minus the instrument's normal
   drift over the same length, divided by its normal spread), which detects smaller effects.
5. **Effective sample size is overstated for slow planets.** Jupiter or Saturn in a sign produces
   thousands of daily calls but only one or two independent episodes per instrument per decade.
   The lab reports distinct months with calls, and bootstraps by calendar month.
6. **No currency, rates or US-market instruments.** The lab adds USD/INR, the dollar index, the
   US 10-year yield and the S&P 500.
7. **Daily replays are slow** (15 minutes per full run), which pushed us toward sampling every 5th
   or 10th day. The lab computes the sky once for every day 1990–2027 and evaluates a rule in
   seconds, so it never needs to sample: every day is tested.
8. **Survivorship in stock baskets** (Defence, Media, Healthcare use today's leaders). Not fixable
   with free data; baskets are labelled and India-wide rules use indices.

## 3. Gaps in the current engine

### 3.1 Fidelity: rules the engine applies differently from classical practice

| Gap | Engine today | Classical practice |
|---|---|---|
| Aspects | Only conjunction within 8° counts. A benefic within 8° is labelled "aspected". | Parashari graha drishti: every planet aspects the 7th sign; Mars also 4th and 8th, Jupiter 5th and 9th, Saturn 3rd and 10th, Rahu/Ketu 5th and 9th (common practice). Affliction and strength both include aspects. |
| Conjunction | Degree orb of 8°. | Vedic association is sharing a sign. |
| Retrograde | Always an affliction. | Disputed: retrograde planets carry maximum cheshta bala (motional strength) in BPHS. |
| Moon | Tier 4, but drives 30% of published calls through 5-day "while Moon is afflicted" signals. | The rulebook itself makes the Moon a confirming micro-signal. |
| Samvatsar cabinet (§4) | Computed, never used. | Year-level theme; only 19 years of data, so it cannot be tested statistically. |
| Sun ingress chart (§3/3A) | Not implemented. | The rulebook's main monthly Teji/Manda (scarcity/abundance) rule, with an explicit equity transmission protocol. |
| Weekday repetition (§8), planetary pairs (§9) | Not implemented. | Explicit directional claims. |
| Eclipses (§5/17/18) | Mapped only to countries, so no eclipse call can be scored. | Adverse for the eclipsed sign's domain; ±15/30-day windows. |
| Transits to India's natal chart | Only the India dasha is used. | Gochara from India's Moon sign, Ashtakavarga bindus of the transited sign, Tara bala and Chandrashtama of the transit Moon. |
| Sarvatobhadra Chakra | Absent. | The traditional Indian Teji-Mandi tool. Needs a sourced vedha and commodity-letter table; not built until a reference text is provided, so nothing is invented. |

### 3.2 Western financial astrology the engine does not use

- Lunar phase. The one "astrological" market effect with peer-reviewed support: returns around new
  moons exceed returns around full moons across many countries (Dichev & Janes 2003; Yuan, Zheng &
  Zhu 2006). It is also the Vedic Amavasya/Poornima split (§10).
- Mercury, Venus and Mars retrograde periods applied to broad indices.
- Hard aspects between malefics (Mars–Saturn) and between Saturn and the outer planets;
  benefic conjunctions (Venus–Jupiter).
- A Bradley-style aspect balance index (weighted sum of planetary aspects, read for direction).

## 4. The rule lab

Package `agents/cosmic_backtest/lab/`, run with
`venv\Scripts\python.exe -m agents.cosmic_backtest.lab.run`.

- `sky.py`: every body's sidereal and tropical position and speed for every day 1990–2027 at
  06:30 UTC (midday IST), computed once with Swiss Ephemeris and cached. Plus Sun ingress
  moments with the ingress ascendant at New Delhi, new and full moons, and eclipses.
- `natal.py`: India's 1947 chart (the rulebook's own) and its Ashtakavarga, checked against the
  classical total of 337 bindus.
- `prices.py`: long histories into a separate cache (`data/cosmic_backtest/lab/prices/`).
- `rules.py`: every rule, written as "this instrument, this direction, over these dates". Each
  carries its tradition and rulebook section.
- `evaluate.py`: scores each call from the close before its window to the last close inside it
  (capped at 126 sessions), against the instrument's own up-share and drift for windows of the same
  length in the same period. Month-block bootstrap, Benjamini–Hochberg, registry append.

Every rule is fixed in code before its development result is seen. Variants are separate rules,
so they all count toward the false-discovery correction.

## 5. Pre-registered rule families

| Family | Rules | Targets |
|---|---|---|
| F1 Engine fidelity | §1 planet→commodity as the engine trades it, then with the rulebook's full commodity list, plus Vedic aspects / retrograde as strength / sign-based conjunction; §20 planet→sector as built, with aspects, with sign conjunction | commodities; Indian sectors |
| F2 Lunar phase | ±7 days and ±3 days around new moon UP, around full moon DOWN | Sensex, S&P 500 |
| F3 Moon vs India's natal Moon | Tara bala (good taras UP, bad DOWN); Chandrashtama DOWN; Chandra bala | Sensex |
| F4 Ashtakavarga | Moon in a high/low SAV sign; Jupiter and Saturn both in high/low SAV signs; Moon's own BAV ≥4 / ≤3 | Sensex |
| F5 Sun ingress chart (§3/3A) | Afflicted ingress (Teji) vs benefic ingress (Manda) for the sign's commodities; equity transmission to FMCG, banks, auto/realty/infra | commodities; Indian sectors |
| F6 Weekday repetition (§8) | 5× Mon/Wed/Fri month UP, 5× Sun/Tue/Sat DOWN; Tue/Sat months raise necessities | Sensex; crude, wheat |
| F7 Sun conjunctions (§9) | Sun+Mars energy UP; Sun+Jupiter commodities UP; Sun+Venus agri DOWN; Sun+Saturn market DOWN; Sun+Rahu market DOWN | as stated |
| F8 Eclipses (§5) | ±15 days DOWN; following 30 days DOWN | Sensex, S&P 500 |
| F9 Retrogrades (§20) | Mercury Rx indices DOWN; Venus Rx luxury DOWN; Mars Rx realty DOWN; Jupiter Rx banks DOWN; Saturn Rx PSUs DOWN | as stated |
| F10 Western aspects | Bradley-style index rising UP; Mars–Saturn hard aspect DOWN; Venus–Jupiter conjunction UP; Saturn–outer hard aspect DOWN | Sensex, S&P 500 |
| F11 Gochara | Jupiter in 2/5/7/9/11 from India's Moon UP, otherwise DOWN | Sensex |

## 6. Phases

1. **Lab and development screen.** Build the lab; score every rule above on development data;
   break the current engine down rule by rule on 2008–2018 only.
2. **Validation.** Rules that pass development are scored on 2019–2022. Finalists get one
   holdout look.
3. **Engine integration** (only for rules that survive). Add each as a signal generator; set its
   confidence from its measured hit rate instead of the rulebook's arithmetic; drop or demote rule
   families that measured worse than base rate; add an engine-variant selector to the admin
   Backtest tab so versions can be compared, and keep every run in the existing runs list.
4. **Forward ledger** on the live GPT report, scoring GPT's calls and the engine's shadow calls
   side by side. The backtest ledger stays as it is.

## 7. Results (2026-11-28)

### 7.1 Development screen: 37 rules, none passes

`python -m agents.cosmic_backtest.lab.run --split dev` (results in
`data/cosmic_backtest/lab/results/`). Every rule scored on each instrument's history up to
2018-12-31. "Detectable" is the smallest hit-rate edge the sample could reliably have seen.

| Family | Best rule | Hit vs base | Detectable | Verdict |
|---|---|---|---|---|
| F1 engine fidelity (8 rules) | F1S.signconj | 49.7% vs 49.0% | ~3 pts | no edge in any variant |
| F2 lunar phase | F2.phase7 | 51.8% vs 50.0% | ~4 pts | no edge (p = 0.10); direction matches the published research |
| F3 Moon vs India's Moon | F3.chandrabala | 52.0% vs 51.0% | ~3 pts | no edge (Tara bala 50.3% vs 50.6%) |
| F4 Ashtakavarga | F4.moon_bav | 51.9% vs 50.8% | ~2.5 pts | no edge; slow-planet SAV has 11 calls |
| F5 Sun ingress chart | F5.equities | 56.0% vs 47.7% | ~19 pts | underpowered (91 calls) |
| F6 weekday repetition | F6.necessities | 56.3% vs 52.0% | ~9 pts | underpowered; F6.market worse than chance (39.4% vs 47.6%) |
| F7 Sun conjunctions | F7.sun_rahu | 60.9% vs 40.9% | ~22 pts | 23 calls; the only p < 0.05 of 37 (p = 0.04, q = 0.91) |
| F8 eclipses | F8.window15 | 42.5% vs 37.6% | ~14 pts | underpowered |
| F9 retrogrades | F9.mercury | 38.4% vs 40.3% | ~12 pts | underpowered; Jupiter/Saturn/Venus/Mars Rx have 4–16 calls |
| F10 Western aspects | F10.saturn_outer | 46.2% vs 33.9% | ~24 pts | 39 calls; Mars–Saturn worse than chance (30.3% vs 41.6%) |
| F11 Jupiter gochara | F11.jupiter_gochara | 47.8% vs 49.6% | ~24 pts | 23 calls |

Across 37 rules, chance alone produces about two p-values below 0.05 and two above 0.95. The
screen produced one and two. After the false-discovery correction every q-value is above 0.9.

What this does and does not show:

- **Fast rules are genuinely ruled out.** Moon-based rules, the planet-condition rules and the
  aspect index each have 1,200–5,900 calls. Any edge larger than about 2–4 points would have
  shown, and none did.
- **Monthly and event rules are undecided, not disproven.** Sun-ingress Teji/Manda, weekday
  repetition, eclipses, retrogrades, conjunctions and slow-planet cycles produce tens to a few
  hundred calls in 20–30 years. They could only reveal edges of 7–50 points. Some of their raw hit
  rates look high (F5.equities 56% vs 48%) but are within what noise produces at that sample size.
- **Engine fidelity fixes don't help.** Adding Vedic aspects, treating retrograde as strength, or
  using sign-based conjunction all leave the planet→commodity and planet→sector rules at the base
  rate.

### 7.2 Engine bug found

`signals._commodity_signals` keeps only rulebook items that match the commodity bridge with exact
case. Section 1's lists are lower-case after the first item, so the rule trades only Sun→Gold and
Moon→Silver; copper, wheat, rice, sugar and cotton for Sun, Moon, Mars, Jupiter and Venus never
fire (test: `test_engine_commodity_map_reproduces_the_case_bug`). The corrected mapping
(`F1C.fixedmap`) scores 48.9% vs 49.9%, so fixing it changes coverage, not accuracy.

### 7.3 The current engine on 2008–2018 only

Published calls at their own horizon: 49.8% vs 50.3% (n = 5,028). By rule: pada→sub-sector 48.7%
vs 49.7%, dignity→sector 51.6% vs 52.1%, condition→commodity 50.4% vs 49.6%, retrograde→sector
45.9% vs 44.0%. By confidence: HIGH 50.2% vs 51.2%, MEDIUM 50.4% vs 50.3%, LOW 48.7% vs 49.2%. The
same picture as the full 2008–2026 run.

### 7.4 Validation and holdout

Not used. No rule passed development, so there was nothing to confirm. Both periods stay clean for
future pre-registered rules.

### 7.5 The four missing sections added to the engine itself

`agents/cosmic_engine/signals_extra.py` adds generators for §3/3A (Sun ingress Teji/Manda and
its equity transmission), §8 (weekday repetition), §9 (Sun conjunctions) and §5/17/18 applied to
markets (India-chart eclipse rules, famine-sign eclipses on grains, Libra solar eclipse on real
estate). They run through the engine's normal stages: gate, divisional confirmation, conflict
resolution. They are **off by default** (`COSMIC_ENGINE_EXTRA_RULES=1`, `--extra-rules` on the
backtest CLI, or the checkbox on the admin Backtest tab), so the live shadow engine is unchanged.

Daily engine backtest, 2008–2018 only (runs `bt_20261128_170524_254a` as built and `_172e` with
the sections), published calls at their own horizon:

| | Calls | Hit | Base | Edge (95% range) |
|---|---|---|---|---|
| Engine as built | 5,028 | 49.8% | 50.4% | −0.6 (−2.1 to +1.0) |
| Engine + the four sections | 5,469 | 49.6% | 50.3% | −0.7 (−2.2 to +0.8) |
| The new calls alone | 484 | 47.9% | 48.9% | −1.0 (−6.1 to +4.2) |

By section, published: Sun ingress→commodities 40.3% vs 50.7% (62 calls); ingress→sectors 50.0%
vs 47.9% (40); weekday repetition 47.7% vs 49.3% (111); Sun conjunctions 53.9% vs 48.6% (206,
range −3.3 to +13.4); eclipses→markets 35.4% vs 48.0% (65). Including suppressed calls, the eclipse
rules came out worse than chance (30.9% vs 47.4%, range −26.6 to −6.5), driven by grain calls after
"famine" eclipses. With ten slices examined, and about 25 eclipses behind those calls, one
significant result is within what chance produces. HIGH/MEDIUM/LOW are unchanged in accuracy. The
new calls also displaced 43 original published calls through conflict resolution.

Verdict: adding the four sections does not improve the engine. Keep the switch off.

### 7.6 What to do with this

1. **Integrate nothing new.** No rule earned it.
2. **Make confidence honest.** Every rule family measures at the base rate, so the engine's
   HIGH/MEDIUM/LOW and the report's 70–85% probabilities overstate reliability. Either replace them
   with measured accuracy per rule family or label calls as astrological views without a measured
   edge.
3. **Fix the section 1 bug** for fidelity to the rulebook, knowing it won't move accuracy.
4. **Underpowered families need more data, not more variants.** Monthly rules add about 10–12
   classified events a year; the forward ledger will accumulate them, but a verdict will take years.
5. **New rule ideas go through the lab:** write the rule, run development, and send at most a few
   pre-declared finalists to validation. A Sarvatobhadra Chakra rule needs its vedha and
   commodity-letter tables from a reference text before it can be written without inventing
   content.
6. **Build the forward ledger next.** The only place an edge might still exist is in the live
   report's non-astrological reasoning (news, economic data, price trend), and only a forward record
   can measure that.
