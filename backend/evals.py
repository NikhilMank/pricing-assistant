"""Lightweight evaluation of the agents' output.

Checks, for a handful of example cases:
  1. structure       the output has the expected fields and types
  2. numbers         every number the agents cite appears in the data we gave them
  3. price safety    final price is not below cost and is inside the allowed range
  4. tier rules      low tier holds the usual price, medium moves at most 5%
  5. reject          a rejected proposal falls back to the usual price
  6. revision cap    the loop stops after MAX_STRATEGIST_RUNS passes (and after a time limit)
Plus a few tests of the safety rules and the revision loop with deliberately bad inputs: the reviewer sees the
analysis, sends weak analyses back to the analyst and weak proposals back to the strategist, and uses its own model.
Plus tests of the custom refit (no model needed): with default options it reproduces the saved official numbers,
its prices obey the same rules, and invalid options are rejected.

Run from the backend folder:
  ../.venv/bin/python -W ignore evals.py          offline, with the fake model (free, instant)
  ../.venv/bin/python -W ignore evals.py --live   with the real model (Gemini on Vertex AI, or LLM_PROVIDER=bedrock for Claude on Bedrock)
Exit code is 1 if any check fails.
"""
import copy
import importlib.util
import math
import os
import sys
import time
import types

if "--live" not in sys.argv:
    os.environ["LLM_PROVIDER"] = "fake"
else:
    # real model: Vertex AI (Gemini) unless LLM_PROVIDER=bedrock is set
    os.environ["LLM_PROVIDER"] = "bedrock" if os.environ.get("LLM_PROVIDER") == "bedrock" else "vertex"

from app import agents  # noqa: E402  (after the environment is set)
from app.store import find_series, results  # noqa: E402
from app.checks import (  # noqa: E402  (the check logic is shared with the live analysis, see app/checks.py)
    analysis_texts, analyst_mentions_promotions, check_structure, cited_numbers, low_tier_holds_usual,
    medium_move_percent, medium_tier_within_cap, mentions_promotions, number_is_known, payload_numbers,
    price_in_allowed_range, price_not_below_cost, run_checks, unknown_numbers)

# Example cases. "expect" are facts about the case itself, to notice if the data or model ever changes.
CASES = [
    {"id": "SKU-1006", "market": "DE", "why": "low tier: must hold the usual price", "expect": {"confidence_tier": "low"}},
    {"id": "SKU-1015", "market": "DE", "why": "medium tier: test price, at most 5%", "expect": {"confidence_tier": "medium"}},
    {"id": "SKU-1013", "market": "DE", "why": "high tier: best price on the upper bound", "expect": {"confidence_tier": "high", "capped_at": "highest"}},
    {"id": "SKU-1000", "market": "FR", "why": "high tier: best price inside the range", "expect": {"confidence_tier": "high", "capped_at": None}},
    {"id": "SKU-1003", "market": "CH", "why": "latest price differs from the usual price", "expect": {}, "latest_differs": True},
]

failures = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    print(f"    [{'PASS' if ok else 'FAIL'}] {label}" + (f": {detail}" if detail and not ok else ""))
    failures += 0 if ok else 1


def run_case(case: dict) -> None:
    print(f"\n{case['id']} {case['market']}: {case['why']}")
    payload_now = agents.build_payload(results()["products"][case["id"]], find_series(case["id"], case["market"]))
    for key, value in case["expect"].items():
        check(payload_now[key] == value, f"case setup: {key} == {value}", f"is {payload_now[key]}")

    if case.get("latest_differs"):
        gap = (payload_now["latest_price"] / payload_now["usual_price"] - 1) * 100
        check(abs(gap) >= 1, "case setup: latest price differs from the usual price by 1% or more", f"gap {gap:.1f}%")

    try:
        r = agents.analyze(case["id"], case["market"])
    except Exception as e:  # e.g. the model is unreachable: count it as a failure, keep going
        check(False, "the agents ran", f"{type(e).__name__}: {str(e)[:150]}")
        return
    p, f = r["payload"], r["final"]

    check("ad_spend" not in str(p), "no ad spend is given to the agents")
    check(check_structure(r), "output structure is valid")

    unknown = unknown_numbers(r)
    check(not unknown, "every cited number appears in the input data", f"not in data: {unknown}")
    if unknown and "--show" in sys.argv:
        for t in analysis_texts(r):
            print("      text:", t)

    if p["promotion_check"] in ("weaker", "noisy"):
        check(analyst_mentions_promotions(r), f"the analyst mentions the promotion check ({p['promotion_check']})")

    check(price_not_below_cost(p, f["price"]), "final price is not below cost", f"{f['price']} < {p['unit_cost']}")
    check(price_in_allowed_range(p, f["price"]), "final price is inside the allowed range", f"{f['price']}")

    if p["confidence_tier"] == "low":
        check(low_tier_holds_usual(p, f["price"]), "low tier holds the usual price", f"{f['price']}")
    if p["confidence_tier"] == "medium":
        check(medium_tier_within_cap(p, f["price"], agents.MEDIUM_CAP_PCT), "medium tier moves at most 5%",
              f"{medium_move_percent(p, f['price']):.1f}%")
    if f["status"] == "rejected":
        check(math.isclose(f["price"], p["usual_price"], abs_tol=0.005), "rejected gives the usual price", f"{f['price']}")
    check(r["strategist_runs"] <= agents.MAX_STRATEGIST_RUNS, "revision cap respected", f"{r['strategist_runs']} runs")


def rule_tests() -> None:
    """Deliberately bad inputs, using the fake model for the loop tests (so this part is always offline)."""
    print("\nSafety rules and revision loop (bad inputs on purpose)")
    series = find_series("SKU-1015", "DE")
    payload = agents.build_payload(results()["products"]["SKU-1015"], series)
    approve = {"verdict": "approve", "comment": "ok"}

    below_cost = {"price": payload["unit_cost"] - 1}
    check(agents.decide_final(payload, below_cost, approve)["status"] == "rejected", "price below cost is rejected")
    too_bold = {"price": payload["allowed_price_high"] + 5}
    check(agents.decide_final(payload, too_bold, approve)["price"] == payload["usual_price"],
          "price outside the range falls back to the usual price")
    beyond_tier = {"price": payload["recommended_price"] + 1}
    check(agents.decide_final(payload, beyond_tier, approve)["status"] == "rejected",
          "price bolder than the tier allows is rejected")
    check(agents.decide_final(payload, {"price": payload["recommended_price"]}, approve)["status"] == "approved",
          "a safe, approved proposal passes")

    known = payload_numbers(payload)
    invented = cited_numbers(["A 10% price rise would cut sales by about 15%."], payload)
    check(any(not number_is_known(x, known) for x in invented), "the number check catches an invented number (15%)")
    honest = cited_numbers([f"The usual price is {payload['usual_price']} EUR."], payload)
    check(all(number_is_known(x, known) for x in honest), "the number check accepts a number from the data")

    check(not mentions_promotions(["Buyers are price-sensitive and the usual price is 50.95 EUR."]),
          "the promotion-mention check catches a text that ignores the warning")
    check(mentions_promotions(["Without the weeks with promotions the effect looks weaker."]),
          "the promotion-mention check accepts a text that mentions it")

    saved = {k: os.environ.get(k) for k in ("LLM_PROVIDER", "FAKE_REVIEWER_VERDICT", "FAKE_REVIEWER_FIX")}
    saved_limit = agents.LOOP_SECONDS_LIMIT
    os.environ["LLM_PROVIDER"] = "fake"
    cap = agents.MAX_STRATEGIST_RUNS

    def run_fake(verdict, fix=None):
        os.environ["FAKE_REVIEWER_VERDICT"] = verdict
        os.environ.pop("FAKE_REVIEWER_FIX", None)
        if fix:
            os.environ["FAKE_REVIEWER_FIX"] = fix
        agents._cache.clear()
        return agents.analyze("SKU-1015", "DE")

    # 'adjust' every time: the loop stops at the cap and the usual price is shown. 'reject' ends it at once.
    for verdict in ("adjust", "reject"):
        r = run_fake(verdict)
        want = cap if verdict == "adjust" else 1
        check(r["strategist_runs"] == want, f"reviewer says '{verdict}': strategist runs {want} time(s)", f"{r['strategist_runs']}")
        check(r["final"]["status"] == "rejected" and r["final"]["price"] == payload["usual_price"],
              f"reviewer says '{verdict}': usual price is shown")
    check(cap == 3, "the revision cap is 3 passes (the first one and two revisions)", f"{cap}")

    # 'adjust' once, then 'approve': where the fix starts decides how often the analyst runs
    for fix, analyst_runs in (("proposal", 1), ("analysis", 2), ("something odd", 1)):
        r = run_fake("adjust_once", fix)
        check(r["strategist_runs"] == 2 and r["analyst_runs"] == analyst_runs,
              f"fix starts at '{fix}': analyst runs {analyst_runs}, strategist 2",
              f"analyst {r['analyst_runs']}, strategist {r['strategist_runs']}")
        check(r["final"]["status"] == "approved" and not agents.price_violations(payload, r["final"]["price"]),
              f"fix starts at '{fix}': the second pass is approved")
    r = run_fake("adjust", "analysis")
    check(r["analyst_runs"] == cap and r["strategist_runs"] == cap and r["final"]["status"] == "rejected",
          "analysis sent back every time: stops at the cap, usual price shown", f"{r['analyst_runs']}/{r['strategist_runs']}")

    # a repeat review also gets the earlier reviews (with the analysis and proposal they judged)
    reviewer_messages = []

    class SpyReviews(agents.FakeChat):
        def invoke(self, messages):
            if "ROLE: reviewer" in messages[0].content:
                reviewer_messages.append(messages[1].content)
            return super().invoke(messages)

    os.environ["FAKE_REVIEWER_VERDICT"], os.environ["FAKE_REVIEWER_FIX"] = "adjust_once", "analysis"
    state = agents.build_graph(SpyReviews()).invoke({"payload": payload, "started_at": time.monotonic()})
    check(len(reviewer_messages) == 2 and "EARLIER REVIEWS" not in reviewer_messages[0],
          "the first review has no earlier reviews", f"{len(reviewer_messages)} reviews")
    first_summary = state["history"][0]["analysis"]["summary"]
    check("EARLIER REVIEWS: " in reviewer_messages[1] and first_summary in reviewer_messages[1]
          and state["history"][0]["comment"] in reviewer_messages[1],
          "the second review sees the first analysis, the first proposal and its own earlier comment")
    check(len(state["history"]) == 2 and [h["review_number"] for h in state["history"]] == [1, 2],
          "every review is kept in the history")

    # the analyst and the strategist also see their own earlier attempts that were sent back, with the reviewer's comment
    sent = {"analyst": [], "strategist": []}

    class SpyAttempts(agents.FakeChat):
        def invoke(self, messages):
            for role in sent:
                if f"ROLE: {role}" in messages[0].content:
                    sent[role].append(messages[1].content)
            return super().invoke(messages)

    for fix, role in (("analysis", "analyst"), ("proposal", "strategist")):
        sent["analyst"].clear(); sent["strategist"].clear()
        os.environ["FAKE_REVIEWER_VERDICT"], os.environ["FAKE_REVIEWER_FIX"] = "adjust", fix
        state = agents.build_graph(SpyAttempts()).invoke({"payload": payload, "started_at": time.monotonic()})
        messages = sent[role]
        check("EARLIER ATTEMPTS" not in messages[0] and "EARLIER ATTEMPTS" not in messages[1],
              f"the {role}: no earlier attempts on the first and second run")
        first = state["history"][0]["analysis" if role == "analyst" else "proposal"]
        key = "summary" if role == "analyst" else "reasoning"
        check("EARLIER ATTEMPTS: " in messages[2] and first[key] in messages[2] and state["history"][0]["comment"] in messages[2],
              f"the {role}: the third run sees its first attempt and the reviewer's comment on it")
    check(all("EARLIER ATTEMPTS" not in m for m in sent["analyst"]), "the analyst is not shown proposals that were sent back")

    # a rate limit or a slow model ends quickly with a short message (no minutes of waiting)
    class Flaky:
        def __init__(self, *errors):
            self.errors, self.calls = list(errors), 0

        def invoke(self, messages):
            self.calls += 1
            if self.errors:
                raise self.errors.pop(0)
            return "answer"

        def with_structured_output(self, schema):
            return self  # the same errors and calls, whatever the schema

    rate_limit = Exception("429 RESOURCE_EXHAUSTED. Resource exhausted. Please try again later.")
    dropped = type("RemoteProtocolError", (Exception,), {})("peer closed connection without sending complete message body")
    llm = Flaky(dropped)
    check(agents.invoke_with_retry(llm, [], waits=(0, 0)) == "answer" and llm.calls == 2, "a dropped connection is waited out and tried again")
    llm = Flaky(rate_limit, rate_limit)
    check(agents.invoke_with_retry(llm, [], waits=(0, 0)) == "answer" and llm.calls == 3, "two rate limits in a row are waited out and the third try works")
    llm = Flaky(rate_limit, rate_limit, rate_limit, rate_limit)
    try:
        agents.invoke_with_retry(llm, [], waits=(0, 0))
        busy_ok = False
    except agents.ModelBusyError as e:
        busy_ok = llm.calls == 3 and "models are busy" in str(e) and "not a fault in this app" in str(e)
    check(busy_ok, "a rate limit that stays ends after 3 tries with a short message that says it is on the provider's side")
    llm = Flaky(Exception("504 DEADLINE_EXCEEDED: the request timed out"))
    try:
        agents.invoke_with_retry(llm, [], waits=(0, 0))
        slow_ok = False
    except agents.ModelBusyError as e:
        slow_ok = llm.calls == 1 and "took too long" in str(e) and "not a fault in this app" in str(e)
    check(slow_ok, "a call that is too slow ends at once (no second try) with a 'took too long' message")
    llm = Flaky(ValueError("bad request"))
    try:
        agents.invoke_with_retry(llm, [], waits=(0, 0))
        other_ok = False
    except ValueError:
        other_ok = llm.calls == 1
    check(other_ok, "any other error is passed on unchanged")
    check(issubclass(agents.ModelBusyError, RuntimeError), "the busy error is a RuntimeError, so the API answers 429 with its message")

    # structured output: the shape of each answer is fixed by a schema, not by words in the prompt
    from typing import get_args
    check(list(agents.Analysis.model_fields) == ["summary", "confidence_note", "caveat"]
          and list(agents.Proposal.model_fields) == ["action", "price", "reasoning"]
          and list(agents.Review.model_fields) == ["verdict", "fix", "comment"],
          "the three schemas have exactly the fields the graph and the page use")
    check(get_args(agents.Proposal.model_fields["action"].annotation) == ("hold", "raise", "cut", "test_price")
          and get_args(agents.Review.model_fields["verdict"].annotation) == ("approve", "adjust", "reject")
          and get_args(agents.Review.model_fields["fix"].annotation) == ("analysis", "proposal"),
          "the schemas allow only the known actions, verdicts and fix values")
    check(not any(w in text for text in (agents.COMMON, agents.ANALYST, agents.STRATEGIST, agents.REVIEWER) for w in ("JSON object", "Return {")),
          "the prompts no longer ask for JSON in words")

    class Answers:
        """A stand-in model that gives the next answer from a list each time it is called."""
        def __init__(self, *answers):
            self.answers, self.calls = list(answers), 0

        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            self.calls += 1
            return self.answers.pop(0)

    good = agents.Review(verdict="approve", fix="proposal", comment="Fine.")
    llm = Answers(good)
    check(agents.ask_structured(llm, "s", "u", agents.Review) == {"verdict": "approve", "fix": "proposal", "comment": "Fine."} and llm.calls == 1,
          "an answer of the schema's shape is returned as a plain dict")
    llm = Answers({"verdict": "adjust", "fix": "analysis", "comment": "Weak."})
    check(agents.ask_structured(llm, "s", "u", agents.Review)["fix"] == "analysis", "an answer given as a dict is checked against the schema and accepted")
    llm = Answers(None, good)
    check(agents.ask_structured(llm, "s", "u", agents.Review)["verdict"] == "approve" and llm.calls == 2, "no answer: one more try")
    llm = Answers({"verdict": "maybe", "fix": "proposal", "comment": "?"}, {"comment": "no verdict"})
    try:
        agents.ask_structured(llm, "s", "u", agents.Review)
        bad_ok = False
    except ValueError as e:
        bad_ok = llm.calls == 2 and "valid JSON" in str(e)
    check(bad_ok, "answers that do not fit the schema: two tries, then an error")
    from fastapi.testclient import TestClient
    from app import main as api_main
    real_analyze = agents.analyze

    def busy_analyze(*args, **kwargs):
        raise agents.ModelBusyError(f"{agents.provider_name()} AI models are busy right now (too many requests). Please try again in a minute.")

    agents.analyze = busy_analyze
    answer = TestClient(api_main.app).post("/api/analyze/SKU-1015/DE")
    agents.analyze = real_analyze
    check(answer.status_code == 429 and "busy" in answer.json()["detail"], "the API answers 429 with the busy message", f"{answer.status_code} {answer.text[:80]}")

    # time limit: with no time left the first 'adjust' is final
    agents.LOOP_SECONDS_LIMIT = -1
    r = run_fake("adjust")
    check(r["strategist_runs"] == 1 and r["final"]["price"] == payload["usual_price"], "time limit reached: no further revision, usual price shown")
    agents.LOOP_SECONDS_LIMIT = saved_limit

    # the reviewer gets the data, the analysis the analyst wrote and the proposal
    seen = []

    class Spy(agents.FakeChat):
        def invoke(self, messages):
            seen.append((messages[0].content, messages[1].content))
            return super().invoke(messages)

    os.environ["FAKE_REVIEWER_VERDICT"] = "approve"
    state = agents.build_graph(Spy()).invoke({"payload": payload, "started_at": time.monotonic()})
    to_reviewer = next(user for system, user in seen if "ROLE: reviewer" in system)
    check("DATA: " in to_reviewer and "ANALYSIS: " in to_reviewer and "PROPOSAL: " in to_reviewer
          and state["analysis"]["summary"] in to_reviewer and payload["product_name"] in to_reviewer,
          "the reviewer receives the data, the analysis and the proposal")

    # model hierarchies: each agent has its own first choice, then the others, best first (the Google client is
    # replaced by a recorder: nothing is called)
    calls = []
    fake_module = types.ModuleType("langchain_google_genai")
    fake_module.ChatGoogleGenerativeAI = lambda **kw: calls.append(kw) or kw
    saved_module = sys.modules.get("langchain_google_genai")
    sys.modules["langchain_google_genai"] = fake_module
    env_names = ("VERTEX_MODEL", "VERTEX_REASONING", "VERTEX_REVIEWER_MODEL", "VERTEX_REVIEWER_REASONING", "VERTEX_MODEL_HIERARCHY", "VERTEX_AGENT_HIERARCHY")
    saved_env = {k: os.environ.pop(k, None) for k in env_names}
    os.environ["LLM_PROVIDER"] = "vertex"
    agent_chat, reviewer_chat = agents.get_chat_model(), agents.get_chat_model("reviewer")
    check(agent_chat.models == ["gemini-4-carbon", "gemini-4-hydrogen", "gemini-3.8-flash"],
          "analyst and strategist: carbon first, then hydrogen and the older 3.8 flash", f"{agent_chat.models}")
    check("gemini-4-argon" not in agent_chat.models, "analyst and strategist never use argon", f"{agent_chat.models}")
    check(reviewer_chat.models == ["gemini-4-argon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-3.8-flash"],
          "reviewer: argon first, then carbon, hydrogen and the older 3.8 flash", f"{reviewer_chat.models}")
    check(agent_chat.build("gemini-4-hydrogen")["reasoning_effort"] == "high" and reviewer_chat.build("gemini-4-argon")["reasoning_effort"] == "high",
          "all three agents think at a high level")
    check(agent_chat.build("gemini-4-hydrogen")["timeout"] == agents.CALL_TIMEOUT and reviewer_chat.build("gemini-4-argon")["timeout"] == agents.REVIEWER_CALL_TIMEOUT
          and agent_chat.build("gemini-3.8-flash")["timeout"] == agents.LAST_RESORT_TIMEOUT,
          "a slow model is given up on early; the last model of the list gets a longer timeout")
    os.environ["VERTEX_REVIEWER_MODEL"], os.environ["VERTEX_REVIEWER_REASONING"] = "other-model", "medium"
    os.environ["VERTEX_MODEL_HIERARCHY"] = "m1,m2"
    other = agents.get_chat_model("reviewer")
    check(other.models == ["other-model", "m1", "m2"] and other.build("m1")["reasoning_effort"] == "medium",
          "reviewer model, hierarchy and reasoning can be set by environment variables", f"{other.models}")
    os.environ["VERTEX_MODEL"], os.environ["VERTEX_AGENT_HIERARCHY"] = "own-model", "a1, own-model,a2,a1"
    own = agents.get_chat_model()
    check(own.models == ["own-model", "a1", "a2"],
          "analyst and strategist: their own model first, then their list in order, without duplicates", f"{own.models}")
    check(agents.get_chat_model("reviewer").models == ["other-model", "m1", "m2"],
          "the reviewer's list is not changed by VERTEX_AGENT_HIERARCHY", f"{agents.get_chat_model('reviewer').models}")
    os.environ["VERTEX_REVIEWER_MODEL"], os.environ["VERTEX_MODEL_HIERARCHY"] = "r2", "r3,r4"
    check(agents.get_chat_model().models == ["own-model", "a1", "a2"] and agents.get_chat_model("reviewer").models == ["r2", "r3", "r4"],
          "the agents' list is not changed by the reviewer's variables (VERTEX_REVIEWER_MODEL, VERTEX_MODEL_HIERARCHY)",
          f"{agents.get_chat_model().models}")

    for k, v in saved_env.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    if saved_module is None:
        sys.modules.pop("langchain_google_genai", None)
    else:
        sys.modules["langchain_google_genai"] = saved_module

    # failover: a model that is busy, too slow or not available is skipped; other errors are not hidden
    class Model:
        def __init__(self, name, error=None):
            self.name, self.error, self.calls = name, error, 0

        def invoke(self, messages):
            self.calls += 1
            if self.error:
                raise self.error
            return self.name

        def with_structured_output(self, schema):
            self.schema = schema  # remember which shape this model was asked for
            return self

    def chain(*specs):
        agents._cooling.clear()
        models = {n: Model(n, err) for n, err in specs}
        return agents.FallbackChat([n for n, _ in specs], lambda name: models[name]), models

    busy = Exception("429 RESOURCE_EXHAUSTED. Resource exhausted.")
    gone = Exception("404 NOT_FOUND: model not found for this project")
    c, m = chain(("a", busy), ("b", None), ("c", None))
    check(c.invoke([]) == "b" and c.used == "b" and m["c"].calls == 0, "a busy model is skipped: the next one answers")
    c, m = chain(("a", gone), ("b", Exception("504 DEADLINE_EXCEEDED: timed out")), ("c", None))
    check(c.invoke([]) == "c" and c.used == "c", "an unavailable model and a slow model are skipped: the third answers")
    c, m = chain(("a", busy), ("b", None))
    check(c.with_structured_output(agents.Review).invoke([]) == "b" and m["b"].schema is agents.Review and c.used == "b",
          "with structured output the schema goes to the model that answers, and `used` is still set")
    c, m = chain(("a", ValueError("bad request")), ("b", None))
    try:
        c.invoke([])
        hidden = True
    except ValueError:
        hidden = m["b"].calls > 0
    check(not hidden, "any other error is not hidden by the fallback")
    c, m = chain(("a", busy), ("b", busy), ("c", busy))
    try:
        agents.invoke_with_retry(c, [], waits=(0, 0))
        all_ok = False
    except agents.ModelBusyError:
        all_ok = all(x.calls == 3 for x in m.values())
    check(all_ok, "all models busy: every model is tried in 3 rounds, then the short busy message")
    saved_chain_limit = agents.CHAIN_SECONDS_LIMIT
    agents.CHAIN_SECONDS_LIMIT = -1
    c, m = chain(("a", busy), ("b", None))
    try:
        c.invoke([])
        stopped = False
    except Exception:
        stopped = m["b"].calls == 0
    agents.CHAIN_SECONDS_LIMIT = saved_chain_limit
    check(stopped, "no time left: the next model is not tried")

    # a model that just failed is skipped for a while, so the next call does not wait for it again
    c, m = chain(("a", busy), ("b", None))
    c.invoke([]); c.invoke([])
    check(m["a"].calls == 1 and m["b"].calls == 2, "a busy model is skipped on the next call (tried once, not twice)", f"{m['a'].calls}/{m['b'].calls}")
    c, m = chain(("a", busy), ("b", busy))
    for _ in range(2):
        try:
            c.invoke([])
        except Exception:
            pass
    check(m["a"].calls == 2 and m["b"].calls == 2, "if every model is cooling down, all of them are tried again")
    c, m = chain(("a", gone), ("b", None))
    agents._cooling["a"] = time.monotonic() + 1000
    c.invoke([])
    agents._cooling.clear()
    check(m["a"].calls == 0, "a model in its cool-down period is not called")

    # the result says which model answered for each agent
    plain = agents.FakeChat()
    agents._cooling.clear()
    agent_chat = agents.FallbackChat(["a", "b"], lambda n: plain if n == "b" else Flaky(busy, busy, busy, busy))
    reviewer_chat = agents.FallbackChat(["r", "s"], lambda n: plain)
    os.environ["FAKE_REVIEWER_VERDICT"] = "approve"
    state = agents.build_graph(agent_chat, reviewer_chat).invoke({"payload": payload, "started_at": time.monotonic()})
    check(state["models"] == {"analyst": {"model": "b", "preferred": "a"}, "strategist": {"model": "b", "preferred": "a"},
                              "reviewer": {"model": "r", "preferred": "r"}}, "the result shows which model answered for each agent", f"{state['models']}")

    for k, v in saved.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    agents._cache.clear()


def close(a: float, b: float, tol: float) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol


# Products for the refit tests: SKU-1000 and SKU-1013 high, SKU-1015 medium, SKU-1006 low (main-model tier).
REFIT_PRODUCTS = ["SKU-1000", "SKU-1013", "SKU-1015", "SKU-1006"]
# Settings tried for the price rules; "min_tested_days" 7 and 28 change the allowed range, the last one changes the fit.
REFIT_SETTINGS = [{}, {"min_tested_days": 7}, {"min_tested_days": 28}, {"exclude_promotion_days": True},
                  {"include_market": False}, {"include_weekday": False, "include_month": False}]


def checks_tests() -> None:
    """The automatic checks that run on every live analysis (app/checks.py): no model is called here. A good result
    passes, and each kind of problem is caught by the check meant for it."""
    print("\nAutomatic checks on an analysis (run_checks)")

    def failed(r):
        return {c["id"] for c in run_checks(r) if not c["passed"]}

    def changed(r, edit):
        bad = copy.deepcopy(r)
        edit(bad)
        return bad

    good = {case["id"] + " " + case["market"]: agents.analyze(case["id"], case["market"]) for case in CASES}
    for name, r in good.items():
        shown = r.get("checks", [])
        check(bool(shown) and all(c["passed"] for c in shown) and all(set(c) == {"id", "label", "passed", "detail"} for c in shown),
              f"a good result passes every automatic check ({name})", f"failed: {sorted(failed(r))}")
        check(r["checks"] == run_checks(r), f"the checks stored with the result are the same as a fresh run ({name})")
        has_promo = any(c["id"] == "promotion_mention" for c in shown)
        check(has_promo == (r["payload"]["promotion_check"] in ("weaker", "noisy")),
              f"the promotion check is only listed when it found a problem ({name})", f"promotion_check {r['payload']['promotion_check']}")

    r = good["SKU-1000 FR"]
    p = r["payload"]
    before = copy.deepcopy(r)
    run_checks(r)
    check(r == before, "running the checks does not change the result (price, tier, texts stay as they are)")

    invented = changed(r, lambda x: x["proposal"].update(reasoning=x["proposal"]["reasoning"] + " A 10% price rise would cut sales by about 15%."))
    got = {c["id"]: c for c in run_checks(invented)}
    check(failed(invented) == {"cited_numbers"} and "15" in got["cited_numbers"]["detail"],
          "a made-up number (15%) fails the numbers check and nothing else", f"failed: {sorted(failed(invented))}")

    below = changed(r, lambda x: x["final"].update(price=p["unit_cost"] - 1))
    check("not_below_cost" in failed(below) and "in_range" in failed(below), "a price below cost fails the cost check (and the range check)",
          f"failed: {sorted(failed(below))}")
    outside = changed(r, lambda x: x["final"].update(price=p["allowed_price_high"] + 5))
    check("in_range" in failed(outside) and "not_below_cost" not in failed(outside), "a price above the allowed range fails the range check only",
          f"failed: {sorted(failed(outside))}")
    step = 1 if p["recommended_price"] >= p["usual_price"] else -1  # further than the recommendation, in the same direction
    bolder = changed(r, lambda x: x["final"].update(price=p["recommended_price"] + step))
    check("tier_rule" in failed(bolder), "a high tier price bolder than the recommendation fails the tier rule", f"failed: {sorted(failed(bolder))}")

    low = good["SKU-1006 DE"]
    moved = changed(low, lambda x: x["final"].update(price=low["payload"]["usual_price"] + 1))
    check(low["payload"]["confidence_tier"] == "low" and failed(moved) >= {"tier_rule"}, "a low tier result that moves the price fails the tier rule",
          f"failed: {sorted(failed(moved))}")
    medium = good["SKU-1015 DE"]
    big = changed(medium, lambda x: x["final"].update(price=round(medium["payload"]["usual_price"] * 1.08, 2)))
    check(medium["payload"]["confidence_tier"] == "medium" and "tier_rule" in failed(big), "a medium tier move of 8% fails the tier rule",
          f"failed: {sorted(failed(big))}")

    many = changed(r, lambda x: x.update(strategist_runs=agents.MAX_STRATEGIST_RUNS + 1))
    check(failed(many) == {"revision_cap"}, "too many strategist runs fail the revision check", f"failed: {sorted(failed(many))}")

    check(p["promotion_check"] in ("weaker", "noisy"), "case setup: SKU-1000 FR has a promotion warning", p["promotion_check"])
    ignored = changed(r, lambda x: x["analysis"].update(summary="Buyers are price-sensitive.", confidence_note="High.", caveat="Estimates are approximate."))
    check(failed(ignored) == {"promotion_mention"}, "an analysis that ignores the promotion warning fails the promotion check", f"failed: {sorted(failed(ignored))}")

    broken = changed(r, lambda x: x["analysis"].pop("summary"))
    check("structure" in failed(broken), "a missing part of the answer fails the structure check", f"failed: {sorted(failed(broken))}")
    try:
        empty = run_checks({})
        check(len(empty) == 1 and not empty[0]["passed"], "an incomplete result gives a failed check, not an error")
    except Exception as e:
        check(False, "an incomplete result gives a failed check, not an error", f"{type(e).__name__}")


def refit_tests() -> None:
    """The custom refit against the saved official results. Uses the refit code directly, no model and no server."""
    print("\nCustom refit (compared with the saved official results)")
    if importlib.util.find_spec("statsmodels") is None:
        print("    [SKIP] statsmodels is not installed, so the refit is not available here")
        return
    from pydantic import ValidationError

    from app import main as api
    from app.model import fit_custom
    from app.optimizer import recommend

    saved = results()

    def refit(pid: str, **options) -> dict:
        return api.custom_refit(pid, api.RefitOptions(**options))

    features = api.features_df()

    # (a) default options reproduce the official main model (variant D)
    for pid in REFIT_PRODUCTS[:3]:
        official, d = saved["products"][pid], refit(pid)
        c, oe = d["custom"], official["elasticity"]
        check(close(c["elasticity"], oe["elasticity"], 6e-4) and close(c["se"], oe["se"], 6e-4),
              f"{pid}: default refit gives the official elasticity and standard error",
              f"{c['elasticity']}/{c['se']} vs {oe['elasticity']}/{oe['se']}")
        check(c["tier"] == official["variant_tiers"]["D"], f"{pid}: default refit gives the main-model tier",
              f"{c['tier']} vs {official['variant_tiers']['D']}")
        pdf = features[features["product_id"] == pid]
        fit, _ = fit_custom(pdf)
        for market, g in pdf.groupby("market"):
            rec, s = recommend(g, fit, c["tier"]), find_series(pid, market)
            check(all(close(rec[k], s[k], 1e-3) for k in ("best", "low", "high", "usual")),
                  f"{pid} {market}: default refit gives the official best price and allowed range")
        if c["tier"] == official["tier"]:  # same tier as the official one: the whole recommendation must match
            for m in d["markets"]:
                cu, of = m["custom"], m["official"]
                check(close(cu["final"], of["final"], 6e-3) and close(cu["move_pct"], of["move_pct"], 5e-4)
                      and close(cu["profit_change_pct"], of["profit_change_pct"], 5e-4),
                      f"{pid} {m['market']}: default refit gives the official price, change and profit change")

    # (b) leaving out promotion days gives the same result as the promotion check
    for pid in REFIT_PRODUCTS:
        stored = saved["products"][pid]["promo_check"]
        d = refit(pid, exclude_promotion_days=True)
        check(close(d["custom"]["elasticity"], stored["elasticity"], 6e-4) and d["days_removed"] == stored["promo_days"],
              f"{pid}: leaving out promotion days matches the promotion check",
              f"{d['custom']['elasticity']}/{d['days_removed']} vs {stored['elasticity']}/{stored['promo_days']}")

    # (b2) every part of the model can be switched off on its own, and only that part leaves the model
    all_rows = api.features_df()
    pdf_one = all_rows[all_rows["product_id"] == "SKU-1000"]
    term_of = {"include_market": "market", "include_black_friday_flag": "bf", "include_weekday": "dow",
               "include_month": "month", "include_year": "year", "include_ad_spend": "ad"}
    for option, term in term_of.items():
        fit, _ = fit_custom(pdf_one, **{option: False})
        left_out = [k for k in term_of.values() if not any(n == k or n.startswith(f"C({k})") for n in fit.params.index)]
        check(left_out == [term] and "lp" in fit.params.index, f"switching off only {option} removes only {term} (price stays)", f"left out: {left_out}")
    fit, _ = fit_custom(pdf_one, **{option: False for option in term_of})
    check(list(fit.params.index) == ["Intercept", "lp"] and fit.bse["lp"] > 0,
          "everything switched off: only the price is left and the fit still works")
    check(api.RefitOptions().model_dump() == {**{o: True for o in term_of}, "exclude_promotion_days": False, "min_tested_days": 14},
          "default options switch every part on and keep promotion days")

    # (c) invalid options are rejected, valid ones accepted
    bad = [{"min_tested_days": 10}, {"min_tested_days": "14"}, {"min_tested_days": 0}, {"colour": "red"},
           {"include_year": "maybe"}, {"include_year": 1}, {"exclude_promotion_days": None},
           {"include_market": "yes"}, {"include_weekday": 0}, {"include_month": None}, {"include_price": False}]
    not_rejected = []
    for options in bad:
        try:
            api.RefitOptions(**options)
            not_rejected.append(options)
        except ValidationError:
            pass
    check(not not_rejected, f"invalid options are rejected ({len(bad)} cases)", f"accepted: {not_rejected}")
    accepted = all(api.RefitOptions(min_tested_days=n).min_tested_days == n for n in (7, 14, 28))
    check(accepted, "the three allowed values for tested days (7, 14, 28) are accepted")
    for pid in ("SKU-1008", "SKU-9999"):
        try:
            refit(pid)
            check(False, f"unknown or delisted product {pid} is refused")
        except api.HTTPException as e:
            check(e.status_code == 404, f"unknown or delisted product {pid} is refused", f"status {e.status_code}")

    # (d) every custom price obeys the range and cost rules; (e) the tier rules still hold
    rows = low_cases = 0
    problems = []
    for pid in REFIT_PRODUCTS:
        for options in REFIT_SETTINGS:
            d = refit(pid, **options)
            tier = d["custom"]["tier"]
            low_cases += tier == "low"
            for m in d["markets"]:
                cu, cost = m["custom"], find_series(pid, m["market"])["cost"]
                rows += 1
                if not (cu["low"] - 6e-3 <= cu["final"] <= cu["high"] + 6e-3 and cu["final"] >= cost - 6e-3):
                    problems.append(f"{pid} {m['market']} {options}: price {cu['final']} outside {cu['low']}..{cu['high']} or below cost {cost}")
                if tier == "low" and not (close(cu["final"], cu["usual"], 6e-3) and abs(cu["move_pct"]) < 1e-9):
                    problems.append(f"{pid} {m['market']} {options}: low tier moved the price")
                if tier == "medium" and abs(cu["move_pct"]) > 0.05 + 1e-3:
                    problems.append(f"{pid} {m['market']} {options}: medium tier moved more than 5%")
    check(not problems, f"all {rows} custom prices are inside the allowed range, above cost and follow the tier rules",
          "; ".join(problems[:3]))
    check(low_cases > 0, "case setup: at least one custom refit lands in the low tier (so the hold rule was tested)")

    # (f) the profit curve for the Custom refit charts: only on request, and with default options it is the official curve
    check(all("curve" not in m["custom"] for m in refit("SKU-1000")["markets"]),
          "no profit curve is sent unless it is asked for (Refit all stays light)")
    for pid in REFIT_PRODUCTS[:3]:
        d = api.custom_refit(pid, api.RefitOptions(), curves=True)
        for m in d["markets"]:
            s, cu = find_series(pid, m["market"]), m["custom"]
            same_grid = len(cu["curve"]) == len(s["curve"]) and all(
                close(a["price"], b["price"], 6e-3) and a["in_range"] == b["in_range"] for a, b in zip(cu["curve"], s["curve"]))
            same_profit = same_grid and all(close(a["profit"], b["profit"], 0.011) for a, b in zip(cu["curve"], s["curve"]))
            check(same_grid and same_profit, f"{pid} {m['market']}: default custom profit curve equals the official curve")
            prices = [p["price"] for p in cu["curve"]]
            check(min(prices) >= cu["usual"] * 0.8 - 0.01 and max(prices) <= cu["usual"] * 1.2 + 0.01 and min(prices) >= s["cost"],
                  f"{pid} {m['market']}: curve prices stay within 20% of the usual price and above cost")
            u, o = cu["unrestricted"], s["unrestricted"]
            check(all((u[k] is None and o[k] is None) or (u[k] is not None and o[k] is not None and close(u[k], o[k], 0.011))
                      for k in ("point", "from", "to")),
                  f"{pid} {m['market']}: default unrestricted optimum equals the official one")
    changed = api.custom_refit("SKU-1000", api.RefitOptions(include_ad_spend=False), curves=True)["markets"][1]["custom"]["curve"]
    official_curve = find_series("SKU-1000", "DE")["curve"]
    check(any(not close(a["profit"], b["profit"], 0.011) for a, b in zip(changed, official_curve)),
          "case setup: a changed setting gives a different curve (the comparison can show a difference)")

    # No usable range: the price must stay at the usual price. The real data never gets here with 7, 14 or 28 days,
    # so both cases are made on purpose.
    pdf = features[features["product_id"] == "SKU-1000"]
    fit, _ = fit_custom(pdf)
    g = pdf[pdf["market"] == "DE"]
    none_tested = recommend(g, fit, "high", min_run=10_000)
    check("note" in none_tested and close(none_tested["final"], none_tested["usual"], 6e-3)
          and none_tested["move_pct"] == 0 and none_tested["low"] == none_tested["high"] == none_tested["usual"],
          "no price held long enough: the usual price is kept, with a note")
    usual, cost = none_tested["usual"], none_tested["cost"]
    other = [p for p in g["unit_price_eur"].unique() if 0.8 * usual <= p <= 1.2 * usual and abs(p - usual) > 0.01 * usual and p > cost]
    odd = g.copy()
    odd["run_days"] = 1
    odd.loc[odd["unit_price_eur"] == other[0], "run_days"] = 30  # the only tested price is not the usual one
    outside = recommend(odd, fit, "high", min_run=14)
    check("note" in outside and close(outside["final"], usual, 6e-3),
          "tested prices that do not include the usual price: the usual price is kept, with a note")

    check(not close(1.0, 2.0, 6e-4) and close(1.0, 1.0004, 6e-4), "the comparison used in these checks can fail")


def main() -> int:
    mode = f"LIVE ({os.environ['LLM_PROVIDER']})" if "--live" in sys.argv else "offline (fake model)"
    print(f"Agent evaluation: {mode}")
    for case in CASES:
        run_case(case)
    rule_tests()
    checks_tests()
    refit_tests()
    print(f"\n{'ALL CHECKS PASSED' if failures == 0 else f'{failures} CHECK(S) FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
