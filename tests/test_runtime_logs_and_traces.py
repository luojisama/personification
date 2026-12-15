from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ._loader import load_personification_module

completion_contract = load_personification_module(
    "plugin.personification.core.reply_completion_contract"
)


@pytest.fixture
def _db_tmp(tmp_path: Path, monkeypatch):
    paths = load_personification_module("plugin.personification.core.paths")
    data_store = load_personification_module("plugin.personification.core.data_store")
    monkeypatch.setattr(paths, "get_data_dir", lambda _cfg=None: tmp_path)
    cfg = SimpleNamespace(personification_data_dir=str(tmp_path))
    data_store.init_data_store(cfg)
    return cfg


def test_plugin_runtime_logs_sanitize_filter_and_clear(_db_tmp) -> None:
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()

    logs.record(
        level="INFO",
        source="unit",
        message=(
            "api_key=secret-value token=abc123 normal=ok\n"
            "Authorization: Bearer real-bearer-secret\n"
            '{"client_secret":"json-secret","password":"pass-secret"} '
            "https://example.test/?access_token=url-secret&p_skey=qzone-secret"
        ),
        context={"Authorization": "Bearer secret", "nested": {"cookie": "qq=1"}},
        trace_id="trace-1",
        min_level="DEBUG",
    )
    logs.record(
        level="DEBUG",
        source="unit",
        message="debug hidden by level",
        min_level="INFO",
    )

    rows = logs.query_recent(limit=10, q="trace-1")
    assert len(rows) == 1
    row = rows[0]
    assert row["trace_id"] == "trace-1"
    assert "normal=ok" in row["message"]
    assert "secret-value" not in row["message"]
    assert "abc123" not in row["message"]
    for secret in ("real-bearer-secret", "json-secret", "pass-secret", "url-secret", "qzone-secret"):
        assert secret not in row["message"]
    assert row["context"]["Authorization"] == "***"
    assert row["context"]["nested"]["cookie"] == "***"

    assert logs.query_recent(limit=10, level="ERROR") == []
    assert logs.clear_all() == 1
    assert logs.query_recent(limit=10) == []


def test_plugin_runtime_logs_cursor_page_contract(_db_tmp) -> None:
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    for index in range(5):
        logs.record(level="INFO", source="unit", message=f"page-item-{index}", min_level="DEBUG")

    first = logs.query_page(limit=2)
    second = logs.query_page(limit=2, cursor=first["next_cursor"])
    third = logs.query_page(limit=2, cursor=second["next_cursor"])

    assert [item["message"] for item in first["entries"]] == ["page-item-4", "page-item-3"]
    assert [item["message"] for item in second["entries"]] == ["page-item-2", "page-item-1"]
    assert [item["message"] for item in third["entries"]] == ["page-item-0"]
    assert first["has_more"] is True
    assert second["has_more"] is True
    assert third["has_more"] is False
    assert third["next_cursor"] == 0
    assert len({item["id"] for page in (first, second, third) for item in page["entries"]}) == 5
    assert logs.writer_status()["pending"] == 0


def test_plugin_runtime_logs_page_contract_is_bounded_and_keeps_cursor_compatibility(_db_tmp) -> None:
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    for index in range(5):
        logs.record(level="INFO", source="unit", message=f"offset-item-{index}", min_level="DEBUG")

    second = logs.query_page(limit=2, page=2)
    legacy = logs.query_page(limit=2, page=2, cursor=5)

    assert [item["message"] for item in second["entries"]] == ["offset-item-2", "offset-item-1"]
    assert second["page"] == 2
    assert second["page_size"] == 2
    assert second["total"] == 5
    assert second["total_pages"] == 3
    # A supplied cursor keeps its old keyset meaning and does not become an offset.
    assert legacy["page"] == 0


def test_plugin_runtime_logs_search_treats_wildcards_literally(_db_tmp) -> None:
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    logs.record(level="INFO", source="unit", message="literal 100%_done", min_level="DEBUG")
    logs.record(level="INFO", source="unit", message="literal 100XXdone", min_level="DEBUG")

    page = logs.query_page(limit=10, q="%_")

    assert [item["message"] for item in page["entries"]] == ["literal 100%_done"]
    assert page["filters"]["q"] == "%_"


def test_reply_turn_trace_records_and_finishes(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    trace_id = traces.start_trace(
        session_type="group",
        group_id="123",
        user_id="456",
        detail={"source": "unit"},
    )
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.record_stage(key="ingress", label="进入", status="info", detail="hello token=abc")
        traces.finish_trace(outcome="ok", diagnosis_code="ok", detail={"reply_chars": 2})
    finally:
        traces.reset_current_trace_id(token)

    row = traces.get_trace(trace_id)
    assert row is not None
    assert row["session_type"] == "group"
    assert row["group_id"] == "123"
    assert row["user_id"] == "456"
    assert row["outcome"] == "ok"
    assert row["diagnosis_code"] == "ok"
    assert row["detail"]["reply_chars"] == 2
    assert row["detail"]["source"] == "unit"
    assert row["detail"]["started_at"] > 0
    assert row["detail"]["finished_at"] >= row["detail"]["started_at"]
    assert row["stages"][0]["key"] == "ingress"
    assert "abc" not in row["stages"][0]["detail"]

    recent = traces.query_recent(session_type="group", group_id="123", user_id="456")
    assert recent and recent[0]["trace_id"] == trace_id

    page, total = traces.query_page(
        limit=1,
        offset=0,
        session_type="group",
        group_id="123",
        user_id="456",
    )
    assert total >= 1
    assert page and page[0]["trace_id"] == trace_id


def test_reply_turn_trace_keeps_json_valid_when_many_stages_are_recorded(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    trace_id = traces.start_trace(detail={"source": "large-stage-test"})

    for index in range(12):
        traces.record_stage(
            trace_id=trace_id,
            key=f"stage_{index}",
            detail=(f"stage={index} " + "x" * 980),
            hint="y" * 480,
        )
    traces.finish_trace(trace_id=trace_id, outcome="ok", detail={"reply_chars": 1})

    row = traces.get_trace(trace_id)
    assert row is not None
    assert len(row["stages"]) == 12
    assert row["stages"][0]["key"] == "stage_0"
    assert row["stages"][-1]["key"] == "stage_11"
    assert row["detail"]["source"] == "large-stage-test"


def test_reply_turn_trace_retains_message_boundaries_with_a_content_free_truncation_marker(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    trace_id = traces.start_trace(detail={"source": "stage-boundary-test"})
    traces.record_stage(
        trace_id=trace_id,
        key="incoming_message",
        detail="safe inbound summary",
    )
    for index in range(100):
        traces.record_stage(
            trace_id=trace_id,
            key=f"intermediate_{index}",
            detail=f"discardable-body-{index}",
        )
    traces.record_stage(
        trace_id=trace_id,
        key="outgoing_message",
        detail="safe outbound summary",
    )

    row = traces.get_trace(trace_id)
    assert row is not None
    stages = row["stages"]
    marker = next(stage for stage in stages if stage["key"] == "trace_truncated")
    incoming_index = next(index for index, stage in enumerate(stages) if stage["key"] == "incoming_message")
    outgoing_index = next(index for index, stage in enumerate(stages) if stage["key"] == "outgoing_message")

    assert marker["discarded_count"] > 0
    assert marker["detail"].startswith("discarded_count=")
    assert "discardable-body" not in marker["detail"]
    assert incoming_index < outgoing_index
    assert stages[incoming_index]["detail"] == "safe inbound summary"
    assert stages[outgoing_index]["detail"] == "safe outbound summary"


def test_reply_turn_trace_safe_json_and_confidence_reject_non_finite_numbers() -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")

    rendered = traces._safe_json(
        {
            "nan": float("nan"),
            "positive_infinity": float("inf"),
            "nested": [float("-inf"), 0.75],
        },
        limit=512,
    )

    assert "NaN" not in rendered and "Infinity" not in rendered
    assert json.loads(rendered) == {
        "nan": None,
        "positive_infinity": None,
        "nested": [None, 0.75],
    }
    assert traces._confidence_band(float("nan")) == ""
    assert traces._confidence_band(float("inf")) == ""


def test_reply_turn_trace_repeated_start_and_finish_merge_detail(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    trace_id = traces.start_trace(
        trace_id="merge-trace",
        session_type="group",
        group_id="123",
        user_id="456",
        detail={"source": "entry", "incoming_text": "api_key=do-not-store-me"},
    )
    first_started_at = traces.get_trace(trace_id)["detail"]["started_at"]
    traces.start_trace(
        trace_id=trace_id,
        session_type="   ",
        group_id="",
        user_id="\t",
        detail={"message_id": "m-1"},
    )
    traces.finish_trace(trace_id=trace_id, outcome="no_reply", detail={"reason": "policy"})

    detail = traces.get_trace(trace_id)["detail"]
    assert detail["source"] == "entry"
    assert detail["message_id"] == "m-1"
    assert detail["reason"] == "policy"
    assert detail["started_at"] == first_started_at
    assert detail["finished_at"] >= first_started_at
    assert "do-not-store-me" not in detail["incoming_text"]
    row = traces.get_trace(trace_id)
    assert row["session_type"] == "group"
    assert row["group_id"] == "123"
    assert row["user_id"] == "456"


def test_reply_turn_trace_search_is_literal_and_metadata_only(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    traces.start_trace(
        trace_id="literal-search-1",
        group_id="100%_done",
        detail={"incoming_text": "message-body-only-marker"},
    )
    traces.start_trace(trace_id="literal-search-2", group_id="100XXdone")

    rows, total = traces.query_page(limit=10, search="%_")
    body_rows, body_total = traces.query_page(limit=10, search="message-body-only-marker")

    assert total == 1
    assert [row["trace_id"] for row in rows] == ["literal-search-1"]
    assert body_total == 0
    assert body_rows == []


def test_discarded_agent_candidate_resets_completion_projection() -> None:
    completion_contract = load_personification_module(
        "plugin.personification.core.reply_completion_contract"
    )
    state = {
        "agent_evidence_delivery_required": True,
        "agent_evidence_delivery_status": "incomplete",
        "agent_media_delivery": "incomplete",
        "agent_tool_calls": True,
        "agent_tool_execution": "ok",
        "agent_social_evidence": [{"url": "https://example.invalid"}],
        "peer_bot_execution": {"attempted": False},
        "delivery_started": True,
        "delivery_confirmed": True,
        "delivery_receipt": {"message_id": "already-sent"},
    }

    completion_contract.reset_agent_result_completion_state(
        state=state,
        default_citation_mode="urls_on_request",
    )
    resolved = completion_contract.resolve_sent_reply_completion(
        state=state,
        visible_text="基础模型的新回复",
    )

    assert state["agent_social_evidence"] == []
    assert state["agent_tool_calls"] is False
    assert state["agent_evidence_delivery_required"] is False
    assert state["agent_media_delivery"] == "not_required"
    assert state["agent_citation_mode"] == "urls_on_request"
    assert state["delivery_started"] is True
    assert state["delivery_confirmed"] is True
    assert state["delivery_receipt"] == {"message_id": "already-sent"}
    assert state["peer_bot_execution"] == {"attempted": False}
    assert resolved["outcome"] == "ok"


@pytest.mark.parametrize(
    ("state", "delivery_partial", "delivery_unknown", "outcome", "diagnosis"),
    [
        (
            {
                "agent_evidence_delivery_required": True,
                "agent_evidence_delivery_status": "met",
                "agent_social_tool_execution": "ok",
                "agent_social_coverage_status": "complete",
            },
            False,
            False,
            "ok",
            "ok",
        ),
        (
            {
                "agent_evidence_delivery_required": True,
                "agent_evidence_delivery_status": "recovered",
                "agent_evidence_recovered": True,
                "agent_social_tool_execution": "ok",
            },
            False,
            False,
            "partial",
            "visible_output_recovered",
        ),
        (
            {
                "agent_evidence_delivery_required": True,
                "agent_evidence_delivery_status": "failed",
            },
            False,
            False,
            "partial",
            "evidence_delivery_incomplete",
        ),
        (
            {
                "agent_tool_execution": "empty",
                "agent_evidence_unavailable": True,
            },
            False,
            False,
            "partial",
            "evidence_delivery_incomplete",
        ),
        (
            {"media_reference_unavailable": True},
            False,
            False,
            "partial",
            "evidence_delivery_incomplete",
        ),
        (
            {
                "agent_media_delivery": "incomplete",
                "agent_tool_execution": "ok",
            },
            False,
            False,
            "partial",
            "evidence_delivery_incomplete",
        ),
        ({}, False, True, "failed", "outbound_send_failed"),
    ],
)
def test_reply_completion_contract_separates_evidence_and_outbound_states(
    state, delivery_partial, delivery_unknown, outcome, diagnosis
) -> None:
    resolved = completion_contract.resolve_sent_reply_completion(
        state=state,
        visible_text="已发送",
        delivery_partial=delivery_partial,
        delivery_unknown=delivery_unknown,
    )

    assert resolved["outcome"] == outcome
    assert resolved["diagnosis_code"] == diagnosis
    assert resolved["outbound_delivery"] == ("unconfirmed" if delivery_unknown else "confirmed")
    if state.get("agent_evidence_unavailable"):
        assert resolved["tool_execution"] == "empty"
        assert resolved["evidence_delivery"] == "incomplete"


def test_shared_agent_completion_state_marks_direct_media_failure_as_partial() -> None:
    state: dict[str, object] = {}
    agent_result = SimpleNamespace(
        quality_context="evidence_unavailable",
        tool_calls_made=True,
        social_evidence=[],
        social_coverage={},
        evidence_delivery_required=False,
        evidence_delivery_status="not_required",
        evidence_recovered=False,
        citation_mode="none",
    )

    completion_contract.apply_agent_result_completion_state(
        state=state,
        agent_result=agent_result,
        default_citation_mode="none",
    )
    resolved = completion_contract.resolve_sent_reply_completion(
        state=state,
        visible_text="媒体文件已经收到了，但这次内容分析失败了，我不能在没看清的情况下乱猜。",
    )

    assert state["agent_evidence_unavailable"] is True
    assert state["agent_tool_execution"] == "empty"
    assert state["agent_tool_calls"] is True
    assert resolved["outcome"] == "partial"
    assert resolved["diagnosis_code"] == "evidence_delivery_incomplete"
    assert resolved["tool_execution"] == "empty"
    assert resolved["evidence_delivery"] == "incomplete"
    assert resolved["outbound_delivery"] == "confirmed"


def test_shared_agent_completion_state_marks_successful_general_tool_execution() -> None:
    state: dict[str, object] = {}
    agent_result = SimpleNamespace(
        quality_context="",
        tool_calls_made=True,
        social_evidence=[],
        social_coverage={},
        evidence_delivery_required=False,
        evidence_delivery_status="not_required",
        evidence_recovered=False,
        citation_mode="none",
    )

    completion_contract.apply_agent_result_completion_state(
        state=state,
        agent_result=agent_result,
    )

    assert state["agent_tool_calls"] is True
    assert state["agent_tool_execution"] == "ok"


def test_peer_bot_execution_projects_used_status_and_dispatch_diagnosis() -> None:
    state: dict[str, object] = {
        "peer_bot_execution": {
            "attempted": True,
            "command_id": "mc_say",
            "status": "sent",
            "tracking_id": "pb_safe",
            "pending_created": True,
            "diagnostic_code": "peer_bot_dispatch_sent",
        }
    }
    agent_result = SimpleNamespace(
        quality_context="",
        tool_calls_made=True,
        social_evidence=[],
        social_coverage={},
        evidence_delivery_required=False,
        evidence_delivery_status="not_required",
        evidence_recovered=False,
        citation_mode="none",
    )

    completion_contract.apply_agent_result_completion_state(
        state=state,
        agent_result=agent_result,
    )
    resolved = completion_contract.resolve_sent_reply_completion(
        state=state,
        visible_text="已经交给服务器 Bot 了",
    )
    action_only = completion_contract.resolve_action_only_completion(state=state)

    assert state["agent_tool_execution"] == "used"
    assert resolved["tool_execution"] == "used"
    assert resolved["diagnosis_code"] == "peer_bot_dispatch_sent"
    assert resolved["peer_bot_execution"]["pending_created"] is True
    assert action_only["outcome"] == "ok"
    assert action_only["diagnosis_code"] == "peer_bot_dispatch_sent"


def test_normal_and_yaml_share_media_completion_projection() -> None:
    """Both pipelines must expose the exact shared completion state."""

    normal_context = load_personification_module(
        "plugin.personification.handlers.reply_pipeline.pipeline_context"
    )
    yaml_processor = load_personification_module(
        "plugin.personification.handlers.yaml_pipeline.processor"
    )
    assert normal_context.apply_agent_result_completion_state is completion_contract.apply_agent_result_completion_state
    assert yaml_processor.apply_agent_result_completion_state is completion_contract.apply_agent_result_completion_state

    agent_result = SimpleNamespace(
        quality_context="",
        tool_calls_made=True,
        social_evidence=[],
        social_coverage={},
        evidence_delivery_required=False,
        evidence_delivery_status="not_required",
        evidence_recovered=False,
        citation_mode="none",
        media_only=True,
        media_grounding="unavailable",
        available_evidence_fields=2,
        grounded_evidence_fields=0,
        grounded_anchor_count=0,
        media_recovery_method="failed",
        media_delivery="incomplete",
    )
    normal_state: dict[str, object] = {}
    yaml_state: dict[str, object] = {}
    normal_context.apply_agent_result_completion_state(
        state=normal_state,
        agent_result=agent_result,
    )
    yaml_processor.apply_agent_result_completion_state(
        state=yaml_state,
        agent_result=agent_result,
    )

    assert normal_state == yaml_state
    assert normal_state["agent_media_delivery"] == "incomplete"
    assert normal_state["agent_media_grounding"] == "unavailable"
    assert normal_state["agent_available_evidence_fields"] == 2
    assert normal_state["agent_tool_execution"] == "ok"
    for state in (normal_state, yaml_state):
        resolved = completion_contract.resolve_sent_reply_completion(
            state=state,
            visible_text="媒体内容这次无法形成可验证的事实回复。",
        )
        assert resolved["outcome"] == "partial"
        assert resolved["diagnosis_code"] == "evidence_delivery_incomplete"
        assert resolved["media_delivery"] == "incomplete"


def test_reply_turn_trace_builds_safe_process_view(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()

    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.record_stage(
            key="agent_model_step",
            label="Agent 模型步 1",
            status="ok",
            detail="action=reply speech_act=participate finish=tool_calls elapsed_ms=1500 token=abc123",
        )
        traces.record_stage(
            key="agent_tool_result",
            label="Agent 工具结果",
            status="warn",
            detail="tool=web_search result_len=0 elapsed_ms=80",
        )
        traces.finish_trace(outcome="no_reply", diagnosis_code="agent_no_reply")
    finally:
        traces.reset_current_trace_id(token)
    logs.record(level="WARNING", source="unit", message="slow stage", trace_id=trace_id, min_level="DEBUG")

    row = traces.get_trace(trace_id)
    view = traces.build_process_view(row, logs=logs.query_recent(trace_id=trace_id))

    assert view["summary"]["trace_id"] == trace_id
    assert view["summary"]["warn_count"] == 1
    assert view["summary"]["log_levels"]["WARNING"] == 1
    assert view["items"][0]["category"] == "agent"
    assert view["items"][0]["duration_ms"] == 1500
    assert view["items"][0]["signals"]["speech_act"] == "participate"
    assert view["items"][1]["signals"]["tool"] == "web_search"


def test_reply_turn_trace_exposes_only_completion_contract_summary(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.finish_trace(
            outcome="partial",
            diagnosis_code="visible_output_recovered",
            detail={
                "tool_execution": "partial",
                "evidence_delivery": "recovered",
                "outbound_delivery": "confirmed",
                "social_coverage_status": "degraded",
                "evidence_recovered": True,
                "raw_tool_result": "must-not-be-exposed",
            },
        )
    finally:
        traces.reset_current_trace_id(token)

    view = traces.build_process_view(traces.get_trace(trace_id))

    assert view["summary"]["completion"] == {
        "tool_execution": "partial",
        "evidence_delivery": "recovered",
        "outbound_delivery": "confirmed",
        "social_coverage_status": "degraded",
        "evidence_recovered": "True",
    }
    assert "raw_tool_result" not in view["summary"]["completion"]


def test_reply_turn_trace_extracts_budget_signals(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.record_stage(
            key="agent_budget",
            label="Agent 预算模式",
            status="info",
            detail=(
                "budget=light_chat suggested_steps=2 actual_steps=10 "
                "suggested_seconds=18 actual_seconds=150 source=shadow"
            ),
        )
        traces.finish_trace(outcome="ok", diagnosis_code="ok")
    finally:
        traces.reset_current_trace_id(token)

    row = traces.get_trace(trace_id)
    view = traces.build_process_view(row, logs=logs.query_recent(trace_id=trace_id))

    assert view["items"][0]["signals"]["budget"] == "light_chat"
    assert view["items"][0]["signals"]["suggested_steps"] == "2"
    assert view["items"][0]["signals"]["actual_seconds"] == "150"
    assert view["items"][0]["signals"]["source"] == "shadow"
    assert view["items"][0]["category"] == "agent"
    assert view["summary"]["slow_stages"] == []


def test_reply_turn_trace_extracts_reply_quality_signals(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.record_stage(
            key="agent_reply_quality",
            label="Agent 回复质量",
            status="warn",
            detail=(
                "action=rewritten source=model_stop flags=formulaic_tic,style_risk "
                "revision=true elapsed_ms=120 chars=12->10"
            ),
        )
        traces.finish_trace(outcome="ok", diagnosis_code="ok")
    finally:
        traces.reset_current_trace_id(token)

    row = traces.get_trace(trace_id)
    view = traces.build_process_view(row, logs=logs.query_recent(trace_id=trace_id))

    assert view["items"][0]["category"] == "agent"
    assert view["items"][0]["signals"]["action"] == "rewritten"
    assert view["items"][0]["signals"]["flags"] == "formulaic_tic,style_risk"
    assert view["items"][0]["signals"]["revision"] == "true"
    assert view["items"][0]["signals"]["chars"] == "12->10"


def test_reply_turn_trace_extracts_topic_state_signals(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.record_stage(
            key="topic_state",
            label="短期话题状态",
            status="info",
            detail="topic_thread=ta topic_speaker=u1 reply_to_bot=true bot_in_thread=true parallel_threads=2 participants=3",
        )
        traces.finish_trace(outcome="ok", diagnosis_code="ok")
    finally:
        traces.reset_current_trace_id(token)

    row = traces.get_trace(trace_id)
    view = traces.build_process_view(row, logs=logs.query_recent(trace_id=trace_id))

    assert view["items"][0]["signals"]["topic_thread"] == "ta"
    assert view["items"][0]["signals"]["reply_to_bot"] == "true"
    assert view["items"][0]["signals"]["parallel_threads"] == "2"


def test_reply_turn_trace_builds_agent_inspection_summary(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    logs = load_personification_module("plugin.personification.core.plugin_runtime_logs")
    logs.clear_all()
    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    token = traces.set_current_trace_id(trace_id)
    try:
        traces.record_stage(
            key="semantic_frame",
            label="语义帧",
            status="ok",
            detail="intent=lookup ambiguity=low speech_act=source_summary output=source_summary address_mode=quote",
        )
        traces.record_stage(
            key="agent_query_rewrite",
            label="Agent 查询改写",
            status="ok",
            detail="query=大鸟居明日香_动画_剧情 elapsed_ms=20",
        )
        traces.record_stage(
            key="agent_tool_call",
            label="Agent 工具调用",
            status="ok",
            detail="tool=resolve_acg_entity elapsed_ms=120",
        )
        traces.record_stage(
            key="addressing_plan",
            label="发送指向",
            status="info",
            detail="address_mode=quote source=semantic_frame quote=true at=false target=- elapsed_ms=0",
        )
        traces.finish_trace(outcome="ok", diagnosis_code="ok")
    finally:
        traces.reset_current_trace_id(token)

    view = traces.build_process_view(traces.get_trace(trace_id), logs=logs.query_recent(trace_id=trace_id))
    inspection = view["agent_inspection"]

    assert inspection["understanding"]["intent"] == "lookup"
    assert inspection["addressing"]["address_mode"] == "quote"
    assert next(item for item in view["items"] if item["key"] == "addressing_plan")["duration_ms"] == 0
    assert inspection["tools"][0]["tool"] == "resolve_acg_entity"
    assert inspection["questions"][0] == "大鸟居明日香_动画_剧情"


def test_reply_turn_trace_inspection_projects_yaml_low_cardinality_fields(_db_tmp) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    trace_id = traces.start_trace(session_type="group", group_id="123", user_id="456")
    traces.record_stage(
        trace_id=trace_id,
        key="yaml_turn_plan",
        label="YAML 回合计划",
        status="ok",
        detail=(
            "action=silence intent=banter reply_shape=compact silence=true "
            "emotion=有点无奈 relationship_progress=meaningful "
            "relationship_progress_confidence=0.85 scenario=inside_joke"
        ),
    )
    traces.record_stage(
        trace_id=trace_id,
        key="yaml_addressing_plan",
        label="YAML 发送指向",
        status="info",
        detail="address_mode=quote quote=true at=false source=private-note target=123456",
    )

    inspection = traces.build_process_view(traces.get_trace(trace_id))["agent_inspection"]

    assert inspection["understanding"] == {
        "action": "silence",
        "intent": "banter",
        "reply_shape": "compact",
        "silence": "true",
        "emotion": "set",
        "relationship_progress": "meaningful",
        "conversation_scenario": "inside_joke",
        "relationship_confidence": "high",
    }
    assert inspection["addressing"] == {"address_mode": "quote", "quote": "true", "at": "false"}


def test_process_view_does_not_attribute_wait_time_to_zero_duration_markers() -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    view = traces.build_process_view(
        {
            "trace_id": "trace-duration",
            "outcome": "ok",
            "diagnosis_code": "ok",
            "stages": [
                {
                    "ts": 100.0,
                    "key": "vision_mode",
                    "label": "视觉路径",
                    "status": "info",
                    "detail": "mode=auto elapsed_ms=0",
                },
                {
                    "ts": 225.0,
                    "key": "semantic_frame_llm",
                    "label": "语义帧 LLM",
                    "status": "ok",
                    "detail": "intent=explanation elapsed_ms=7290",
                },
            ],
        }
    )

    assert view["items"][0]["duration_ms"] == 0
    assert view["items"][1]["duration_ms"] == 7290
    assert [item["key"] for item in view["summary"]["slow_stages"]] == ["semantic_frame_llm"]


def test_process_view_uses_explicit_stage_elapsed_without_changing_visible_detail() -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    view = traces.build_process_view(
        {
            "trace_id": "trace-explicit-duration",
            "stages": [
                {
                    "ts": 100.0,
                    "key": "outgoing_message",
                    "label": "发送消息",
                    "status": "ok",
                    "detail": "实际可见回复",
                    "elapsed_ms": 0,
                },
                {
                    "ts": 102.5,
                    "key": "post_send_bookkeeping",
                    "label": "发送后状态写入",
                    "status": "ok",
                    "detail": "elapsed_ms=2500",
                },
            ],
        }
    )

    assert view["items"][0]["detail"] == "实际可见回复"
    assert view["items"][0]["duration_ms"] == 0
    assert view["items"][1]["duration_ms"] == 2500


def test_process_view_keeps_legacy_schema_prepare_out_of_tool_and_network_duration() -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    view = traces.build_process_view(
        {
            "trace_id": "trace-legacy-schema-prepare",
            "stages": [
                {
                    "ts": 100.0,
                    "key": "tool_schema_prepare",
                    "label": "工具 Schema 兼容处理",
                    "status": "ok",
                    "detail": "tools=1/1 schema=abcdef123456",
                },
                {
                    "ts": 141.0,
                    "key": "provider_request",
                    "label": "Provider 请求",
                    "status": "error",
                    "detail": "http=400 code=provider_request_rejected",
                    "elapsed_ms": 9000,
                },
            ],
        }
    )

    assert view["items"][0]["category"] == "provider"
    assert view["items"][0]["duration_ms"] is None
    assert view["items"][1]["category"] == "provider"
    assert view["items"][1]["duration_ms"] == 9000
    assert [item["key"] for item in view["summary"]["slow_stages"]] == ["provider_request"]


def test_confirmed_latency_from_trigger_to_delivery(_db_tmp, monkeypatch) -> None:
    traces = load_personification_module("plugin.personification.core.reply_turn_trace")
    commit = load_personification_module("plugin.personification.handlers.reply_commit")
    services = load_personification_module("plugin.personification.webui.v2_services")
    state = {"_reply_received_monotonic": 10.0}
    with monkeypatch.context() as clock:
        clock.setattr(commit.time, "monotonic", lambda: 13.25)
        commit.mark_reply_delivery_complete(state)
        assert "reply_confirmed_latency_ms" not in state
        commit.mark_reply_delivery_confirmed(state)
        commit.mark_reply_delivery_complete(state)
    for status, value, expected in (("ok", state["reply_confirmed_latency_ms"], 3250),
                                    ("warn", 123, None), ("ok", None, None), ("ok", -1, None)):
        trace_id = traces.start_trace(detail={"source": "test"})
        traces.record_stage(trace_id=trace_id, key="delivery_complete", label="交付完成",
                            status=status, confirmed_latency_ms=value)
        trace = traces.get_trace(trace_id)
        assert services._confirmed_latency_ms(trace) == expected
