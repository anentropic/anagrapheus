"""
What counts as "the same model call".

This is the whole design, and the rule is unusually specific: **hash only what consumes
the entropy** — for a model call, *"the semantic identity of the call, never the
serialized request shape and never how you intend to parse the response."* Both naive
options fail. Key on the entire request and re-framing a decision re-rolls it; key on
the draw alone while letting the caller see the raw and a threshold can be fitted to a
result already seen.

The canonicalization policy is **the application's** — the library owns the mechanism,
the domain owns what "same" means. So :class:`CallPolicy` is a Protocol with a working
default, the same arrangement identity's vocabulary and beliefs' predicate registry both
take.

**What the default excludes, and why it must.** pydantic-ai's message parts carry
`timestamp` on every user, system and tool-return part; `id`, `provider_name` and
`provider_details` on text and tool-call parts; and a provider-assigned `tool_call_id`
pairing a call with its return. None of those is part of what the model is being asked.
Leaving them in would give every call a fresh key — pinning would appear to work,
reuse would never happen, and the failure would be silent and expensive.

Dropping `tool_call_id` is the one that deserves a note: it *does* carry information —
which return answers which call — but that pairing is already implied by the order of
the parts, and the id itself is assigned by the provider and differs between two runs
of the same conversation.

**Settings are in the key, less the ones about delivery.** A temperature, a token limit,
a forced ``tool_choice`` or a thinking level each change what is drawn, and a consumer
who pinned across such a change and got the old answer back would rightly call that a
bug. A timeout, extra headers, a service tier and prompt-cache configuration change
how the request travels and nothing about the draw, so they stay out. When nothing
survives the reduction the material has no ``settings`` entry at all, so a call made
with no draw-changing settings keys exactly as it did before settings were keyed.

**Who is asking is not what is asked.** A provider's end-user id, session id or
cache-affinity id names the conversation or the person behind it, so that the provider
can route the request to a warm cache or watch for abuse. It is typically derived per
game or per session, and left in the key it would give every new session fresh keys:
a recorded run replayed under a new session id would miss every call, silently. So
``openai_user``, the ``user_id`` in ``anthropic_metadata``, and the identity keys a
caller sends inside ``extra_body`` (OpenRouter's ``session_id``, OpenAI's ``user``,
``safety_identifier`` and ``prompt_cache_key``, and the ``user_id`` in a ``metadata``
object) are dropped. The rest of ``extra_body`` stays in the key, because draw-changing
settings ride there too: OpenRouter reasoning, Anthropic ``thinking``, a sampling
parameter the provider's typed settings do not cover yet.

**A library upgrade alone changes no key.** pydantic-ai adds fields to its parts and
request parameters between releases, nearly always at a default that keeps the old
behaviour, and a private bookkeeping field now and then. Dumped whole, each one would
change the key of every call, so every recorded run would miss on replay after an
upgrade that changed nothing about what the model is asked. So a field whose name
starts with ``_`` is dropped, and so is a field at its declared default: a key records
what was *chosen*, not what was left alone. A field set to anything else stays, and a
new one set away from its default changes the key, as it should. The discriminators
(``kind`` and the ``*_kind`` fields that have a value by default, such as ``part_kind``)
are kept even at their default, since they are what tells one part type from another.

The price is narrow and named: if pydantic-ai changes a field's default, a call made at
the old default and one made at the new default key alike across that upgrade. Within
one installed version a default is fixed, so the ledger never confuses two calls; only a
replay across the upgrade can return an answer drawn under the old default.
"""

# Design: note 04; upstream agent-core doc 00 §4a, §4c.

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol, cast

from pydantic_core import to_jsonable_python

from anagrapheus.timeline._canonical import canonical_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic_ai.messages import ModelMessage
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.settings import ModelSettings

    from anagrapheus.timeline._canonical import Json

__all__ = ["CallPolicy", "SemanticCallPolicy"]

#: What a repr that names an object's memory address contains: ``<Foo object at 0x7f...>``,
#: ``<function f at 0x7f...>`` and the like.
_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


def _keyable_repr(value: object) -> str:
    """
    The ``fallback`` for key material that JSON cannot hold: the value's repr.

    Refuses a repr that names a memory address, since that differs in every process:
    a key built from it would never match on replay, and the miss would say nothing
    about why.

    Raises:
        TypeError: ``value``'s repr names its memory address.
    """
    text = repr(value)
    if _ADDRESS.search(text):
        raise TypeError(
            f"cannot key a pin on {type(value).__qualname__}: its repr names its memory "
            "address, which differs in every process; give it a __repr__ that states its "
            "value, or pass something JSON can hold"
        )
    return text


#: Part fields that vary between two calls that are the same call.
_VOLATILE = frozenset(
    {"timestamp", "id", "tool_call_id", "provider_name", "provider_details", "metadata"}
)

#: Request parameters about how the call is delivered, not what the model is asked.
#: ``cache`` is prompt-caching configuration: the same prompt drawn with or without a
#: cache hit is the same draw.
_DELIVERY = frozenset({"cache"})

#: Settings about how the call is delivered, not what is drawn. Provider-prefixed
#: prompt-cache settings (``anthropic_cache_messages`` and the like) and service tiers
#: (``openai_service_tier``, ``anthropic_service_tier`` and the like) are dropped by
#: :func:`_delivers` as well, so a new one does not need adding here.
#: ``request_timeout`` and ``first_event_timeout`` are deadlines and ``max_retries`` how
#: often the provider's client tries again: none of them changes what one attempt draws.
_DELIVERY_SETTINGS = frozenset(
    {
        "timeout",
        "request_timeout",
        "first_event_timeout",
        "max_retries",
        "extra_headers",
        "service_tier",
        "cache",
    }
)

#: Settings that name the end user or session behind a call. ``openai_user`` is OpenAI's
#: end-user id, sent on the OpenAI and OpenRouter routes alike.
_IDENTITY_SETTINGS = frozenset({"openai_user"})

#: ``extra_body`` keys that name the session or end user. ``session_id`` is OpenRouter's
#: provider-affinity id; ``user``, ``safety_identifier`` and ``prompt_cache_key`` are the
#: OpenAI request fields for the end user and for cache routing.
_IDENTITY_BODY_KEYS = frozenset({"session_id", "user", "safety_identifier", "prompt_cache_key"})

#: Where a metadata object carries the end-user id: Anthropic's ``metadata.user_id``, set
#: through the ``anthropic_metadata`` setting or as ``metadata`` inside ``extra_body``.
_METADATA_SETTINGS = frozenset({"anthropic_metadata"})
_IDENTITY_METADATA_KEYS = frozenset({"user_id"})


class CallPolicy(Protocol):
    """
    Reduces a model call to the material its pin key is built from.

    Implement this to say what your domain means by "the same call". A policy that
    includes too much makes every call a fresh draw and pinning does nothing; one that
    includes too little makes two genuinely different calls share an answer. Neither
    failure announces itself, which is why the decision is explicit rather than
    inferred.
    """

    def material(
        self,
        messages: Sequence[ModelMessage],
        model_id: str,
        parameters: ModelRequestParameters,
        settings: ModelSettings | None,
    ) -> Mapping[str, Json]:
        """
        The key material for this call — structured data, never prose.

        ``settings`` are the effective ones, the wrapped model's own merged with the
        run's, because those are what the draw is made with.
        """
        ...


class SemanticCallPolicy:
    """
    The default: what the model is being asked, and nothing about the asking.

    Keeps the conversation's semantic content, the model's identity, the shape the
    answer is required to take, and the settings that change the draw — because each
    of those changes what is drawn. Drops everything in :data:`_VOLATILE`, which
    changes between two runs of an identical call, the settings that only change how
    it is delivered, and the fields nobody set: private ones and those at their default.

    The **output shape is included** deliberately, and it is the one inclusion that
    looks like it might break the rule "never how you intend to parse the response". It
    does not: a required output schema is sent *to* the model and changes what it
    generates, so it consumes entropy. What the rule forbids is keying on the parsing
    you will do *after* the draw, which is what ``interpret`` handles and what never
    reaches this material.
    """

    def material(
        self,
        messages: Sequence[ModelMessage],
        model_id: str,
        parameters: ModelRequestParameters,
        settings: ModelSettings | None,
    ) -> Mapping[str, Json]:
        """The key material for this call — structured data, never prose."""
        material: dict[str, Json] = {
            "model": model_id,
            "messages": [self._message(message) for message in messages],
            "parameters": self._parameters(parameters),
        }
        if drawn := self._settings(settings):
            material["settings"] = drawn
        return material

    def _message(self, message: ModelMessage) -> Json:
        """One message reduced to its parts' semantic content."""
        return {
            "kind": message.kind,
            "parts": [self._part(part) for part in message.parts],
        }

    def _part(self, part: object) -> Json:
        """
        One part with its volatile fields removed.

        Reducing by *exclusion* rather than by listing the fields of each known part
        type: pydantic-ai adds part kinds between releases, and a policy that
        allow-listed them would silently drop a new one's content from the key —
        making two different calls collide, which is the worse of the two failures.
        """
        dumped = _chosen(part, cast("Json", to_jsonable_python(part)))
        if not isinstance(dumped, dict):
            return dumped
        return {key: value for key, value in dumped.items() if key not in _VOLATILE}

    def _parameters(self, parameters: ModelRequestParameters) -> Json:
        """
        Everything the model is told it may do and must produce.

        Reduced by **exclusion**, like the message parts and for the stronger version of
        the same reason. An earlier draft named the fields it thought mattered — the
        tool names and the output mode — and got it wrong twice over: a tool that kept
        its name while changing its description or argument schema shared a key with the
        old contract, and whole fields (native tools, tool visibility, the instructions)
        were missing outright. Both failures replay an answer produced under different
        terms, and neither says anything.

        Tool lists are sorted by name, because declaring the same capabilities in
        another order is the same capability set and the model is not told the order.
        The fields in :data:`_DELIVERY` are dropped: they change how the request travels,
        not what is drawn.
        """
        dumped = _chosen(
            parameters, cast("Json", to_jsonable_python(parameters, fallback=_keyable_repr))
        )
        if not isinstance(dumped, dict):
            return dumped
        return {
            key: self._ordered(key, value) for key, value in dumped.items() if key not in _DELIVERY
        }

    @staticmethod
    def _settings(settings: ModelSettings | None) -> dict[str, Json]:
        """
        The settings that change what is drawn.

        Reduced by **exclusion** for the reason everything else here is: a setting
        pydantic-ai adds later, or a provider-specific one, is kept unless it is known
        to be about delivery. Keeping one too many costs a redraw; dropping one that
        mattered replays an answer drawn under different terms, and says nothing.

        Identity ids are removed from inside ``extra_body`` and metadata objects rather
        than dropping those settings whole, since ``extra_body`` also carries settings
        that change the draw. A setting left empty by that removal is dropped, so a call
        that sends only a session id keys as one that sends nothing.
        """
        if not settings:
            return {}
        dumped = cast("Json", to_jsonable_python(settings, fallback=_keyable_repr))
        if not isinstance(dumped, dict):
            return {}
        drawn: dict[str, Json] = {}
        for key, value in dumped.items():
            if _delivers(key):
                continue
            if key == "extra_body":
                value = _without_identity(value, _IDENTITY_BODY_KEYS)
                if isinstance(value, dict) and "metadata" in value:
                    metadata = _without_identity(value["metadata"], _IDENTITY_METADATA_KEYS)
                    value = {k: v for k, v in value.items() if k != "metadata"}
                    if metadata != {}:
                        value["metadata"] = metadata
            elif key in _METADATA_SETTINGS:
                value = _without_identity(value, _IDENTITY_METADATA_KEYS)
            if value != {}:
                drawn[key] = value
        return drawn

    @staticmethod
    def _ordered(field: str, value: Json) -> Json:
        """Sort a list of tool definitions by name; leave everything else alone."""
        if not field.endswith("tools") or not isinstance(value, list):
            return value
        if not all(isinstance(item, dict) and "name" in item for item in value):
            return value
        return sorted(value, key=lambda item: str(cast("dict[str, Json]", item)["name"]))


def _delivers(setting: str) -> bool:
    """
    Whether a setting changes only how the call travels — including any cache one.

    A service tier counts, whichever provider prefixes it, and so does a setting that
    only names the user or session behind the call. A setting that asks for more to be
    reported, such as token probabilities or usage accounting, does not: the pinned
    response would lack what a later call asked for.
    """
    return (
        setting in _DELIVERY_SETTINGS
        or setting in _IDENTITY_SETTINGS
        or setting.endswith("service_tier")
        or "cache" in setting.split("_")
    )


def _chosen(value: object, dumped: Json) -> Json:
    """
    ``dumped`` less what nobody chose: private fields, and fields at their default.

    Walks the object beside its dump, so the dump stays pydantic's own serialization and
    only whole fields leave it. A key in the dump that is not a dataclass field (a
    computed one, say) is kept. Sets are sorted, since their dumped order is the order
    of their hashes and so differs between two processes.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        if not isinstance(dumped, dict):
            return dumped
        declared = {field.name: field for field in dataclasses.fields(value)}
        kept: dict[str, Json] = {}
        for key, item in dumped.items():
            field = declared.get(key)
            if field is None:
                kept[key] = item
                continue
            if key.startswith("_"):
                continue
            own = getattr(value, key)
            if not _discriminates(field) and _at_default(field, own):
                continue
            kept[key] = _chosen(own, item)
        return kept
    if isinstance(value, Mapping) and isinstance(dumped, dict):
        held = cast("Mapping[object, object]", value)
        by_key = {str(key): item for key, item in held.items()}
        return {
            key: _chosen(by_key[key], item) if key in by_key else item
            for key, item in dumped.items()
        }
    if isinstance(value, (set, frozenset)) and isinstance(dumped, list):
        return sorted(dumped, key=canonical_json)
    if isinstance(value, (list, tuple)) and isinstance(dumped, list):
        items = cast("list[object] | tuple[object, ...]", value)
        if len(items) == len(dumped):
            return [_chosen(own, item) for own, item in zip(items, dumped, strict=True)]
    return dumped


def _discriminates(field: dataclasses.Field[object]) -> bool:
    """
    Whether a field names what kind of thing this is, so it stays at its default.

    A discriminator always has a value (``part_kind="user-prompt"``), so a ``*_kind``
    field that defaults to ``None`` is an option like any other and goes when unset.
    """
    named = field.name == "kind" or field.name.endswith("_kind")
    return named and field.default is not None


def _at_default(field: dataclasses.Field[object], value: object) -> bool:
    """Whether a field holds its declared default, or what its default factory makes."""
    if field.default is not dataclasses.MISSING:
        default = field.default
    elif field.default_factory is not dataclasses.MISSING:
        default = field.default_factory()
    else:
        return False
    try:
        return bool(value == default)
    except Exception:  # noqa: BLE001 - a value that can't be compared is kept, not dropped
        return False


def _without_identity(value: Json, keys: frozenset[str]) -> Json:
    """A JSON object with the given identity keys removed; anything else unchanged."""
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key not in keys}
