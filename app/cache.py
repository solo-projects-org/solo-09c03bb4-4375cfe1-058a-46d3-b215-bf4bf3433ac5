"""按「卷型 × 公共题组」缓存已取得的累计人数。

缓存单元 ``GroupSnapshot`` 保存某一 ``(paper, group_key)`` 在某个数据版本
（``group_versions.rev``）下、总分 0..150 的累计人数数组 ``cum``：

    cum[x] = 该组中总分 <= x 的考生人数
    cum[150] = 该组样本人数

试算时并不盲目相信缓存：每个试算在同一只读快照事务内先取回各所需组的
``rev``，只有 ``rev`` 与缓存标记一致时才复用累计人数、跳过
``score_summary`` 明细查询；``rev`` 变化（录分/更正已提交）或首次访问时，
才在同一快照内重读该组汇总明细并重建快照。

写事务会在同一事务里为受影响的 ``(卷, 组)`` 递增 ``rev``：
- 普通录分：新位置一个键；
- 同卷同组改分：同一个键（汇总格移动，分布变化）；
- 跨卷更正：旧卷键与新卷键都递增；
- 跨组更正：旧公共题组键与新公共题组键都递增；
- 更正失败整体回滚，``rev`` 与汇总都回到原状态，缓存继续沿用原分布。

进程内缓存本身不被写路径直接修改，因此不存在「提交前失效导致回填旧数据」
或「失败后缓存被污染」的窗口；跨进程/多 worker 部署时也由 ``rev`` 核对兜底。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

from .config import SCORE_MAX, SCORE_MIN


@dataclass(frozen=True)
class GroupSnapshot:
    """一个 (卷型, 公共题组) 在指定 rev 下的累计人数快照。"""

    rev: int | None
    cum: tuple[int, ...]  # 长度 SCORE_MAX + 1，下标即总分

    @property
    def total(self) -> int:
        """组样本人数（总分 <= 150 的累计）。"""
        return self.cum[SCORE_MAX]

    def below_or_equal(self, score: int) -> int:
        """组内总分 <= score 的人数。"""
        return self.cum[score]


def build_cumulative(dist: dict[int, int]) -> tuple[int, ...]:
    """把 ``总分 -> 人数`` 的稀疏汇总明细展开为 0..150 累计人数数组。"""
    cum = [0] * (SCORE_MAX + 1)
    running = 0
    for score in range(SCORE_MIN, SCORE_MAX + 1):
        running += int(dist.get(score, 0))
        cum[score] = running
    return tuple(cum)


class DistributionCache:
    """线程安全的 ``(paper, group_key) -> GroupSnapshot`` 进程内缓存。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], GroupSnapshot] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: tuple[str, str], rev: int | None) -> GroupSnapshot | None:
        """返回 rev 匹配的缓存快照；未命中或版本不一致返回 None。"""
        with self._lock:
            snapshot = self._entries.get(key)
            if snapshot is not None and snapshot.rev == rev:
                self.hits += 1
                return snapshot
            self.misses += 1
            return None

    def put(self, key: tuple[str, str], snapshot: GroupSnapshot) -> None:
        with self._lock:
            self._entries[key] = snapshot

    def clear(self) -> None:
        """清空缓存与计数（建库/测试重建库时调用）。"""
        with self._lock:
            self._entries.clear()
            self.hits = 0
            self.misses = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"hits": self.hits, "misses": self.misses, "entries": len(self._entries)}


# 进程级单例：FastAPI 同步端点跑在线程池中，多试算线程共享同一缓存。
group_cache = DistributionCache()
