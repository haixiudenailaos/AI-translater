"""Queue configuration shared by the UI and scheduler without runtime imports."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class QueuePolicy:
    """Global provider limits and batch sizing for the translation queue."""

    max_in_flight_requests: int = 2
    hard_request_cap: int = 4
    max_active_tasks: int = 4
    per_task_soft_limit: int = 1
    target_batch_input_tokens: int = 6000
    max_batch_input_tokens: int = 16000
    max_batch_lines: int = 80
    min_batch_input_tokens: int = 1000
    adaptive_concurrency: bool = True
    rpm_limit: int = 0
    tpm_limit: int = 0
