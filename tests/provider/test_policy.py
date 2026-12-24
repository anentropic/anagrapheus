"""The call policy: what makes two calls the same call, and what must not."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast, override

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openrouter import OpenRouterProvider
from pydantic_ai.tools import ToolDefinition

from anagrapheus.provider import PinnedModel, SemanticCallPolicy

from .conftest import Counted, Rig, says

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from pydantic_ai.messages import ModelMessage
    from pydantic_ai.settings import ModelSettings

    from anagrapheus.timeline._canonical import Json
    from anagrapheus.timeline.pins import PinKey

POLICY = SemanticCallPolicy()
PARAMS = ModelRequestParameters()


def material(
    messages: Sequence[ModelMessage],
    model_id: str,
    parameters: ModelRequestParameters,
    settings: ModelSettings | None = None,
) -> Mapping[str, Json]:
    """The default policy's material, with no settings unless a test is about them."""
    return POLICY.material(messages, model_id, parameters, settings)


def test_two_identical_calls_a_moment_apart_are_one_call() -> None:
    """
    The failure that would make pinning useless while appearing to work.

    Every user, system and tool-return part carries a ``timestamp``. Left in the key,
    each call would be a fresh draw — reuse would never happen, nothing would raise,
    and the bill would be the only symptom.
    """
    first = material([ModelRequest(parts=[UserPromptPart(content="hi")])], "m", PARAMS)
    time.sleep(0.01)
    second = material([ModelRequest(parts=[UserPromptPart(content="hi")])], "m", PARAMS)

    assert first == second


def test_provider_assigned_ids_do_not_reach_the_key() -> None:
    """
    ``tool_call_id`` pairs a call with its return, and is assigned by the provider.

    The pairing survives as the order of the parts; the id itself differs between two
    runs of the same conversation, so keying on it would make every replay a miss.
    """
    call = ModelResponse(parts=[ToolCallPart("lookup", {"q": "x"}, tool_call_id="call_aaa")])
    same = ModelResponse(parts=[ToolCallPart("lookup", {"q": "x"}, tool_call_id="call_bbb")])

    assert material([call], "m", PARAMS) == material([same], "m", PARAMS)


def test_a_tool_return_keys_on_what_came_back() -> None:
    """The content is what the next draw is conditioned on; the ids and clock are not."""
    one = ModelRequest(parts=[ToolReturnPart("lookup", "Portugal", tool_call_id="a")])
    time.sleep(0.01)
    two = ModelRequest(parts=[ToolReturnPart("lookup", "Portugal", tool_call_id="b")])
    different = ModelRequest(parts=[ToolReturnPart("lookup", "Spain", tool_call_id="a")])

    assert material([one], "m", PARAMS) == material([two], "m", PARAMS)
    assert material([one], "m", PARAMS) != material([different], "m", PARAMS)


def test_the_model_identity_is_part_of_the_call() -> None:
    """Two models asked the same question are two draws, not one."""
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]

    assert material(messages, "one", PARAMS) != material(messages, "two", PARAMS)


def test_the_available_tools_are_part_of_the_call() -> None:
    """
    What the model may call changes what it draws, so the tool set belongs in the key.

    Not a subtlety: an agent that gains a tool can answer differently to the same
    prompt, and reusing the old answer would hide that.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    lookup = ToolDefinition(name="lookup", parameters_json_schema={"type": "object"})

    without = material(messages, "m", ModelRequestParameters())
    with_tool = material(messages, "m", ModelRequestParameters(function_tools=[lookup]))

    assert without != with_tool


def test_the_required_output_shape_is_part_of_the_call() -> None:
    """
    A schema the model is *told* to satisfy changes what it generates, so it is in.

    This is the one inclusion that looks like it might key on the interpretation, and
    it does not: the parsing done *after* the draw is never keyed on, because it is
    ``interpret``'s job and never reaches the material.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    answer = ToolDefinition(
        name="final_answer", parameters_json_schema={"type": "object", "required": ["city"]}
    )

    plain = material(messages, "m", ModelRequestParameters())
    structured = material(
        messages, "m", ModelRequestParameters(output_mode="tool", output_tools=[answer])
    )

    assert plain != structured


def test_an_application_policy_replaces_the_default(rig: Rig) -> None:
    """
    The application owns the canonicalization policy, and it means it.

    Here a policy that keys on the model alone makes two different prompts one call —
    absurd as a policy, and exactly the point: the library does not get a vote.
    """

    class OneCallOnly:
        def material(
            self, messages: object, model_id: str, parameters: object, settings: object
        ) -> dict[str, str]:
            return {"model": model_id}

    counted = Counted(says("Lisbon"))
    agent = Agent(model=PinnedModel(counted.model(), rig.ledger, policy=OneCallOnly()))

    agent.run_sync("where?")
    second = agent.run_sync("something else entirely?")

    assert counted.count == 1
    assert second.output == "Lisbon"


def test_an_unknown_part_kind_keeps_its_content() -> None:
    """
    The default reduces by *exclusion*, so a part type it has never seen still counts.

    An allow-list would silently drop a new kind's content from the key, making two
    different calls collide — the worse of the two failures, and the silent one.
    """
    text = material([ModelResponse(parts=[TextPart("a")])], "m", PARAMS)
    other = material([ModelResponse(parts=[TextPart("b")])], "m", PARAMS)

    assert text != other


@dataclass
class _Before:
    """A part as one release of the library shapes it."""

    content: str
    part_kind: str = "probe"


@dataclass
class _After:
    """The same part a release later: a new field at its default, and a private one."""

    content: str
    style: str = "plain"
    marks: list[str] = field(default_factory=lambda: list[str]())
    _telemetry: str = "anything"
    part_kind: str = "probe"


def test_a_field_added_at_its_default_does_not_change_the_key() -> None:
    """
    A library upgrade that changes nothing about the call changes no key.

    pydantic-ai adds fields to its parts and request parameters between releases, at a
    default that keeps the old behaviour, and private bookkeeping fields now and then.
    Dumped whole, each would re-key every call, and every recorded run would miss on
    replay after an upgrade that changed nothing the model is asked.
    """
    before = material([ModelRequest(parts=[cast("UserPromptPart", _Before("hi"))])], "m", PARAMS)
    after = material([ModelRequest(parts=[cast("UserPromptPart", _After("hi"))])], "m", PARAMS)

    assert before == after


def test_a_private_field_stays_out_of_the_key_whatever_it_holds() -> None:
    """Private bookkeeping (pydantic-ai's telemetry fields) is never keyed, set or not."""
    quiet = material([ModelRequest(parts=[cast("UserPromptPart", _After("hi"))])], "m", PARAMS)
    traced = material(
        [ModelRequest(parts=[cast("UserPromptPart", _After("hi", _telemetry="trace-123"))])],
        "m",
        PARAMS,
    )

    assert quiet == traced


@dataclass
class _Tagged:
    """A part holding a set, whose dumped order would otherwise be its hash order."""

    tags: set[str]
    part_kind: str = "tagged"


def test_a_set_is_keyed_in_sorted_order() -> None:
    """A set dumps in hash order, which differs between processes, so it is sorted."""
    tags = {f"tag-{n}" for n in range(32)}
    keyed = material([ModelRequest(parts=[cast("UserPromptPart", _Tagged(tags))])], "m", PARAMS)
    messages = cast("list[dict[str, list[dict[str, Json]]]]", keyed["messages"])

    assert messages[0]["parts"][0]["tags"] == sorted(tags)


def test_a_field_set_away_from_its_default_changes_the_key() -> None:
    """What was chosen is keyed: a new field set to anything but its default counts."""
    plain = material([ModelRequest(parts=[cast("UserPromptPart", _After("hi"))])], "m", PARAMS)
    styled = material(
        [ModelRequest(parts=[cast("UserPromptPart", _After("hi", style="terse"))])], "m", PARAMS
    )
    marked = material(
        [ModelRequest(parts=[cast("UserPromptPart", _After("hi", marks=["x"]))])], "m", PARAMS
    )

    assert len({str(plain), str(styled), str(marked)}) == 3


def test_a_part_kind_is_kept_at_its_default() -> None:
    """
    A part's kind is what tells one part type from another, so it stays in the key.

    Every part's ``part_kind`` is its default. Dropped like any other default field, a
    system prompt and a user prompt with the same words would be the same call.
    """
    said = material([ModelRequest(parts=[UserPromptPart(content="hi")])], "m", PARAMS)
    told = material([ModelRequest(parts=[SystemPromptPart(content="hi")])], "m", PARAMS)

    assert said != told


def test_a_tool_keys_on_the_options_set_on_it() -> None:
    """A tool's options at their default stay out of its key; one set away comes in."""
    plain = ToolDefinition(name="look", parameters_json_schema={"type": "object"})
    strict = ToolDefinition(name="look", parameters_json_schema={"type": "object"}, strict=True)

    def keyed(tool: ToolDefinition) -> dict[str, Json]:
        parameters = material([], "m", ModelRequestParameters(function_tools=[tool]))["parameters"]
        tools = cast("dict[str, list[dict[str, Json]]]", parameters)["function_tools"]
        return tools[0]

    assert "strict" not in keyed(plain)
    assert "sequential" not in keyed(plain)
    assert keyed(plain)["name"] == "look"
    assert keyed(strict)["strict"] is True


def test_a_tool_that_keeps_its_name_but_changes_contract_is_a_different_call() -> None:
    """
    Keying tools by name alone replays an answer produced under a different contract.

    The model is sent the description and the argument schema, not just the name, so a
    tool that keeps its name and changes its shape is a different question — and the
    stale answer would be about arguments the tool no longer takes.
    """
    before = ToolDefinition(
        name="lookup",
        parameters_json_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        description="search by query",
    )
    after = ToolDefinition(
        name="lookup",
        parameters_json_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        description="fetch by row number",
    )

    assert material([], "m", ModelRequestParameters(function_tools=[before])) != material(
        [], "m", ModelRequestParameters(function_tools=[after])
    )


def test_an_output_tool_that_changes_schema_is_a_different_call() -> None:
    """The same hazard on the output side: the answer's required shape is sent too."""
    before = ToolDefinition(name="final", parameters_json_schema={"required": ["city"]})
    after = ToolDefinition(name="final", parameters_json_schema={"required": ["country"]})

    assert material([], "m", ModelRequestParameters(output_tools=[before])) != material(
        [], "m", ModelRequestParameters(output_tools=[after])
    )


def test_capabilities_beyond_the_function_tools_are_keyed() -> None:
    """
    ``native_tools`` and tool visibility change what the model may do, so they count.

    Cherry-picking the fields to include is how they were missed; the default now
    reduces the parameters by *exclusion*, the same way it reduces message parts.
    """
    plain = material([], "m", ModelRequestParameters())
    hidden = material([], "m", ModelRequestParameters(revealed_tool_names={"a"}))
    thinking = material([], "m", ModelRequestParameters(allow_image_output=True))

    assert plain != hidden
    assert plain != thinking


def test_prompt_caching_does_not_change_the_key() -> None:
    """
    A cache hit serves the same prompt for less; the model is asked nothing different.

    Reducing by exclusion keys every field pydantic-ai adds, which is the safe default,
    but ``cache`` arrived between pydantic-ai 2.42 and 2.55 and re-keyed every committed
    corpus.
    """
    plain = material([], "m", ModelRequestParameters())
    cached = material([], "m", ModelRequestParameters(cache="1h"))

    assert plain == cached


def test_tool_order_does_not_change_the_key() -> None:
    """
    The same tools declared in another order are the same capability set.

    Worth pinning: reducing by exclusion means the whole parameters object is dumped,
    and a list preserves an order the model does not care about.
    """
    a = ToolDefinition(name="a", parameters_json_schema={"type": "object"})
    b = ToolDefinition(name="b", parameters_json_schema={"type": "object"})

    assert material([], "m", ModelRequestParameters(function_tools=[a, b])) == material(
        [], "m", ModelRequestParameters(function_tools=[b, a])
    )


def test_a_setting_that_changes_the_draw_changes_the_key() -> None:
    """
    A temperature change is a different draw; replaying the old answer would be a bug.

    A consumer who pinned across a settings change and got the earlier answer back
    would reasonably call that a bug in the default.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]

    cool = material(messages, "m", PARAMS, {"temperature": 0.2})
    warm = material(messages, "m", PARAMS, {"temperature": 0.9})

    assert cool != warm
    assert material(messages, "m", PARAMS, {"max_tokens": 10}) != material(messages, "m", PARAMS)


def test_a_setting_keyed_by_its_address_is_refused() -> None:
    """A default repr names a memory address, so the key would differ in every process."""

    class Opaque:
        pass

    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    settings = cast("ModelSettings", {"extra_body": {"client": Opaque()}})

    with pytest.raises(TypeError, match="memory address"):
        material(messages, "m", PARAMS, settings)


def test_a_setting_about_delivery_does_not() -> None:
    """
    Settings about how the call travels stay out of the key.

    A timeout or a deadline, how often the client retries, headers, a service tier and
    cache configuration change nothing about what is drawn, and neither does a
    provider's own prefixed cache setting.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    delivered = cast(
        "ModelSettings",
        {
            "timeout": 30,
            "request_timeout": 120.0,
            "first_event_timeout": 20.0,
            "max_retries": 0,
            "extra_headers": {"x-trace": "1"},
            "service_tier": "flex",
            "cache": True,
            "anthropic_cache_messages": True,
        },
    )

    assert material(messages, "m", PARAMS, delivered) == material(messages, "m", PARAMS)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("openai_service_tier", "flex"),
        ("anthropic_service_tier", "standard_only"),
        ("google_cloud_service_tier", "flex_only"),
    ],
)
def test_a_provider_service_tier_does_not_change_the_key(name: str, value: str) -> None:
    """A service tier is about delivery whichever provider's prefix it carries."""
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    tiered = cast("ModelSettings", {name: value, "temperature": 0.2})

    assert material(messages, "m", PARAMS, tiered) == material(
        messages, "m", PARAMS, {"temperature": 0.2}
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("openai_logprobs", True),
        ("openai_top_logprobs", 5),
        ("google_logprobs", True),
        ("google_top_logprobs", 5),
        ("xai_logprobs", True),
        ("xai_top_logprobs", 5),
        ("openai_continuous_usage_stats", True),
        ("openrouter_usage", {"include": True}),
    ],
)
def test_a_setting_that_reports_on_the_draw_still_changes_the_key(name: str, value: Json) -> None:
    """
    Token probabilities and usage accounting stay keyed.

    They do not change what is sampled, but they change the response: a pin recorded
    without them would answer a call that asked for them with nothing to report.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    reported = cast("ModelSettings", {name: value, "temperature": 0.2})

    assert material(messages, "m", PARAMS, reported) != material(
        messages, "m", PARAMS, {"temperature": 0.2}
    )


def test_storing_the_completion_still_changes_the_key() -> None:
    """
    ``openai_store`` stays keyed.

    Turning it off on the Responses API leaves earlier image-generation calls out of the
    history the model is sent, so the draw can differ.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    stored = cast("ModelSettings", {"openai_store": True})
    unstored = cast("ModelSettings", {"openai_store": False})

    assert material(messages, "m", PARAMS, stored) != material(messages, "m", PARAMS, unstored)


def test_no_draw_settings_keys_as_it_did_before_settings_were_keyed() -> None:
    """
    Material with nothing to say about settings has no ``settings`` entry at all.

    So every corpus recorded before settings joined the key still replays: a call made
    with no draw-changing settings builds the same key it always did.
    """
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]

    assert "settings" not in material(messages, "m", PARAMS, {"timeout": 5})
    assert "settings" not in material(messages, "m", PARAMS, {})


def test_the_model_own_settings_are_keyed_with_the_run_ones(rig: Rig) -> None:
    """
    A temperature set on the wrapped model is the same as one passed to the run.

    The key is built from the merge the draw is made with.
    """
    counted = Counted(says("Lisbon"))
    inner = FunctionModel(counted, settings={"temperature": 0.2})
    on_model = Agent(model=PinnedModel(inner, rig.ledger))
    on_run = Agent(model=PinnedModel(counted.model(), rig.ledger))

    on_model.run_sync("where?")
    on_run.run_sync("where?", model_settings={"temperature": 0.2})
    on_run.run_sync("where?", model_settings={"temperature": 0.9})

    assert counted.count == 2


@dataclass(frozen=True)
class Route:
    """
    One provider route, and where a caller would put a session or user id on it.

    ``settings`` builds the effective settings for a session id and an ``extra_body``
    value that changes the draw; each route carries the id the way its provider takes it.
    """

    model: Callable[[], Model]
    settings: Callable[[str, Json], ModelSettings]
    low: Json
    high: Json


ROUTES = {
    "anthropic": Route(
        model=lambda: AnthropicModel("claude-sonnet-4-5", provider=AnthropicProvider(api_key="x")),
        settings=lambda session, draw: cast(
            "ModelSettings",
            {
                "anthropic_metadata": {"user_id": session},
                "extra_body": {"metadata": {"user_id": session}, "thinking": draw},
            },
        ),
        low={"type": "enabled", "budget_tokens": 1024},
        high={"type": "enabled", "budget_tokens": 8192},
    ),
    "openai-chat": Route(
        model=lambda: OpenAIChatModel("gpt-5", provider=OpenAIProvider(api_key="x")),
        settings=lambda session, draw: cast(
            "ModelSettings",
            {
                "openai_user": session,
                "extra_body": {
                    "safety_identifier": session,
                    "prompt_cache_key": session,
                    "reasoning_effort": draw,
                },
            },
        ),
        low="low",
        high="high",
    ),
    "openai-responses": Route(
        model=lambda: OpenAIResponsesModel("gpt-5", provider=OpenAIProvider(api_key="x")),
        settings=lambda session, draw: cast(
            "ModelSettings",
            {
                "openai_user": session,
                "extra_body": {"user": session, "reasoning": {"effort": draw}},
            },
        ),
        low="low",
        high="high",
    ),
    "openrouter": Route(
        model=lambda: OpenRouterModel(
            "anthropic/claude-sonnet-4.5", provider=OpenRouterProvider(api_key="x")
        ),
        settings=lambda session, draw: cast(
            "ModelSettings",
            {
                "openai_user": session,
                "extra_body": {"session_id": session, "user": session, "reasoning": draw},
            },
        ),
        low={"effort": "low"},
        high={"effort": "high"},
    ),
}


def route_key(rig: Rig, route: Route, settings: ModelSettings) -> PinKey:
    """The pin key a real route's pinned model builds for one call with these settings."""
    pinned = PinnedModel(route.model(), rig.ledger)
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    return pinned._key(messages, settings, PARAMS)


@pytest.mark.parametrize("name", ROUTES)
def test_a_session_or_user_id_does_not_change_the_key(rig: Rig, name: str) -> None:
    """
    Two games sending different session ids ask the model the same thing.

    The id is derived per game or per session; in the key it would make every new
    session miss every pin, and nothing would say so.
    """
    route = ROUTES[name]

    one = route_key(rig, route, route.settings("game-1", route.low))
    two = route_key(rig, route, route.settings("game-2", route.low))

    assert one == two


@pytest.mark.parametrize("name", ROUTES)
def test_a_draw_changing_extra_body_still_changes_the_key(rig: Rig, name: str) -> None:
    """
    Only the identity keys leave ``extra_body``; reasoning settings riding there stay.

    Dropping ``extra_body`` whole would replay a low-effort answer for a high-effort call.
    """
    route = ROUTES[name]

    low = route_key(rig, route, route.settings("game-1", route.low))
    high = route_key(rig, route, route.settings("game-1", route.high))

    assert low != high


def test_an_extra_body_holding_only_a_session_id_keys_as_none() -> None:
    """A call that only adds a session id keys as the same call sent without one."""
    messages = [ModelRequest(parts=[UserPromptPart(content="hi")])]
    with_session = cast("ModelSettings", {"extra_body": {"session_id": "game-1"}})
    with_user = cast("ModelSettings", {"anthropic_metadata": {"user_id": "u"}})

    assert material(messages, "m", PARAMS, with_session) == material(messages, "m", PARAMS)
    assert material(messages, "m", PARAMS, with_user) == material(messages, "m", PARAMS)


def test_a_call_keys_as_the_model_prepares_it(rig: Rig) -> None:
    """
    An ``"auto"`` output mode keys as the mode the model resolves it to.

    pydantic-ai resolves it in the model on one release and in the agent on a later one,
    so the wrapper sees ``"auto"`` on the first and the resolved mode on the second. The
    model is sent the same request either way, so it is one call.
    """
    keys: list[PinKey] = []
    inner = FunctionModel(lambda _messages, _info: ModelResponse(parts=[TextPart("ok")]))
    pinned = PinnedModel(inner, rig.ledger, on_key=keys.append)
    output = ToolDefinition(name="final", parameters_json_schema={"type": "object"}, kind="output")
    auto = ModelRequestParameters(output_mode="auto", output_tools=[output])
    _, resolved = inner.prepare_request(None, auto)
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hi")])]

    for parameters in (auto, resolved):
        asyncio.run(pinned.request(messages, None, parameters))

    assert resolved.output_mode != "auto"
    assert keys[0] == keys[1]


def test_a_request_the_model_refuses_to_prepare_is_logged(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Preparing runs before the call is tracked, so its failure is logged where it happens."""

    class Refuses(FunctionModel):
        @override
        def prepare_request(
            self,
            model_settings: ModelSettings | None,
            model_request_parameters: ModelRequestParameters,
        ) -> tuple[ModelSettings | None, ModelRequestParameters]:
            raise ValueError("this model takes no such output")

    inner = Refuses(lambda _messages, _info: ModelResponse(parts=[TextPart("ok")]))
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hi")])]

    with pytest.raises(ValueError, match="no such output"):
        asyncio.run(PinnedModel(inner, rig.ledger).request(messages, None, PARAMS))

    assert "failed before it was sent: this model takes no such output" in caplog.text
