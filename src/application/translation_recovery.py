"""Bounded recovery shared by the editor engine and queue coordinator."""

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True, slots=True)
class RecoveryGroup:
    indices: tuple[int, ...]
    depth: int
    single_attempt: int = 0


def plan_recovery(
    failed_indices: Sequence[int], *, depth: int = 0, single_attempt: int = 0
) -> tuple[RecoveryGroup, ...]:
    """Split only unresolved rows; give each singleton two recovery attempts.

    Splitting is progress in strategy, so two empty large responses do not
    exhaust the retry allowance of rows that have not been tried individually.
    At depth three fan out to singletons. No threads, network or mutable state.
    """
    indices = tuple(sorted(set(failed_indices)))
    if not indices:
        return ()
    if len(indices) == 1:
        if single_attempt >= 2:
            return ()
        return (RecoveryGroup(indices, depth + 1, single_attempt + 1),)
    if depth >= 3:
        return tuple(RecoveryGroup((index,), depth + 1) for index in indices)
    middle = len(indices) // 2
    return (
        RecoveryGroup(indices[:middle], depth + 1),
        RecoveryGroup(indices[middle:], depth + 1),
    )
