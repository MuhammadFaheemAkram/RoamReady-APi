"""
Limits for query parameters that reach SQL (from DevJourney's Phase 8).

PostgreSQL's BIGINT stops at 2^63 - 1; Python's int never stops. Without an
upper bound, ?before=9223372036854775808 passed validation and asyncpg
refused to send it: a 500 instead of a 422 (found by Schemathesis). Every
integer query parameter compared with a BIGINT column gets `le=BIGINT_MAX`.
(Kotlin's Long and Swift's Int64 have the same limit, so no real app ever
sends more.)
"""

BIGINT_MAX = 2**63 - 1
