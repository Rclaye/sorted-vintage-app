"""The daily-shaped curve (T089, FR-022): quiet at the start of each cycle, busiest half-way.

rate(t) = base + (peak - base) * (1 - cos(2 pi t / cycle)) / 2, in tasks a second. Each simulated
person runs one task every SECONDS_PER_TASK on average, so people = rate * SECONDS_PER_TASK. A
task is one to five requests (a search, an item page, a checkout and its payment), so requests a
second are a few times the task rate.
"""

import math

SECONDS_PER_TASK = 5.0


def rate(t: float, base: float, peak: float, cycle_s: float) -> float:
    phase = (t % cycle_s) / cycle_s
    return base + (peak - base) * (1 - math.cos(2 * math.pi * phase)) / 2


def people(task_rate: float, fixed: int) -> int:
    """People to run for a task rate, never fewer than the fixed users (the restocking seller)."""
    return max(fixed + 1, fixed + math.ceil(task_rate * SECONDS_PER_TASK))
