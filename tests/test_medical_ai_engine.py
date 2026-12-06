"""
Tests for MedicalAIEngine (medical/specter_medical_ai.py) - MQTT vitals
ingest, dynamic patient profile overrides, query dispatch, and the query
pipeline itself (retrieval -> prompt -> Ollama -> publish diagnosis).

Ollama and ChromaDB calls are mocked throughout: this suite is checking
SPECTER's own routing/error-handling logic, not the model or vector store.
"""
import json

import pytest
import requests

from medical.specter_medical_ai import (
    Config, MedicalAIEngine, PatientProfile, VitalReading, check_answer_safety,
)


class FakeMQTT:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))


class SyncThread:
    """Runs the Thread target immediately instead of on a background thread,
    so _handle_query's dispatch can be asserted deterministically."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@pytest.fixture
def engine(monkeypatch):
    cfg = Config(chroma_path="/does/not/exist")
    eng = MedicalAIEngine(cfg)
    eng.mqtt = FakeMQTT()
    monkeypatch.setattr(eng.ollama, "model_present", lambda: False)
    # No real expiry timers in tests; TestExpiry exercises them explicitly.
    eng.armed = []
    monkeypatch.setattr(eng, "_arm_expiry", lambda pid, seq: eng.armed.append((pid, seq)))
    return eng


def last_diagnosis(engine) -> dict:
    """The most recent shtf/medical/diagnosis/<patient> publish, decoded.

    Not published[-1]: _run_query's `finally` block republishes AI status
    (shtf/medical/ai/status) after the diagnosis, so the diagnosis message
    is not necessarily the last thing on the wire.
    """
    calls = [c for c in engine.mqtt.published if c[0].startswith("shtf/medical/diagnosis/")]
    return json.loads(calls[-1][1])


def error_calls(engine) -> list:
    return [c for c in engine.mqtt.published if c[0].startswith("shtf/medical/ai/error/")]


def diagnosis_calls(engine) -> list:
    return [c for c in engine.mqtt.published if c[0].startswith("shtf/medical/diagnosis/")]


def msg_json(topic: str, payload: dict):
    class Msg:
        pass
    m = Msg()
    m.topic = topic
    m.payload = json.dumps(payload).encode()
    return m


# ---------------------------------------------------------------------------
# Vitals ingest
# ---------------------------------------------------------------------------

class TestHandleVitals:
    def test_snapshot_shape_stores_all_readings(self, engine):
        engine._handle_vitals("shtf/medical/vitals/operator", {
            "readings": [
                {"reading_type": "pulse", "value": 72, "unit": "bpm"},
                {"reading_type": "spo2", "value": 98, "unit": "%"},
            ]
        })
        latest = engine.vitals.latest("operator")
        assert set(latest.keys()) == {"pulse", "spo2"}
        assert latest["pulse"].value == 72

    def test_single_reading_shape_stores_under_topic_reading_type(self, engine):
        engine._handle_vitals("shtf/medical/vitals/operator/pulse", {
            "value": 88, "unit": "bpm",
        })
        assert engine.vitals.latest("operator")["pulse"].value == 88

    def test_short_topic_is_ignored(self, engine):
        engine._handle_vitals("shtf/medical/vitals", {"value": 1})
        assert engine.vitals.latest("operator") == {}

    def test_reading_missing_type_is_dropped(self, engine):
        engine._handle_vitals("shtf/medical/vitals/operator", {
            "readings": [{"value": 72, "unit": "bpm"}],  # no reading_type
        })
        assert engine.vitals.latest("operator") == {}

    def test_ecg_analysis_readings_flow_through_to_the_built_prompt(self, engine):
        # A realistic snapshot payload shaped like what medical_hub.py's
        # _collect_polar_h10_stream + ecg_analysis.py actually publish -
        # full round trip: MQTT payload -> VitalsCache -> PromptBuilder.
        engine._handle_vitals("shtf/medical/vitals/operator", {
            "readings": [
                {"reading_type": "ecg_waveform_uv", "value": list(range(500)), "unit": "uV"},
                {"reading_type": "ecg_qrs_duration_ms", "value": 145.0, "unit": "ms"},
                {"reading_type": "ecg_t_r_ratio", "value": 0.8, "unit": "ratio"},
                {
                    "reading_type": "ecg_advisory_flags",
                    "value": ["QRS duration 145ms is above the 120ms widened-QRS threshold."],
                    "unit": "text",
                },
            ]
        })

        prompt = engine.prompts.build(
            patient_id="operator", user_query="how is the patient doing",
            passages=[], retriever=engine.retriever,
        )

        assert "ECG QRS duration: 145.0 ms" in prompt
        assert "ECG T/R amplitude ratio: 0.8 ratio" in prompt
        assert "QRS duration 145ms is above the 120ms widened-QRS threshold" in prompt
        # The raw waveform must never be dumped into the text prompt.
        assert "ecg_waveform_uv" not in prompt
        assert str(list(range(500))) not in prompt


# ---------------------------------------------------------------------------
# Profile overrides
# ---------------------------------------------------------------------------

class TestHandleProfile:
    def test_new_patient_profile_is_created(self, engine):
        engine._handle_profile("shtf/medical/profile/kid", {
            "display_name": "Kid", "age": 8, "conditions": ["Asthma"],
        })
        prof = engine.profiles["kid"]
        assert prof.display_name == "Kid"
        assert prof.age == 8
        assert prof.conditions == ["Asthma"]

    def test_partial_update_preserves_unset_fields_on_existing_profile(self, engine):
        before = engine.profiles["operator"].conditions
        engine._handle_profile("shtf/medical/profile/operator", {"display_name": "Op"})
        after = engine.profiles["operator"]
        assert after.display_name == "Op"
        assert after.conditions == before  # untouched

    def test_prompt_builder_sees_updated_profile(self, engine):
        engine._handle_profile("shtf/medical/profile/kid", {"display_name": "Kid"})
        assert engine.prompts.profile_for("kid").display_name == "Kid"

    def test_short_topic_is_ignored(self, engine):
        before = dict(engine.profiles)
        engine._handle_profile("shtf/medical/profile", {"display_name": "X"})
        assert engine.profiles.keys() == before.keys()


# ---------------------------------------------------------------------------
# _on_message dispatch
# ---------------------------------------------------------------------------

class TestOnMessageDispatch:
    def test_vitals_topic_routes_to_handle_vitals(self, engine):
        engine._on_message(None, None, msg_json(
            "shtf/medical/vitals/operator/pulse", {"value": 70, "unit": "bpm"}))
        assert engine.vitals.latest("operator")["pulse"].value == 70

    def test_profile_topic_routes_to_handle_profile(self, engine):
        engine._on_message(None, None, msg_json(
            "shtf/medical/profile/kid", {"display_name": "Kid"}))
        assert engine.profiles["kid"].display_name == "Kid"

    def test_non_json_payload_does_not_raise(self, engine):
        class Msg:
            topic = "shtf/medical/vitals/operator"
            payload = b"not json"
        engine._on_message(None, None, Msg())
        assert engine.vitals.latest("operator") == {}


# ---------------------------------------------------------------------------
# Query dispatch (_handle_query)
# ---------------------------------------------------------------------------

class TestHandleQueryDispatch:
    def test_valid_query_invokes_run_query_with_parsed_args(self, engine, monkeypatch):
        calls = []
        monkeypatch.setattr(engine, "_run_query", lambda pid, q, rid: calls.append((pid, q, rid)))
        monkeypatch.setattr(
            "medical.specter_medical_ai.threading.Thread", SyncThread)
        engine._handle_query("shtf/medical/query/operator", {"query": "fever?"})
        assert len(calls) == 1
        assert calls[0][0] == "operator"
        assert calls[0][1] == "fever?"

    def test_empty_question_does_not_invoke_run_query(self, engine, monkeypatch):
        calls = []
        monkeypatch.setattr(engine, "_run_query", lambda pid, q, rid: calls.append(1))
        monkeypatch.setattr(
            "medical.specter_medical_ai.threading.Thread", SyncThread)
        engine._handle_query("shtf/medical/query/operator", {"query": "   "})
        assert calls == []

    def test_missing_patient_in_topic_defaults_to_default(self, engine, monkeypatch):
        calls = []
        monkeypatch.setattr(engine, "_run_query", lambda pid, q, rid: calls.append(pid))
        monkeypatch.setattr(
            "medical.specter_medical_ai.threading.Thread", SyncThread)
        engine._handle_query("shtf/medical/query", {"query": "fever?"})
        assert calls == ["default"]


# ---------------------------------------------------------------------------
# _run_query pipeline (retrieval -> prompt -> ollama -> publish)
# ---------------------------------------------------------------------------

class TestRunQueryPipeline:
    def test_successful_query_publishes_diagnosis(self, engine, monkeypatch):
        monkeypatch.setattr(engine.retriever, "retrieve",
                             lambda q, n_results=4: [{"text": "guidance", "source": "WHO", "page": 1}])
        monkeypatch.setattr(engine.ollama, "generate", lambda prompt: "Assessment: likely viral.")

        engine._run_query("operator", "fever and cough", "req-1")

        diagnosis_calls = [c for c in engine.mqtt.published if c[0] == "shtf/medical/diagnosis/operator"]
        assert len(diagnosis_calls) == 1
        payload = json.loads(diagnosis_calls[0][1])
        assert payload["answer"] == "Assessment: likely viral."
        assert payload["request_id"] == "req-1"
        assert "error" not in payload
        assert diagnosis_calls[0][3] is True  # answers stay retained
        assert payload["sources"] == [{"source": "WHO", "page": 1}]
        assert "Not a substitute" in payload["disclaimer"]

    def test_busy_lock_released_after_success(self, engine, monkeypatch):
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])
        monkeypatch.setattr(engine.ollama, "generate", lambda prompt: "ok")
        engine._run_query("operator", "q", "req-1")
        assert engine._busy.acquire(blocking=False) is True
        engine._busy.release()

    def test_concurrent_query_returns_busy_error_without_calling_model(self, engine, monkeypatch):
        called = []
        monkeypatch.setattr(engine.ollama, "generate", lambda prompt: called.append(1))
        engine._busy.acquire()
        try:
            engine._run_query("operator", "q", "req-2")
        finally:
            engine._busy.release()

        assert diagnosis_calls(engine) == []
        topic, raw, _qos, retain = error_calls(engine)[-1]
        assert topic == "shtf/medical/ai/error/operator"
        assert retain is False
        payload = json.loads(raw)
        assert payload["kind"] == "busy"
        assert "already in progress" in payload["error"]
        assert called == []

    def test_timeout_is_reported_as_error_and_lock_released(self, engine, monkeypatch):
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])

        def raise_timeout(prompt):
            raise requests.exceptions.Timeout()
        monkeypatch.setattr(engine.ollama, "generate", raise_timeout)

        engine._run_query("operator", "q", "req-3")

        assert diagnosis_calls(engine) == []
        topic, raw, _qos, retain = error_calls(engine)[-1]
        assert retain is False
        payload = json.loads(raw)
        assert payload["kind"] == "timeout"
        assert "timed out" in payload["error"].lower()
        assert engine._busy.acquire(blocking=False) is True
        engine._busy.release()

    def test_unexpected_exception_is_reported_as_error_and_lock_released(self, engine, monkeypatch):
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])

        def boom(prompt):
            raise ValueError("model exploded")
        monkeypatch.setattr(engine.ollama, "generate", boom)

        engine._run_query("operator", "q", "req-4")

        assert diagnosis_calls(engine) == []
        topic, raw, _qos, retain = error_calls(engine)[-1]
        assert retain is False
        payload = json.loads(raw)
        assert payload["kind"] == "error"
        assert "model exploded" in payload["error"]
        assert engine._busy.acquire(blocking=False) is True
        engine._busy.release()


class TestRetrievalQueryBias:
    def test_biases_toward_top_two_standing_conditions(self, engine):
        query = engine._retrieval_query("operator", "fever")
        assert "fever" in query
        assert "Kidney transplant recipient" in query
        assert "Chronic immunosuppression" in query

    def test_no_conditions_leaves_query_unchanged(self, engine):
        engine.profiles["stranger"] = engine.prompts.profile_for("stranger")
        query = engine._retrieval_query("stranger", "fever")
        assert query == "fever"


class TestIncludeSourcingFlag:
    def test_cost_related_question_sets_include_sourcing_true(self, engine, monkeypatch):
        captured = {}
        real_build = engine.prompts.build

        def spy(**kwargs):
            captured.update(kwargs)
            return real_build(**kwargs)

        monkeypatch.setattr(engine.prompts, "build", spy)
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])
        monkeypatch.setattr(engine.ollama, "generate", lambda p: "ok")

        engine._run_query("operator", "how much does this medication cost", "req-5")
        assert captured["include_sourcing"] is True

    def test_clinical_question_sets_include_sourcing_false(self, engine, monkeypatch):
        captured = {}
        real_build = engine.prompts.build

        def spy(**kwargs):
            captured.update(kwargs)
            return real_build(**kwargs)

        monkeypatch.setattr(engine.prompts, "build", spy)
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])
        monkeypatch.setattr(engine.ollama, "generate", lambda p: "ok")

        engine._run_query("operator", "is this a fever", "req-6")
        assert captured["include_sourcing"] is False


# ---------------------------------------------------------------------------
# A failure must never overwrite, or stand in for, the last real answer
# ---------------------------------------------------------------------------

class TestErrorsDoNotClobberAnswers:
    def _ask(self, engine, monkeypatch, answer, rid):
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])
        monkeypatch.setattr(engine.ollama, "generate", lambda prompt: answer)
        engine._run_query("operator", "q", rid)

    def test_busy_after_a_good_answer_leaves_the_retained_answer_alone(self, engine, monkeypatch):
        self._ask(engine, monkeypatch, "Good answer.", "req-1")
        engine._busy.acquire()
        try:
            engine._run_query("operator", "q2", "req-2")
        finally:
            engine._busy.release()
        retained = [c for c in diagnosis_calls(engine) if c[3]]
        assert len(retained) == 1
        assert json.loads(retained[0][1])["answer"] == "Good answer."
        # and nothing was published to the diagnosis topic for the failure
        assert all(json.loads(c[1]).get("request_id") != "req-2" for c in diagnosis_calls(engine))
        assert json.loads(error_calls(engine)[-1][1])["request_id"] == "req-2"

    def test_empty_model_answer_is_an_error_not_a_retained_blank(self, engine, monkeypatch):
        self._ask(engine, monkeypatch, "   ", "req-1")
        assert diagnosis_calls(engine) == []
        assert json.loads(error_calls(engine)[-1][1])["kind"] == "empty"


# ---------------------------------------------------------------------------
# Expiry / sequence / vitals provenance on the retained diagnosis
# ---------------------------------------------------------------------------

def _publish(engine, pid="operator", answer="ok"):
    engine._publish_diagnosis(pid, "r", answer=answer)
    return json.loads(diagnosis_calls(engine)[-1][1])


class TestDiagnosisExpiryAndProvenance:
    def test_payload_carries_expiry_ttl_and_schema(self, engine):
        p = _publish(engine)
        from datetime import datetime
        gen, exp = datetime.fromisoformat(p["timestamp_utc"]), datetime.fromisoformat(p["expires_at_utc"])
        assert (exp - gen).total_seconds() == engine.cfg.diagnosis_ttl_seconds == p["ttl_seconds"]
        assert p["schema_version"] == 2

    def test_seq_is_strictly_increasing_per_patient(self, engine):
        seqs = [_publish(engine)["seq"] for _ in range(5)]
        assert seqs == sorted(set(seqs))

    def test_seq_never_goes_backwards_even_if_the_clock_does(self, engine, monkeypatch):
        first = _publish(engine)["seq"]
        monkeypatch.setattr("medical.specter_medical_ai.time.time", lambda: 0)
        assert _publish(engine)["seq"] == first + 1

    def test_expiry_timer_is_armed_with_the_published_seq(self, engine):
        p = _publish(engine)
        assert engine.armed[-1] == ("operator", p["seq"])

    def test_current_diagnosis_is_cleared_at_expiry(self, engine):
        p = _publish(engine)
        engine._expire_diagnosis("operator", p["seq"])
        topic, raw, _q, retain = engine.mqtt.published[-1]
        assert (topic, raw, retain) == ("shtf/medical/diagnosis/operator", "", True)

    def test_superseded_diagnosis_is_not_cleared(self, engine):
        old = _publish(engine)
        _publish(engine)
        before = len(engine.mqtt.published)
        engine._expire_diagnosis("operator", old["seq"])
        assert len(engine.mqtt.published) == before

    def test_arm_expiry_schedules_a_daemon_timer_and_replaces_the_old_one(self, monkeypatch):
        eng = MedicalAIEngine(Config(chroma_path="/does/not/exist", diagnosis_ttl_seconds=7))
        made = []

        class FakeTimer:
            def __init__(self, interval, fn, args=()):
                self.interval, self.fn, self.args = interval, fn, args
                self.daemon, self.started, self.cancelled = False, False, False
                made.append(self)
            def start(self): self.started = True
            def cancel(self): self.cancelled = True

        monkeypatch.setattr("medical.specter_medical_ai.threading.Timer", FakeTimer)
        eng._arm_expiry("operator", 1)
        eng._arm_expiry("operator", 2)
        assert [t.interval for t in made] == [7, 7]
        assert made[0].cancelled and not made[1].cancelled
        assert made[1].daemon and made[1].started and made[1].args == ("operator", 2)

    def test_vitals_snapshot_includes_timestamps_and_flags_stale_readings(self, engine):
        from datetime import datetime, timezone, timedelta
        old = (datetime.now(timezone.utc) - timedelta(seconds=engine.cfg.vitals_stale_seconds + 120)).isoformat()
        fresh = datetime.now(timezone.utc).isoformat()
        engine.vitals.update("operator", "pulse", VitalReading(value=88, unit="bpm", timestamp_utc=old))
        engine.vitals.update("operator", "spo2", VitalReading(value=97, unit="%", timestamp_utc=fresh))
        p = _publish(engine)
        assert p["vitals_used"]["pulse"]["timestamp_utc"] == old
        assert p["vitals_stale"] == ["pulse"]
        assert p["vitals_missing"] is False
        assert p["requires_ack"] is True

    def test_no_vitals_is_stated_and_requires_ack(self, engine):
        p = _publish(engine)
        assert p["vitals_used"] == {} and p["vitals_missing"] is True
        assert p["requires_ack"] is True


# ---------------------------------------------------------------------------
# Allergy / critical-flag screen on the generated answer
# ---------------------------------------------------------------------------

def _profile(**kw):
    return PatientProfile(patient_id="t", **kw)


class TestAnswerSafetyScreen:
    def test_recorded_allergen_in_answer_requires_review(self):
        r = check_answer_safety("Start amoxicillin 500 mg three times daily.", _profile(allergies=["Penicillin (rash)"]))
        assert r["status"] == "review_required"
        hit = r["hits"][0]
        assert hit["term"] == "amoxicillin" and hit["source"] == "allergy"
        assert hit["likely_negated"] is False and "amoxicillin" in hit["context"]

    def test_direct_allergen_name_matches_even_if_not_in_the_class_table(self):
        r = check_answer_safety("Eat shellfish broth.", _profile(allergies=["Shellfish"]))
        assert r["status"] == "review_required"

    def test_cross_class_member_is_caught_from_class_name_allergy(self):
        r = check_answer_safety("Give ceftriaxone IV.", _profile(allergies=["Cephalosporins"]))
        assert r["status"] == "review_required"

    def test_critical_flag_drug_class_is_screened(self):
        # operator's default profile: "Avoid nephrotoxic drugs (NSAIDs, aminoglycosides)"
        from medical.specter_medical_ai import default_profiles
        r = check_answer_safety("Take ibuprofen 400 mg for the pain.", default_profiles()["operator"])
        assert r["status"] == "review_required"
        assert any(h["source"] == "critical_flag" and h["term"] == "ibuprofen" for h in r["hits"])

    def test_negated_mention_is_mentions_only_not_review_required(self):
        r = check_answer_safety("Avoid ibuprofen. Use acetaminophen instead.", _profile(allergies=["NSAIDs"]))
        assert r["status"] == "mentions_only"
        assert r["hits"][0]["likely_negated"] is True

    def test_negation_in_an_earlier_sentence_does_not_excuse_a_later_one(self):
        r = check_answer_safety("Avoid alcohol. Take ibuprofen now.", _profile(allergies=["NSAIDs"]))
        assert r["status"] == "review_required"

    def test_no_match_is_clear_but_labelled_not_clearance(self):
        r = check_answer_safety("Rest, fluids, recheck temperature in 2 hours.", _profile(allergies=["Penicillin"]))
        assert r["status"] == "clear" and r["hits"] == []
        assert "not clearance" in r["limits"]

    def test_profile_with_no_allergies_or_flags_is_no_data_never_clear(self):
        r = check_answer_safety("Give amoxicillin.", _profile())
        assert r["status"] == "no_data"
        assert r["allergy_data_on_file"] is False

    def test_flags_but_no_allergies_still_reports_allergy_data_missing(self):
        from medical.specter_medical_ai import default_profiles
        r = check_answer_safety("Rest.", default_profiles()["operator"])
        assert r["allergy_data_on_file"] is False

    def test_word_boundary_does_not_flag_unrelated_words(self):
        r = check_answer_safety("Give magnesium sulfate as directed.", _profile(allergies=["Sulfa drugs"]))
        assert r["hits"] == []

    def test_case_and_plural_insensitive(self):
        r = check_answer_safety("NSAIDS such as Naproxen help.", _profile(allergies=["nsaid"]))
        assert {h["term"] for h in r["hits"]} >= {"nsaid", "naproxen"}

    def test_end_to_end_flagged_answer_requires_ack_and_is_still_retained(self, engine, monkeypatch):
        engine.profiles["pat"] = _profile(allergies=["Penicillin"])
        engine.prompts.profiles = engine.profiles
        monkeypatch.setattr(engine.retriever, "retrieve", lambda q, n_results=4: [])
        monkeypatch.setattr(engine.ollama, "generate", lambda prompt: "Start amoxicillin 500 mg.")
        engine._run_query("pat", "sore throat", "req-1")
        topic, raw, _q, retain = diagnosis_calls(engine)[-1]
        p = json.loads(raw)
        assert topic == "shtf/medical/diagnosis/pat" and retain is True
        assert p["safety"]["status"] == "review_required"
        assert p["requires_ack"] is True
        assert p["answer"] == "Start amoxicillin 500 mg."  # flagged, never silently edited
