"""Deterministic puzzle-book generation for KDP large-print activity books.

No LLM calls, no network access, no external services. Everything here is
plain algorithmic Python driven by a single seeded random.Random instance,
so the same seed always produces the same book, byte for byte.
"""

from __future__ import annotations
