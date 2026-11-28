"""The result of asking Personyze what to show.

Deliberately a thin wrapper and not a parsed model. SPEC section 1 forbids
renaming or reshaping wire fields — an SDK that turns ``dismiss_actions`` into
``dismissals`` makes the wiki wrong for its own users — so the raw response stays
reachable as :attr:`Decisions.raw` and every accessor here is a view onto it.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .visitor_ids import parse_visitor_id

__all__ = ["Decisions"]

ActionId = Union[int, str]


def _id_key(value: Any) -> str:
    """Normalise an id for comparison.

    Action ids arrive as JSON numbers today, but ids also travel through config
    files, environment variables and URL segments as strings on the caller's
    side. ``decisions.has("88")`` matching ``{"id": 88}`` is what everyone means,
    and the alternative is a silent False that reads as "the user is in the
    control arm".
    """
    return str(value).strip()


class Decisions:
    """What the engine decided for one user at one decision point.

    Truthiness is "did I get anything to render": ``if decisions:`` is false for
    an empty result *and* for the empty result a failed call fails open with, so
    the fallback path is written once and covers both (SPEC section 5 — the page
    takes the same branch either way).

    The difference is still there for a caller who wants it - to show "the
    personalization is off" on a status page, or to skip the reports that would
    follow - as :attr:`error` and :attr:`failed`, as in the Node SDK. Without them
    a page could only find out through its own ``on_error`` bookkeeping.
    """

    __slots__ = ("raw", "error")

    def __init__(self, raw: Optional[Dict[str, Any]] = None, error: Optional[BaseException] = None) -> None:
        self.raw: Dict[str, Any] = raw if isinstance(raw, dict) else {}
        #: The failure the call absorbed, when it failed open; ``None`` otherwise.
        self.error: Optional[BaseException] = error

    @classmethod
    def empty(cls) -> "Decisions":
        """What a successful call with no match returns, and what a call with nothing to send does."""
        return cls({})

    @classmethod
    def failure(cls, error: BaseException) -> "Decisions":
        """The fail-open value: empty, carrying the error it absorbed."""
        return cls({}, error)

    @property
    def failed(self) -> bool:
        """True when the call failed and this is the empty result it failed open with."""
        return self.error is not None

    # -- wire fields -------------------------------------------------------

    @property
    def actions(self) -> List[Dict[str, Any]]:
        """What to show, verbatim: ``[{"id": 88, "data": {...}}, ...]``.

        The ``id`` is the contract with your own code; ``data`` carries per-user
        content when the action has any. A purely server-side test needs only the
        id.
        """
        value = self.raw.get("actions")
        return value if isinstance(value, list) else []

    @property
    def conditions(self) -> List[Dict[str, Any]]:
        """The campaigns currently matching this user, verbatim."""
        value = self.raw.get("conditions")
        return value if isinstance(value, list) else []

    @property
    def dismiss_actions(self) -> List[Any]:
        """Action ids that no longer apply — take them down if still showing."""
        value = self.raw.get("dismiss_actions")
        return value if isinstance(value, list) else []

    @property
    def dismiss_conditions(self) -> List[Any]:
        """Campaign ids that no longer apply."""
        value = self.raw.get("dismiss_conditions")
        return value if isinstance(value, list) else []

    @property
    def session_id(self) -> Optional[str]:
        """The updated session. The client has already stored it for you."""
        value = self.raw.get("session_id")
        return value if isinstance(value, str) else None

    @property
    def pz_visitor_id(self) -> Optional[str]:
        """Protocol 2: the visitor this call was recorded under, as its decimal text.

        Text at any width - a 64-bit id is past what a double holds. For an
        :class:`~personyze.AnonymousId` the client has already adopted it, with
        this answer's session; for your own id it is what the server made of it.
        ``None`` on a failed call.
        """
        return parse_visitor_id(self.raw.get("pz_visitor_id"))

    @property
    def id_bits(self) -> Optional[int]:
        """Protocol 2: 64 where the account mints 64-bit visitor ids, else 32 - the
        width the client mints its next guest at. ``None`` on a failed call."""
        value = self.raw.get("id_bits")
        return value if value in (32, 64) and not isinstance(value, bool) else None

    @property
    def cache_version(self) -> Optional[int]:
        """Bumps when account configuration changes.

        Usable to invalidate a cache of *action content*. Not a licence to cache
        decisions: those are per user and per Navigate (SPEC section 8).
        """
        value = self.raw.get("cache_version")
        return value if isinstance(value, int) else None

    # -- what A/B branches are written against -----------------------------

    def has(self, action_id: ActionId) -> bool:
        """True when this user should get ``action_id``.

        The whole server-side A/B test is this one predicate::

            if decisions.has(88): render_variant_b()
            else:                 render_default()

        False on a failed call, by design: the user gets the default arm rather
        than an error page. That is also why reporting ``executed`` matters — see
        :meth:`personyze.Client.report_executed`.
        """
        wanted = _id_key(action_id)
        return any(_id_key(a.get("id")) == wanted for a in self.actions if isinstance(a, dict))

    def action(self, action_id: ActionId) -> Optional[Dict[str, Any]]:
        """The full action entry, for when you need its ``data`` and not just the id."""
        wanted = _id_key(action_id)
        for entry in self.actions:
            if isinstance(entry, dict) and _id_key(entry.get("id")) == wanted:
                return entry
        return None

    def data_for(self, action_id: ActionId) -> Optional[Dict[str, Any]]:
        """The action's per-visitor content, if it carries any and the visitor got it."""
        entry = self.action(action_id)
        data = entry.get("data") if entry else None
        return data if isinstance(data, dict) else None

    def first_of(self, action_ids: Sequence[ActionId]) -> Optional[ActionId]:
        """The first of ``action_ids`` this visitor got, or ``None``.

        For the common shape where each arm of a test is its own action and
        exactly one of them fires::

            arm = decisions.first_of([88, 89])
            if arm == 88:   render_layout_a()
            elif arm == 89: render_layout_b()
            else:           render_default()   # control group, or the call failed
        """
        for action_id in action_ids:
            if self.has(action_id):
                return action_id
        return None

    @property
    def action_ids(self) -> Tuple[Any, ...]:
        """Ids only — handy for reporting every action you rendered in one loop."""
        return tuple(a.get("id") for a in self.actions if isinstance(a, dict))

    @property
    def condition_ids(self) -> Tuple[Any, ...]:
        return tuple(c.get("id") for c in self.conditions if isinstance(c, dict))

    # -- container protocol ------------------------------------------------

    def __bool__(self) -> bool:
        return bool(self.actions)

    def __len__(self) -> int:
        return len(self.actions)

    def __iter__(self) -> Iterator[Dict[str, Any]]:
        return iter(self.actions)

    def __contains__(self, action_id: object) -> bool:
        return self.has(action_id)  # type: ignore[arg-type]

    def __repr__(self) -> str:
        ids: Sequence[Any] = self.action_ids
        if self.error is not None:
            return "Decisions(failed: {0})".format(self.error)
        return "Decisions(actions={0!r}, dismiss_actions={1!r})".format(
            list(ids), list(self.dismiss_actions)
        )
