"""
cosmic_agent.py — Cosmic Financial Analyst Agent for the Kagger AI Agent Marketplace.

Combines geopolitical intelligence, macroeconomic indicators, and astrological/planetary
analysis to produce institutional-grade global market forecasts using GPT-5.5.

Pipeline:
  1. Perplexity sonar-pro (pro_search) → Geopolitical intelligence
  2. Perplexity sonar-pro (pro_search) → Astrological/cosmic data
  3. Perplexity /search API → Economic indicators
  4. GPT-5.5 synthesis → Full 11-section cosmic macro report
"""

import sys
import os
import re
import time
import threading
import traceback
import json
import datetime
from agents.utils.ephemeris import generate_cosmic_data_report
from agents.utils.sky_timeline import generate_sky_timeline
from agents.utils.market_data import get_live_market_data
from agents import cosmic_engine

from flask import request, jsonify

from agents.base import (
    create_agent_job, update_agent_job, get_agent_job,
    store_latest_result, get_latest_result, cosmic_model_config,
)
from agents.prompts.cosmic_prompts import (
    COSMIC_SYNTHESIS_PROMPT, COSMIC_CHAT_PROMPT, COSMIC_CHAT_RULEBOOK_EXCERPT,
    COSMIC_PDF_AUGMENTATION_TEXT,
    COSMIC_GEOPOLITICAL_QUERY, COSMIC_ECONOMIC_QUERY,
)


# =====================================================================
# CONSTANTS
# =====================================================================
COSMIC_CACHE_TTL_HOURS = 16  # Cache results for 16 hours
COSMIC_CACHE_KEY = "GLOBAL"  # Slot for the default focus; other regions get their own (below)

COSMIC_DEFAULT_FOCUS = "All Regions (Global + India)"

# Every focus the UI can ask for. Only used to scan for the newest cached report when /latest
# is called without a region, so a report built for either region can be restored on page load.
COSMIC_REGION_FOCUSES = (
    COSMIC_DEFAULT_FOCUS,
    "India Focus",
)


def _cache_key_for(region_focus):
    """
    Cache slot for one region focus.

    Both focuses used to share the single "GLOBAL" slot, and since store_latest_result overwrites
    by key, generating one report evicted the other. The effect was that whichever region ran
    last answered instantly from cache while the other paid the full ~15-minute pipeline on
    EVERY request - which reads as "the India report never finishes" when Global is the one
    that happens to be cached. Keying by region lets both live at once.

    The default focus keeps the "GLOBAL" key so an already-cached report is not orphaned.
    """
    focus = (region_focus or "").strip()
    if not focus or focus == COSMIC_DEFAULT_FOCUS:
        return COSMIC_CACHE_KEY
    slug = re.sub(r"[^A-Za-z0-9]+", "_", focus).strip("_").upper()
    return slug or COSMIC_CACHE_KEY

# Synthesis model / reasoning effort, shared with the micro agent via agents/base.py so the two
# cannot drift apart. Defaults are gpt-5.4 at xhigh effort — see the rationale in base.py, in
# short: gpt-5.4 is covered by the complimentary daily token allowance and gpt-5.5 is not.
# Overridable with COSMIC_SYNTHESIS_MODEL / COSMIC_REASONING_EFFORT.
COSMIC_SYNTHESIS_MODEL, COSMIC_REASONING_EFFORT = cosmic_model_config()

# Prompt-path caps for the two live feeds. Without these the user message is unbounded:
# the Perplexity /search economic feed alone can reach ~60k chars at max_tokens_per_page
# =1024 across 15 results, which is the main source of run-to-run token variance. The
# [:50000] slices further down apply only to the STORED copy, not to the prompt.
COSMIC_GEOPOLITICAL_PROMPT_CAP = 12000
COSMIC_ECONOMIC_PROMPT_CAP = 24000


def _extract_json_object(text):
    """
    Best-effort extraction of a single JSON object from an LLM response.

    Handles the two ways GPT commonly breaks strict json.loads:
      - wrapping the object in a ```json ... ``` (or plain ```) markdown fence, and
      - adding prose before/after the object.
    Returns the candidate JSON string (caller still parses it, with strict=False so
    literal control characters inside strings are tolerated).
    """
    if not text:
        return ""
    s = text.strip()
    # Pull the body out of a fenced block if one is present (anywhere, not just edges).
    if "```" in s:
        import re
        m = re.search(r"```(?:json)?\s*(.*?)\s*```", s, re.DOTALL)
        if m and m.group(1).strip():
            s = m.group(1).strip()
    # Slice to the outermost braces to drop any stray prose around the object.
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        s = s[start:end + 1]
    return s


def _repair_truncated_json(text):
    """
    Salvage a JSON object that the model stopped writing mid-way.

    A synthesis that runs out of output budget ends mid-token - an unterminated string plus a
    couple of unclosed containers - which fails json.loads outright and drops the entire report
    to the raw-text fallback even though almost all of it arrived intact. One observed run lost
    52 characters of 89,456 and still rendered nothing but a wall of raw JSON.

    This rewinds to the last position at which every open container held only complete values,
    then closes the containers that were open there. Commas and braces inside string literals
    are ignored, as are escaped quotes.

    Returns "" when nothing is salvageable, so the caller falls back to raw text as before.
    """
    if not text:
        return ""

    stack = []
    in_string = False
    escape = False
    cut = -1          # slice end of the last known-complete state
    cut_stack = None  # containers open at that point

    for i, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]":
            if stack:
                stack.pop()
            cut, cut_stack = i + 1, list(stack)
        elif ch == ",":
            # Everything before a comma is a complete element of the current container.
            cut, cut_stack = i, list(stack)

    if cut <= 0 or not cut_stack:
        return ""
    return text[:cut].rstrip().rstrip(",") + "".join(reversed(cut_stack))


# =====================================================================
# DATA FETCHING HELPERS
# =====================================================================

def _fetch_geopolitical_intelligence(call_perplexity_api_fn):
    """
    Step 1: Fetch live geopolitical events via Perplexity sonar-pro with Pro Search.
    Returns the raw text response with citations.
    """
    messages = [
        {"role": "system", "content": "You are a geopolitical intelligence analyst. Provide comprehensive, factual, data-rich analysis of current global events. Include specific dates, numbers, and verified facts."},
        {"role": "user", "content": COSMIC_GEOPOLITICAL_QUERY}
    ]

    try:
        result = call_perplexity_api_fn(
            messages,
            model="sonar-pro",
            temperature=0.3,
            timeout=180,
            use_streaming=True,
            enable_pro_search=True,
        )
        if result:
            print(f"COSMIC_AGENT: Geopolitical intelligence fetched ({len(result)} chars)", file=sys.stderr)
            return result
    except Exception as e:
        print(f"COSMIC_AGENT: Geopolitical fetch error: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)

    # Never invite the model to fill the gap from memory: remembered "current events" are stale and
    # read as live. The prompt tells it to say the data was unavailable instead.
    return ("GEOPOLITICAL DATA UNAVAILABLE for this run. Do not substitute remembered events; say in "
            "the report that live geopolitical data was unavailable.")


def _fetch_economic_indicators(call_perplexity_search_api_fn):
    """
    Step 3: Fetch latest economic indicators via Perplexity structured search API.
    Returns formatted text from search results.
    """
    search_domains = [
        "tradingeconomics.com", "worldbank.org", "imf.org",
        "reuters.com", "bloomberg.com", "investing.com",
        "rbi.org.in", "federalreserve.gov", "ecb.europa.eu",
        "boj.or.jp", "bea.gov", "bls.gov",
    ]

    try:
        results = call_perplexity_search_api_fn(
            query=COSMIC_ECONOMIC_QUERY,
            search_domain_filter=search_domains,
            search_recency_filter="week",
            max_results=15,
            max_tokens_per_page=1024,
            timeout=120,
        )

        if results:
            context = "## LATEST ECONOMIC DATA (from verified sources):\n\n"
            for idx, res in enumerate(results):
                context += f"**[{idx+1}] {res.get('title', 'N/A')}**\n"
                context += f"Source: {res.get('url', 'N/A')}\n"
                if res.get('date'):
                    context += f"Date: {res.get('date')}\n"
                context += f"{res.get('snippet', '')}\n\n"

            print(f"COSMIC_AGENT: Economic indicators fetched ({len(results)} sources, {len(context)} chars)", file=sys.stderr)
            return context
    except Exception as e:
        print(f"COSMIC_AGENT: Economic indicators fetch error: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)

    return ("ECONOMIC INDICATOR DATA UNAVAILABLE for this run. Do not substitute remembered rates or "
            "figures; say in the report that live economic data was unavailable.")


# =====================================================================
# BACKGROUND PIPELINE
# =====================================================================

def _run_cosmic_analysis(
    job_id,
    region_focus,
    call_openai_api_fn,
    call_perplexity_api_fn,
    call_perplexity_search_api_fn,
):
    """
    Background thread: full cosmic analysis pipeline.
    Steps:
        1. Fetch geopolitical intelligence (Perplexity sonar-pro, pro_search)
        2. Fetch astrological/cosmic data (Perplexity sonar-pro, pro_search)
        3. Fetch economic indicators (Perplexity /search API)
        4. Synthesize everything via GPT-5.5
    """
    start_time = time.time()

    try:
        # ── Step 1: Geopolitical Intelligence ─────────────────────
        update_agent_job(job_id, {"progress": "🌍 Gathering global geopolitical intelligence..."})
        print(f"COSMIC_AGENT: Step 1 — Fetching geopolitical intelligence", file=sys.stderr)

        geopolitical_context = _fetch_geopolitical_intelligence(call_perplexity_api_fn)

        step1_time = int(time.time() - start_time)
        print(f"COSMIC_AGENT: Step 1 done in {step1_time}s", file=sys.stderr)

        # ── Step 2: Astrological/Cosmic Data ──────────────────────
        update_agent_job(job_id, {"progress": "🪐 Analyzing planetary transits and cosmic alignments..."})
        print(f"COSMIC_AGENT: Step 2 — Calculating exact astronomical ephemeris data", file=sys.stderr)

        astro_context = generate_cosmic_data_report()

        # Dated sky facts: direction of motion, sign-change / station / pada dates, exact
        # conjunctions and oppositions, combustion, lunations, eclipses, recent and upcoming, in
        # IST. Without it the model inferred dates from the positions snapshot and got them wrong
        # (Rahu "about to enter Sagittarius" the day after it entered Capricorn). Facts only: no
        # engine signals reach the prompt, so the report and the engine stay independent.
        try:
            astro_context += "\n\n" + generate_sky_timeline()
        except Exception as exc:
            print("COSMIC_AGENT: sky timeline failed (%s: %s); sending positions only"
                  % (type(exc).__name__, ascii(str(exc))), file=sys.stderr)

        # Shadow engine: compute the deterministic chart alongside the existing feed. This does
        # NOT touch the prompt — it exists so we can measure how often the model's asserted
        # D9/D10/pada/sub-sector values were right before anything depends on the engine.
        # See docs/COSMIC_ENGINE_MIGRATION.md section 4.0.1. Disable with COSMIC_ENGINE_MODE=off.
        engine_state = cosmic_engine.run_shadow(datetime.datetime.now(datetime.timezone.utc))

        step2_time = int(time.time() - start_time)
        print(f"COSMIC_AGENT: Step 2 done in {step2_time}s", file=sys.stderr)

        # ── Step 3: Economic Indicators ───────────────────────────
        update_agent_job(job_id, {"progress": "📊 Fetching latest economic indicators and market data..."})
        print(f"COSMIC_AGENT: Step 3 — Fetching economic indicators", file=sys.stderr)

        economic_context = _fetch_economic_indicators(call_perplexity_search_api_fn)
        
        # Append exact deterministic market prices (including MCX India)
        exact_prices = get_live_market_data()
        economic_context = exact_prices + "\n\n" + economic_context

        step3_time = int(time.time() - start_time)
        print(f"COSMIC_AGENT: Step 3 done in {step3_time}s", file=sys.stderr)

        # ── Step 4: Synthesis ─────────────────────────────────────
        update_agent_job(job_id, {"progress": "🌌 Synthesizing Cosmic Macro Intelligence Report..."})
        print(f"COSMIC_AGENT: Step 4 — synthesis "
              f"(model={COSMIC_SYNTHESIS_MODEL}, effort={COSMIC_REASONING_EFFORT or 'default'})",
              file=sys.stderr)

        # Build the PDF augmentation section
        pdf_section = ""
        if COSMIC_PDF_AUGMENTATION_TEXT.strip():
            pdf_section = f"""
## ADDITIONAL ASTROLOGICAL REFERENCE (from PDF source):
{COSMIC_PDF_AUGMENTATION_TEXT}
"""

        # Build the system prompt with the PDF augmentation
        system_prompt = COSMIC_SYNTHESIS_PROMPT.format(
            pdf_augmentation=pdf_section,
            region_focus=region_focus,
        )

        # Build the user message with all gathered data. Both live feeds are capped here —
        # see COSMIC_*_PROMPT_CAP above for why.
        # India date, matching the sky feed (IST). The host clock is UTC on Azure, which dated
        # manual runs between 00:00 and 05:30 IST a day early.
        ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        current_date = datetime.datetime.now(ist).strftime("%B %d, %Y")
        user_message = f"""## REPORT DATE: {current_date}
## REGION FOCUS: {region_focus}

---

## FEED 1: GEOPOLITICAL INTELLIGENCE

{geopolitical_context[:COSMIC_GEOPOLITICAL_PROMPT_CAP]}

---

## FEED 2: COSMIC/ASTROLOGICAL DATA

{astro_context}

---

## FEED 3: ECONOMIC INDICATORS

{economic_context[:COSMIC_ECONOMIC_PROMPT_CAP]}

---

Now produce the complete Cosmic Macro Intelligence Report as a single JSON object following the exact schema specified in your instructions. Be comprehensive, data-driven, and blend astrological reasoning with macroeconomic logic throughout. Return ONLY valid JSON."""

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        # Token accounting for the migration (docs/COSMIC_ENGINE_MIGRATION.md section 7.3):
        # every phase must move this number in the intended direction.
        print(f"COSMIC_AGENT: prompt size — system={len(system_prompt)} ch, "
              f"user={len(user_message)} ch, total={len(system_prompt) + len(user_message)} ch",
              file=sys.stderr)

        # The synthesis is the long pole of the whole run, and almost all of it is silent:
        # gpt-5.4 at xhigh reasoning sits on a ~140k-char prompt and emits NOTHING for 6-8
        # minutes before the first content token, then writes the ~92k-char report in ~3.
        #
        # That silence is why this step never finished on Azure. It used to be a streamed Chat
        # Completions call, on the theory that streaming keeps the connection alive. It does
        # not: with no bytes moving, Azure's outbound SNAT drops the flow at ~4 minutes without
        # telling either end. The read then blocked for the full 900s timeout, and the SDK's two
        # retries repeated the whole thing (45+ minutes), while the ticker below kept the job
        # looking alive. Localhost has no SNAT, so it always worked there.
        #
        # Background mode removes the long-lived connection entirely: OpenAI runs the job and we
        # poll it with short requests. timeout is now the overall deadline, after which the job
        # is cancelled and this step fails with a real error.
        #
        # The ticker is a wall-clock thread because nothing comes back while the job runs.
        synth_start = time.time()
        synth_done = threading.Event()

        def _synthesis_ticker():
            while not synth_done.wait(10):
                mins, secs = divmod(int(time.time() - synth_start), 60)
                update_agent_job(job_id, {"progress": (
                    f"🌌 Synthesizing the Cosmic Macro report — {mins}m {secs:02d}s elapsed. "
                    f"This step usually takes 15-20 minutes.")})

        threading.Thread(target=_synthesis_ticker, daemon=True,
                         name="cosmic-synthesis-ticker").start()

        try:
            analysis_result = call_openai_api_fn(
                messages,
                model=COSMIC_SYNTHESIS_MODEL,
                # 40-minute overall deadline. Scoring every call with Section 30 and writing its
                # score_trace made the synthesis ~19 min on 2026-11-29 (it was ~10), too close to
                # the old 25-minute limit.
                timeout=2400,
                reasoning_effort=COSMIC_REASONING_EFFORT,
                background=True,
            )
        finally:
            # Stop the ticker on the error path too, so a failed synthesis doesn't leave a
            # thread overwriting the error status with stale progress text.
            synth_done.set()

        elapsed_total = int(time.time() - start_time)
        print(f"COSMIC_AGENT: Step 4 done — {len(analysis_result)} chars in {elapsed_total}s total", file=sys.stderr)

        # ── Parse JSON response ─────────────────────────────────────
        structured_data = None
        raw_analysis = analysis_result

        clean = _extract_json_object(analysis_result)

        try:
            # strict=False tolerates literal control chars (newlines/tabs) inside
            # string values — a very common reason LLM JSON fails strict parsing.
            structured_data = json.loads(clean, strict=False)
            print(f"COSMIC_AGENT: ✓ JSON parsed successfully — {len(structured_data)} top-level keys", file=sys.stderr)
        except (json.JSONDecodeError, TypeError) as jde:
            # Log head/tail + length so we can tell a truncated response (tail not '}')
            # apart from a formatting issue, without dumping the whole payload.
            full = analysis_result or ""
            pos = getattr(jde, "pos", -1)
            head = full[:300].replace("\n", "\\n")
            tail = full[-300:].replace("\n", "\\n")
            print(f"COSMIC_AGENT: ⚠ JSON parse failed ({jde}) at pos {pos}; "
                  f"raw_len={len(full)}. HEAD={head!r} TAIL={tail!r}. Attempting repair.",
                  file=sys.stderr)
            structured_data = None

            # A truncated response still carries almost the whole report, and the raw-text
            # fallback renders it as an unreadable wall of JSON. Close the dangling containers
            # and keep everything that arrived complete rather than losing the lot.
            repaired = _repair_truncated_json(clean)
            if repaired:
                try:
                    structured_data = json.loads(repaired, strict=False)
                    print("COSMIC_AGENT: recovered truncated JSON - %d top-level keys "
                          "from a %d-char truncated response"
                          % (len(structured_data), len(clean)), file=sys.stderr)
                except (json.JSONDecodeError, TypeError) as rde:
                    print("COSMIC_AGENT: truncation repair did not parse either (%s); "
                          "falling back to raw text" % rde, file=sys.stderr)

        # Shadow comparison: how much of what the model just asserted was actually correct?
        # Logs a one-line scorecard per run; never raises.
        engine_comparison = cosmic_engine.log_shadow_comparison(engine_state, structured_data)

        # ── Store result ────────────────────────────────────────────
        result_data = {
            "structured": structured_data,  # Parsed JSON (or None)
            "analysis": raw_analysis,  # Raw GPT output (markdown fallback)
            "region_focus": region_focus,
            "geopolitical_context": geopolitical_context[:50000],
            "astro_context": astro_context[:50000],
            "economic_context": economic_context[:50000],
            "analyzed_at": time.time(),
            "analysis_time_seconds": elapsed_total,
            "model_used": COSMIC_SYNTHESIS_MODEL,
            "reasoning_effort": COSMIC_REASONING_EFFORT,
            # Shadow-mode only; nothing in the UI reads these. They persist the comparison
            # corpus and let chat reuse the computed state after the Deploy 2 cutover.
            "engine_mode": cosmic_engine.ENGINE_MODE,
            "engine_state": engine_state,
            "engine_comparison": engine_comparison,
        }

        store_latest_result("cosmic", _cache_key_for(region_focus), result_data)

        # Forward ledger: store_latest_result overwrites, so this append-only record is the only
        # history of published calls (needed to score or trade them later). Never raises.
        try:
            from agents import cosmic_ledger
            cosmic_ledger.record_report(result_data)
        except Exception as le:
            print("COSMIC_LEDGER: import/record failed: %s" % le, file=sys.stderr)

        update_agent_job(job_id, {
            "status": "complete",
            "progress": "Analysis complete!",
            "result": result_data,
            "completed_at": time.time(),
            "total_time": elapsed_total,
        })

        print(f"COSMIC_AGENT: ✓ Complete in {elapsed_total}s", file=sys.stderr)

    except Exception as e:
        print(f"COSMIC_AGENT ERROR: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        update_agent_job(job_id, {
            "status": "error",
            "error": f"Cosmic analysis failed: {str(e)}",
        })


# =====================================================================
# FLASK ROUTE REGISTRATION
# =====================================================================

def register_cosmic_routes(
    app,
    call_openai_api_fn,
    call_perplexity_api_fn,
    call_perplexity_search_api_fn,
):
    """
    Register all Cosmic Financial Analyst Agent API routes.

    Args:
        app: Flask app instance
        call_openai_api_fn: Reference to call_openai_api from handler.py (for GPT-5.5)
        call_perplexity_api_fn: Reference to call_perplexity_api (sonar-pro chat)
        call_perplexity_search_api_fn: Reference to call_perplexity_search_api (/search)
    """

    # =================================================================
    # POST /agent/cosmic/analyze
    # =================================================================
    @app.route("/agent/cosmic/analyze", methods=["POST"])
    def agent_cosmic_analyze():
        """Start a Cosmic Financial Analyst analysis job."""
        try:
            data = request.get_json(force=True)
            region_focus = data.get("region_focus", "All Regions (Global + India)")
            force_refresh = data.get("force_refresh", False)

            print(f"COSMIC_AGENT: Starting analysis — focus: {region_focus}", file=sys.stderr)

            # Check cached result (6-hour TTL)
            if not force_refresh:
                existing = get_latest_result("cosmic", _cache_key_for(region_focus))
                if existing:
                    age_hours = (time.time() - existing["stored_at"]) / 3600
                    if age_hours < COSMIC_CACHE_TTL_HOURS:
                        # Check if same region focus
                        cached_focus = existing.get("result", {}).get("region_focus", "")
                        if cached_focus == region_focus:
                            age_minutes = int(age_hours * 60)
                            print(f"COSMIC_AGENT: Returning cached result ({age_minutes}m old)", file=sys.stderr)
                            return jsonify({
                                "status": "complete",
                                "result": existing["result"],
                                "cached": True,
                                "age_minutes": age_minutes,
                            })

            job_id = create_agent_job("cosmic", _cache_key_for(region_focus))

            thread = threading.Thread(
                target=_run_cosmic_analysis,
                args=(
                    job_id,
                    region_focus,
                    call_openai_api_fn,
                    call_perplexity_api_fn,
                    call_perplexity_search_api_fn,
                ),
            )
            thread.daemon = True
            thread.start()

            return jsonify({
                "job_id": job_id,
                "status": "processing",
                "message": f"Cosmic analysis started — focus: {region_focus}",
            })

        except Exception as e:
            print(f"COSMIC_AGENT ERROR: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return jsonify({"error": str(e)}), 500

    # =================================================================
    # GET /agent/cosmic/<job_id>/status
    # =================================================================
    @app.route("/agent/cosmic/<job_id>/status", methods=["GET"])
    def agent_cosmic_status(job_id):
        """Poll endpoint for Cosmic Agent job status."""
        try:
            job = get_agent_job(job_id)
            if not job:
                # Include a `status` field so the client can act on it rather than stall.
                return jsonify({"status": "error", "error": "Job not found or expired"}), 404

            if job["status"] == "processing":
                return jsonify({
                    "status": "processing",
                    "progress": job.get("progress", "Analyzing..."),
                    "elapsed_seconds": int(time.time() - job["started_at"]),
                })
            elif job["status"] == "complete":
                return jsonify({"status": "complete", "result": job["result"]})
            elif job["status"] == "error":
                return jsonify({"status": "error", "error": job["error"]})

            return jsonify({"status": "error", "error": "Unknown job status"}), 500
        except Exception as e:
            # Never let the poll endpoint emit an empty/HTML body — always valid JSON.
            print(f"COSMIC_AGENT_STATUS ERROR: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return jsonify({"status": "error", "error": f"Status check failed: {str(e)}"}), 500

    # =================================================================
    # POST /agent/cosmic/chat
    # =================================================================
    # The chat runs as a job the page polls, for the same reason the report does. With the full
    # rulebook in its prompt (~200k chars) an answer took minutes and outlived Azure's 230s
    # front-end limit, which handed the browser an empty body ("Unexpected end of JSON input").
    # The rulebook is out of the chat again (see below), which brings answers back to well under
    # a minute, but a job keeps a slow answer from ever hitting that limit. The OpenAI call uses
    # background mode, so the Azure SNAT idle drop can't hit it either, and polls it every 2s
    # rather than the default 10s, which would add up to 10s to every answer.
    COSMIC_CHAT_DEADLINE = 900  # seconds; the OpenAI job is cancelled and the chat fails visibly

    def _run_cosmic_chat(job_id, messages):
        try:
            answer = call_openai_api_fn(
                messages,
                model=COSMIC_SYNTHESIS_MODEL,
                timeout=COSMIC_CHAT_DEADLINE,
                reasoning_effort=COSMIC_REASONING_EFFORT,
                background=True,
                poll_interval=2,
            )
            if not (answer or "").strip():
                raise RuntimeError("The model returned an empty answer. Please ask again.")
            update_agent_job(job_id, {"status": "complete", "result": {"answer": answer}})
        except Exception as e:
            print(f"COSMIC_AGENT_CHAT ERROR: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            update_agent_job(job_id, {"status": "error", "error": str(e)})

    @app.route("/agent/cosmic/chat", methods=["POST"])
    def agent_cosmic_chat():
        """Start a chat answer about the completed cosmic analysis; returns a job_id to poll."""
        try:
            data = request.get_json(force=True)
            question = data.get("question", "").strip()
            analysis_context = data.get("analysis_context", "").strip()

            if not question:
                return jsonify({"error": "Question is required"}), 400
            if not analysis_context:
                return jsonify({"error": "Analysis context is required. Generate the report first."}), 400

            geopolitical_ctx = data.get("geopolitical_context", "Not available")
            astro_ctx = data.get("astro_context", "Not available")
            economic_ctx = data.get("economic_context", "Not available")

            # Not the full rulebook. Adding all 89k chars of it (2026-11-29) took answers from
            # 20-30s to several minutes: it doubled the prompt and had the model re-run Section 30
            # for every question. Published predictions don't need it, since each carries its
            # score_trace. The chat gets only Sections 20 and 25 (~20k chars), the lookup tables
            # for a sector the report doesn't cover, which it answers as an unscored view.
            # The system prompt is identical for every question about one report, so OpenAI's
            # prompt caching covers it from the second question on.
            chat_prompt = COSMIC_CHAT_PROMPT.format(
                rulebook_excerpt=COSMIC_CHAT_RULEBOOK_EXCERPT,
                analysis=analysis_context[:40000],
                geopolitical_context=geopolitical_ctx[:15000],
                # Positions (~2k) + dated sky timeline (~30k with D9/D10, dasha, yogas and the
                # Section 4/11 facts): the old 15000 cut off everything after the first events.
                astro_context=astro_ctx[:40000],
                economic_context=economic_ctx[:15000],
            )

            messages = [
                {"role": "system", "content": chat_prompt},
                {"role": "user", "content": question},
            ]

            job_id = create_agent_job("cosmic_chat", "chat")
            threading.Thread(target=_run_cosmic_chat, args=(job_id, messages), daemon=True,
                             name=f"cosmic-chat-{job_id[:8]}").start()

            return jsonify({"job_id": job_id, "status": "processing"})

        except Exception as e:
            print(f"COSMIC_AGENT_CHAT ERROR: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return jsonify({"error": str(e)}), 500

    # =================================================================
    # GET /agent/cosmic/chat/<job_id>/status
    # =================================================================
    @app.route("/agent/cosmic/chat/<job_id>/status", methods=["GET"])
    def agent_cosmic_chat_status(job_id):
        """Poll endpoint for a chat answer. Always answers with JSON."""
        try:
            job = get_agent_job(job_id)
            if not job:
                return jsonify({"status": "error", "error": "Chat job not found or expired"}), 404
            if job["status"] == "processing":
                return jsonify({"status": "processing",
                                "elapsed_seconds": int(time.time() - job["started_at"])})
            if job["status"] == "complete":
                return jsonify({"status": "complete", "answer": (job.get("result") or {}).get("answer", "")})
            return jsonify({"status": "error", "error": job.get("error") or "Chat failed"})
        except Exception as e:
            print(f"COSMIC_AGENT_CHAT_STATUS ERROR: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return jsonify({"status": "error", "error": f"Status check failed: {str(e)}"}), 500

    # =================================================================
    # GET /agent/cosmic/latest
    # =================================================================
    @app.route("/agent/cosmic/latest", methods=["GET"])
    def agent_cosmic_latest():
        """
        Latest cached result, for persistence across tab switches.

        With ?region_focus= it answers for that region only. Without one - which is what the
        page-load fetch sends - it returns whichever region was generated most recently, rather
        than assuming the default focus and hiding a freshly built India report.
        """
        requested = (request.args.get("region_focus") or "").strip()
        if requested:
            keys = [_cache_key_for(requested)]
        else:
            keys = []
            for focus in COSMIC_REGION_FOCUSES:
                key = _cache_key_for(focus)
                if key not in keys:
                    keys.append(key)

        newest = None
        for key in keys:
            candidate = get_latest_result("cosmic", key)
            if candidate and (newest is None
                              or candidate["stored_at"] > newest["stored_at"]):
                newest = candidate

        if newest:
            return jsonify({
                "status": "complete",
                "result": newest["result"],
                "age_minutes": round((time.time() - newest["stored_at"]) / 60),
            })

        return jsonify({"status": "none", "message": "No cached result found"})
