"""Pure shared token accounting, independent of prompt assembly."""
from typing import Any, Dict, List

from kitt.domain.token_estimator import CalibratedTokenEstimator


class TokenCounter:
    """Shared host token accounting over the calibrated estimator."""

    estimator = CalibratedTokenEstimator()

    @staticmethod
    def count_tokens(text: str, num_messages: int = 0) -> int:
        if not text:
            return 0
        overhead = num_messages * 3 if num_messages > 0 else 0
        return TokenCounter.estimator.count_text(text).count + overhead

    @staticmethod
    def count_messages(messages: List[Dict[str, Any]]) -> Any:
        return TokenCounter.estimator.count_messages(messages)
