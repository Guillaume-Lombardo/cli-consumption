"""Stored model-call ownership order from ADR 0010."""

# Timestamp comes first (nulls last), then these columns. Both SQL readers use
# binary ordering for text columns.
REPLICA_TIE_BREAKERS = ("conversation_id", "sequence", "id")
