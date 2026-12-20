"""活跃加权抽取。

``active_days > 0`` 时，按 ``active_ratio`` 的概率优先从「近 N 天说过话」的
群友里抽，其余概率抽不活跃的；任一池为空时自动降级到另一池，不会抽空。

新用户首次抽卡时，还可以按 ``linked_ratio`` 的概率优先抽「今天已经被别人抽中
过的人」，从而把分散的小关系网连接起来。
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


def pick(
    candidates: list[dict],
    *,
    active_days: int = 0,
    active_ratio: int = 90,
    linked_candidates: list[dict] | None = None,
    fallback_candidates: list[dict] | None = None,
    linked_ratio: int = 0,
    use_link_bias: bool = True,
    rng=None,
) -> dict | None:
    """按三层概率抽取目标。

    1. 新用户首次抽卡时，按 ``linked_ratio`` 优先抽取今天已经被抽中的人；
    2. 未命中连结池时，按 ``active_ratio`` 在活跃/不活跃群友之间选择；
    3. 任一池为空时自动回退到另一个池。
    """
    rng = rng or random
    candidates = [item for item in candidates if item.get("user_id")]
    if not candidates:
        return None

    normal_pool = (
        [item for item in fallback_candidates if item.get("user_id")]
        if fallback_candidates is not None
        else candidates
    )
    if not normal_pool:
        normal_pool = candidates

    active_days = max(0, int(active_days or 0))
    ratio = min(100, max(0, int(active_ratio if active_ratio is not None else 90)))
    link_ratio = min(100, max(0, int(linked_ratio if linked_ratio is not None else 0)))

    if use_link_bias and link_ratio > 0 and linked_candidates:
        candidate_ids = {str(item.get("user_id")) for item in candidates}
        linked_pool = [
            item
            for item in linked_candidates
            if item.get("user_id") and str(item.get("user_id")) in candidate_ids
        ]
        if linked_pool and rng.random() * 100 < link_ratio:
            return rng.choice(linked_pool)

    if active_days <= 0 or ratio <= 0:
        return rng.choice(normal_pool)

    active, inactive = split_by_activity(normal_pool, active_days)
    if not active:
        return rng.choice(inactive)
    if not inactive:
        return rng.choice(active)
    if ratio >= 100:
        return rng.choice(active)
    return rng.choice(active) if rng.random() * 100 < ratio else rng.choice(inactive)


def describe_pool(candidates: list[dict], active_days: int) -> str:
    active, inactive = split_by_activity(candidates, active_days)
    if active_days <= 0:
        return f"候选 {len(candidates)} 人"
    return f"候选 {len(candidates)} 人（活跃 {len(active)} / 不活跃 {len(inactive)}）"
