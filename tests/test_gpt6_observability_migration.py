from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_manager import AiManager
from benchmarks.quality_cost_evaluator_v01 import QualityCostCase, evaluate
from config import Config
from services.cost_policy import CostPolicy
from services.gpt6_admin_diagnostics import _tier_rows
from services.production_baseline import ADMIN_READ_ONLY_SLASH_PATHS
from services.routing_metrics import RoutingMetric, RoutingTelemetry


def test_cost_policy_distinguishes_shared_luna_tiers(monkeypatch):
    monkeypatch.setenv("AI_COST_WEIGHT_FAST", "0.5")
    monkeypatch.setenv("AI_COST_WEIGHT_CHAT", "1.0")

    assert CostPolicy.model_weight(
        Config.FAST_MODEL,
        route="normal-chat",
        reasoning_effort="low",
    ) == 0.5
    assert CostPolicy.model_weight(
        Config.CHAT_MODEL,
        route="reasoning",
        reasoning_effort="medium",
    ) == 1.0
    # Ambiguous shared Luna calls must not silently under-estimate cost.
    assert CostPolicy.model_weight(Config.FAST_MODEL) == 1.0


def test_routing_telemetry_exposes_gpt6_three_tiers():
    telemetry = RoutingTelemetry()
    telemetry.emit(RoutingMetric(
        mode="production",
        source="jev",
        legacy_route="normal-chat",
        selected_route="normal-chat",
        model=Config.FAST_MODEL,
        reasoning_effort=Config.FAST_REASONING_EFFORT,
    ))
    telemetry.emit(RoutingMetric(
        mode="production",
        source="jev",
        legacy_route="reasoning",
        selected_route="reasoning",
        model=Config.CHAT_MODEL,
        reasoning_effort=Config.CHAT_REASONING_EFFORT,
    ))
    telemetry.emit(RoutingMetric(
        mode="production",
        source="jev",
        legacy_route="deep-reasoning",
        selected_route="deep-reasoning",
        model=Config.REASONING_MODEL,
        reasoning_effort=Config.DEEP_REASONING_EFFORT,
    ))

    summary = telemetry.summary()
    assert summary["by_tier"] == {
        "light": 1,
        "normal": 1,
        "advanced": 1,
        "unknown": 0,
    }
    assert summary["by_route"]["normal-chat"] == 1
    assert summary["by_route"]["reasoning"] == 1
    assert summary["by_route"]["deep-reasoning"] == 1


def test_dashboard_rows_use_tiers_not_model_names():
    rows = _tier_rows({
        "requests": 10,
        "by_tier": {"light": 5, "normal": 3, "advanced": 2},
    })
    assert rows[0][:4] == ("LIGHT", "gpt-6-luna / low", 5, 50.0)
    assert rows[1][:4] == ("NORMAL", "gpt-6-luna / medium", 3, 30.0)
    assert rows[2][:4] == ("ADVANCED", "gpt-6-luna / high", 2, 20.0)


def test_admin_diagnostic_baseline_uses_real_dashboard_name():
    assert "/admin ai_usagedashboard" in ADMIN_READ_ONLY_SLASH_PATHS
    assert "/admin ai_cost" not in ADMIN_READ_ONLY_SLASH_PATHS


def test_quality_cost_evaluator_distinguishes_luna_effort():
    result = evaluate(QualityCostCase(
        expected_model="gpt-6-luna",
        actual_model="gpt-6-luna",
        expected_reasoning_effort="high",
        actual_reasoning_effort="low",
        completed=True,
        latency_ms=100,
        cost_units=1.0,
    ))
    assert result.route_match is False


@pytest.mark.asyncio
async def test_admin_runtime_registers_gpt6_dashboard_callback():
    from discord import app_commands
    from cogs import admin

    tree = SimpleNamespace(add_command=lambda group: registered.append(group))
    registered: list[app_commands.Group] = []
    await admin.setup(SimpleNamespace(tree=tree, ai=SimpleNamespace()))
    dashboard = registered[0].get_command("ai_usagedashboard")
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))

    await dashboard.callback(dashboard.binding, interaction)

    response = interaction.response.send_message.await_args.kwargs
    assert response["ephemeral"] is True
    fields = {field.name: field.value for field in response["embed"].fields}
    assert "gpt-6-luna" in str(fields)
    assert "ADVANCED" in str(fields)
    assert "Terra" not in str(fields)


def test_usage_telemetry_counts_all_three_luna_effort_tiers():
    from services.cost_telemetry import CostTelemetry, UsageEvent

    metrics = CostTelemetry()
    for route, effort in (
        ("normal-chat", "low"),
        ("reasoning", "medium"),
        ("deep-reasoning", "high"),
    ):
        metrics.record(UsageEvent(
            model=Config.FAST_MODEL,
            route=route,
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            reasoning_effort=effort,
        ))
    summary = metrics.summary()
    assert summary["luna"] == 3
    assert summary["luna_rate"] == 100.0
    assert summary["luna_low"] == 1
    assert summary["luna_medium"] == 1
    assert summary["luna_high"] == 1
    assert summary["advanced"] == 1
    assert summary["advanced_rate"] == round(100 / 3, 1)


def test_route_is_authoritative_over_historical_effort_labels():
    assert CostPolicy.model_weight(
        Config.FAST_MODEL, route="reasoning", reasoning_effort="high"
    ) == 1.0
    assert CostPolicy.model_weight(
        Config.FAST_MODEL, route="deep-reasoning", reasoning_effort="medium"
    ) == 3.0
    assert RoutingTelemetry.tier_for_event({
        "selected_route": "reasoning",
        "reasoning_effort": "high",
        "model": Config.FAST_MODEL,
    }) == "normal"


@pytest.mark.asyncio
async def test_specialist_usage_tier_follows_actual_reasoning_effort():
    ai = AiManager.__new__(AiManager)
    ai.executor = AsyncMock()

    await ai.summarize(["短い発言"])
    await ai.translate("複雑な表現規制の論点", "English")
    await ai.define_word("言論の自由")

    usage = [
        (call.kwargs["feature"], call.kwargs["reasoning_effort"],
         RoutingTelemetry.tier_for_event({
             "selected_route": call.kwargs["route"],
             "reasoning_effort": call.kwargs["reasoning_effort"],
         }))
        for call in ai.executor.generate.await_args_list
    ]
    assert usage == [
        ("summary", "medium", "normal"),
        ("translation", "low", "light"),
        ("definition", "low", "light"),
    ]
