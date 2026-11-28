"""Framework glue.

Nothing in here is required to use the SDK, and nothing in here abstracts over
it: the only thing these modules do is wire a :class:`~personyze.Client` to the
framework's own session, because that wiring is the part people get wrong and
the part with real consequences (a lost ``session_id`` re-buckets the user).

Each module imports its framework lazily, so ``import personyze`` stays
dependency-free.
"""
