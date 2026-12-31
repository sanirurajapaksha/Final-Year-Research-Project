from argus.contracts import DiagnosisResult, GateDecision, SafetyVerdict, SemanticContext
from argus.diagnosis.core.config import DiagnosisConfig, preset
from argus.diagnosis.core.readonly import is_read_only
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor
from argus.diagnosis.service import _sent_anyway, blocked_verdicts, diagnose, diagnose_report

# scenario_01 in M1 F2 form: frontend calls cart, and cart is the failing service.
CONTEXT = SemanticContext(
    services=["frontend", "cart"],
    dependencies=[("frontend", "cart")],
    failing_services=["cart"],
    entry_point="frontend",
)
CART_DEPLOYMENT = "kubectl get deployment cart -n default -o json"
CART_SUPPORTED = {"H1": "strong-support", "H2": "strong-refute", "H3": "strong-refute"}
CART_LOG = "cart: log_error (failed to connect to redis: CART_ADDR environment variable not set)"


def test_diagnose_returns_a_diagnosis_result():
    assert isinstance(diagnose(SemanticContext()), DiagnosisResult)


def test_top_hypothesis_is_cart_missing_address():
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    result = diagnose(CONTEXT, llm=llm, reads=reads)
    top = result.hypotheses[0]
    assert top.root_cause.startswith("cart [app-config]")
    assert top.probability >= 0.80
    assert top.evidence[0].startswith("Report (template): Root cause: cart [app-config]")
    assert top.evidence[1:] == [f"E1 (ok): {CART_DEPLOYMENT} -> env: CART_ADDR missing"]


def test_hypotheses_are_ranked_best_first():
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    probabilities = [h.probability for h in diagnose(CONTEXT, llm=llm, reads=reads).hypotheses]
    assert probabilities == sorted(probabilities, reverse=True)


def test_read_action_checks_the_top_hypothesis():
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    reads_proposed = [a for a in diagnose(CONTEXT, llm=llm, reads=reads).actions if not a.is_write]
    assert [a.command for a in reads_proposed] == [CART_DEPLOYMENT]
    assert reads_proposed[0].target_namespace == "default"
    assert is_read_only(reads_proposed[0].command)


def test_top_hypothesis_gets_a_write_action_for_m3():
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    writes = [a for a in diagnose(context, llm=llm, reads=reads).actions if a.is_write]
    assert len(writes) == 1
    assert writes[0].command.startswith("kubectl patch deployment cart -n default -p ")
    assert "CART_ADDR" in writes[0].command


def test_no_llm_no_cluster_still_ranks_cart_first():
    result = diagnose(CONTEXT)
    assert result.hypotheses[0].root_cause.startswith("cart")
    for hypothesis in result.hypotheses:
        for line in hypothesis.evidence:
            assert "unavailable" in line or line.startswith(("No write:", "Report (template): Unconfirmed"))


def test_no_write_when_no_read_confirmed_the_top_hypothesis():
    # M4's default run_once(batch): no reads at all, so the loop ends unsure. Its patch must not
    # reach M3, which could approve a config change M2 never confirmed.
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    report = diagnose_report(context)
    assert report["low_confidence"]
    actions = diagnose(context).actions
    assert [a for a in actions if a.is_write] == []
    assert [a.command for a in actions] == [CART_DEPLOYMENT]  # the read that would confirm it stays
    reason = diagnose(context).hypotheses[0].evidence[-1]
    assert reason.startswith("No write: the reads did not confirm this hypothesis")
    assert report["stop_reason"] in reason


def test_no_write_when_every_read_refutes():
    # Every read refutes its hypothesis: M2 drafts new ones, runs out and ends unsure, so no fix.
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    refuted = {"H1": "strong-refute", "H2": "strong-refute", "H3": "strong-refute"}
    llm = FakeLLM({"score": [{"verdicts": refuted}] * 10})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "a healthy deployment"})
    report = diagnose_report(context, llm=llm, reads=reads)
    assert report["stop_reason"] != "confident"
    assert [a for a in diagnose(context, llm=llm, reads=reads).actions if a.is_write] == []


def test_empty_context_gives_no_hypotheses_and_no_actions():
    result = diagnose(SemanticContext(notes="no anomalies"))
    assert result.hypotheses == []
    assert result.actions == []


def test_blocked_command_is_never_proposed_again():
    blocked = SafetyVerdict(command=CART_DEPLOYMENT, decision=GateDecision.BLOCK, reason="test block")
    result = diagnose(CONTEXT, feedback=[blocked])
    assert CART_DEPLOYMENT not in [a.command for a in result.actions]


def test_only_block_verdicts_count_as_blocked():
    approved = SafetyVerdict(
        command="kubectl get pods -n default", decision=GateDecision.APPROVE, reason="ok"
    )
    blocked = SafetyVerdict(command=CART_DEPLOYMENT, decision=GateDecision.BLOCK, reason="test block")
    assert blocked_verdicts([approved, blocked]) == {CART_DEPLOYMENT: blocked}
    assert blocked_verdicts(None) == {}


def test_blocked_fix_is_dropped_with_m3s_reason():
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}] * 2})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    fix = next(a for a in diagnose(context, llm=llm, reads=reads).actions if a.is_write)
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}] * 2})  # a fresh copy: answers are used up
    verdict = SafetyVerdict(
        command=fix.command,
        decision=GateDecision.BLOCK,
        reason="min_available violated",
        counterexample={"cart.available": 0},
    )
    result = diagnose(context, feedback=[verdict], llm=llm, reads=reads)
    assert [a for a in result.actions if a.is_write] == []
    reason = result.hypotheses[0].evidence[-1]
    assert reason.startswith("M3 blocked the fix")
    assert "min_available violated" in reason and '"cart.available": 0' in reason
    assert "proposes no write" in reason


def test_report_matches_the_diagnosis():
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    report = diagnose_report(CONTEXT, llm=llm, reads=reads)
    assert report["stop_reason"] == "confident"
    assert report["hypotheses"][0]["id"] == "H1"
    assert report["reads"][0]["command"] == CART_DEPLOYMENT
    assert [r["event"] for r in report["belief_rounds"]] == ["init", "update"]
    assert report["diagnosis"]["hypotheses"][0]["root_cause"].startswith("cart [app-config]")


def test_a5_hop_preset_reaches_the_adapter(m2_context):
    ctx, _ = m2_context("cart_addr")
    almanac = {c["service"]: c["weight"] for c in diagnose_report(ctx)["candidates"]}
    hop = {c["service"]: c["weight"] for c in diagnose_report(ctx, config=preset("A5-hop"))["candidates"]}

    assert almanac == {"cart": 1.5, "frontend": 1.0}
    assert hop == {"cart": 1.5, "frontend": 1.0, "redis": 1.0}  # redis named in cart's error


def _starting_odds(ctx, config):
    report = diagnose_report(ctx, config=config)
    labels = {h["id"]: h["component"] for h in report["hypotheses"]}
    first = report["belief_rounds"][0]["belief"]
    return {labels.get(h, h): round(p, 3) for h, p in first.items()}


def test_graph_prior_changes_the_starting_odds_once_a_round_spans_services(m2_context):
    ctx, _ = m2_context("chain4")
    odds = {
        name: _starting_odds(ctx, preset(name, per_component=1))
        for name in ("A4", "ach_rca", "A5-hop")  # off, almanac, hop
    }
    assert len({tuple(sorted(o.items())) for o in odds.values()}) == 3  # all three differ


def test_without_the_spread_one_service_holds_the_round_and_the_prior_cancels(m2_context):
    ctx, _ = m2_context("chain4")
    assert _starting_odds(ctx, preset("A4")) == _starting_odds(ctx, preset("ach_rca"))


TENTATIVE = DiagnosisConfig(tentative_fixes=True)


def test_tentative_fixes_are_off_unless_switched_on(monkeypatch):
    monkeypatch.delenv("ARGUS_M2_TENTATIVE_FIXES", raising=False)
    assert DiagnosisConfig().tentative_fixes is False
    monkeypatch.setenv("ARGUS_M2_TENTATIVE_FIXES", "1")
    assert DiagnosisConfig().tentative_fixes is True
    assert DiagnosisConfig(tentative_fixes=False).tentative_fixes is False  # an explicit choice wins


def test_an_unconfirmed_fix_goes_to_m3_labelled_tentative_when_switched_on():
    # No reads at all, so the loop ends unsure, as in the no-write test above.
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    report = diagnose_report(context, config=TENTATIVE)
    assert report["low_confidence"]
    writes = [a for a in diagnose(context, config=TENTATIVE).actions if a.is_write]
    assert len(writes) == 1 and "CART_ADDR" in writes[0].command
    assert writes[0].rationale.startswith("TENTATIVE (unconfirmed, ")
    top = diagnose(context, config=TENTATIVE).hypotheses[0]
    assert top.evidence[-1].startswith("Tentative fix: the reads did not confirm this hypothesis")
    assert "Tentative fix, sent to M3 for checking only" in report["report_text"]


def test_a_guess_the_reads_nearly_ruled_out_gets_a_low_confidence_fix():
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    refuted = {"H1": "strong-refute", "H2": "strong-refute", "H3": "strong-refute"}
    llm = FakeLLM({"score": [{"verdicts": refuted}] * 10})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "a healthy deployment"})
    result = diagnose(context, config=TENTATIVE, llm=llm, reads=reads)
    writes = [a for a in result.actions if a.is_write]
    assert len(writes) == 1 and writes[0].rationale.startswith("TENTATIVE (low confidence, ")
    assert "labelled low confidence" in result.hypotheses[0].evidence[-1]


def _diagnosis_in_fix_prompt(reads):
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    no_fix = {"template": "none", "target": "", "var": "", "value": "", "cited": [], "rationale": "test"}
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}], "fix": [no_fix]})
    diagnose(context, config=TENTATIVE, llm=llm, reads=FakeReadExecutor(reads))
    return next(values["diagnosis"] for step, values in llm.prompts if step == "fix")


def test_the_fix_prompt_says_whether_the_reads_confirmed_the_diagnosis():
    confirmed = _diagnosis_in_fix_prompt({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    assert "(confirmed by the reads; expected: " in confirmed
    unconfirmed = _diagnosis_in_fix_prompt({})  # no read works, so the loop ends unsure
    assert "(NOT confirmed by the reads, a best guess; expected: " in unconfirmed


def test_with_tentative_off_a_weak_guess_still_gets_no_write():
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    refuted = {"H1": "strong-refute", "H2": "strong-refute", "H3": "strong-refute"}
    llm = FakeLLM({"score": [{"verdicts": refuted}] * 10})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "a healthy deployment"})
    result = diagnose(context, config=DiagnosisConfig(tentative_fixes=False), llm=llm, reads=reads)
    assert [a for a in result.actions if a.is_write] == []


def test_a_blocked_tentative_fix_is_not_proposed_again():
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    fix = next(a for a in diagnose(context, config=TENTATIVE).actions if a.is_write)
    verdict = SafetyVerdict(command=fix.command, decision=GateDecision.BLOCK, reason="no cluster facts")
    result = diagnose(context, feedback=[verdict], config=TENTATIVE)
    writes = [a for a in result.actions if a.is_write]
    # Not the blocked patch again: a stopgap restart instead, still labelled, so a person decides.
    assert [a.command for a in writes] == ["kubectl rollout restart deployment/cart -n default"]
    assert writes[0].rationale.startswith("TENTATIVE") and "stopgap only" in writes[0].rationale


def test_a_confirmed_code_bug_sends_a_stopgap_for_a_person_when_switched_on():
    context = CONTEXT.model_copy(update={"anomalies": [CART_LOG]})
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}] * 2})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    fix = next(a for a in diagnose(context, llm=llm, reads=reads).actions if a.is_write)
    block = SafetyVerdict(command=fix.command, decision=GateDecision.BLOCK, reason="test block")
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}] * 2})
    result = diagnose(context, feedback=[block], config=TENTATIVE, llm=llm, reads=reads)
    writes = [a for a in result.actions if a.is_write]
    assert [a.command for a in writes] == ["kubectl rollout restart deployment/cart -n default"]
    assert writes[0].rationale.startswith("FOR A HUMAN")
    reason = result.hypotheses[0].evidence[-1]  # the fixer's own reason first, then that M3 gets it anyway
    assert reason.startswith("M3 blocked the fix `kubectl patch deployment cart")
    assert reason.endswith(
        "Tentative fixes are on, so M2 also sends this command to M3 for checking; a person still decides."
    )


def test_a_stopgap_sent_to_m3_says_why_a_person_gets_it():
    # Live, revoke_auth_mongodb-1 on rules: no fix, so a stopgap with no reason; the judge read
    # "Tentative fixes are on, ..." alone.
    llm = FakeLLM({"score": [{"verdicts": CART_SUPPORTED}]})
    reads = FakeReadExecutor({CART_DEPLOYMENT: "env: CART_ADDR missing"})
    result = diagnose(CONTEXT, config=TENTATIVE, llm=llm, reads=reads)
    writes = [a for a in result.actions if a.is_write]
    assert [a.command for a in writes] == ["kubectl rollout restart deployment/cart -n default"]
    assert result.hypotheses[0].evidence[-1] == (
        "M2 has no fix for this fault, so a person gets a restart of cart as a stopgap only: it does not "
        "fix the cause. Tentative fixes are on, so M2 also sends this command to M3 for checking; a person "
        "still decides."
    )


def test_a_hand_over_sent_to_m3_anyway_keeps_its_own_reason():
    assert _sent_anyway("Why a person gets it.", "cart").startswith("Why a person gets it. Tentative fixes")
    assert _sent_anyway("  ", "cart").startswith("M2 has no fix for this fault")
