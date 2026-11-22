"""活跃加权抽取。

``active_days > 0`` 时，按 ``active_ratio`` 的概率优先从「近 N 天说过话」的
群友里抽，其余概率抽不活跃的；任一池为空时自动降级到另一池，不会抽空。
"""

import random
import time


def split_by_activity(candidates: list[dict], active_days: int) -> tuple[list[dict], list[dict]]:
    if active_days <= 0:
        return list(candidates), []
    cutoff = time.time() - active_days * 86400
    active: list[dict] = []
    inactive: list[dict] = []
    for candidate in candidates:
        last_active = candidate.get("last_active")
        if last_active and last_active >= cutoff:
            active.append(candidate)
        else:
            inactive.append(candidate)
    return active, inactive


def pick(candidates: list[dict], *, active_days: int = 0, active_ratio: int = 90) -> dict | None:
    candidates = [item for item in candidates if item.get("user_id")]
    if not candidates:
        return None

    active_days = max(0, int(active_days or 0))
    ratio = min(100, max(0, int(active_ratio if active_ratio is not None else 90)))

    if active_days <= 0 or ratio <= 0:
        return random.choice(candidates)

    active, inactive = split_by_activity(candidates, active_days)
    if not active:
        return random.choice(inactive)
    if not inactive:
        return random.choice(active)
    if ratio >= 100:
        return random.choice(active)
    return random.choice(active) if random.random() * 100 < ratio else random.choice(inactive)


def describe_pool(candidates: list[dict], active_days: int) -> str:
    active, inactive = split_by_activity(candidates, active_days)
    if active_days <= 0:
        return f"候选 {len(candidates)} 人"
    return f"候选 {len(candidates)} 人（活跃 {len(active)} / 不活跃 {len(inactive)}）"
