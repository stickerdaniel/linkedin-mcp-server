"""How page predicates are polled.

``wait_for_function`` re-runs its predicate on ``requestAnimationFrame`` by
default. The page in a window that never opens (``hidden_target.py``) is never
drawn, so it gets no animation frames: measured on macOS in December 2026, zero
callbacks in a second while ``document.visibilityState`` still reads
``visible``. The predicate then runs once, when the wait starts, and the wait
times out even after the page reaches the state it waits for. The message
composer was the visible case: ``send_message`` answered ``composer_unavailable``
for a composer that the same predicate called valid a moment later (#1559).

A fixed interval does not depend on drawing, so every ``wait_for_function``
passes this.
"""

#: Milliseconds between predicate runs in ``wait_for_function``.
WAIT_POLLING_MS = 100
