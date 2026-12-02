"""换算核心：组占比加权的等百分位（累计占比）换算。

组 = 公共题得分组合。参考人群给出每个组的人数 w_g，组占比 = w_g / Σw。
每卷的总分分布按组分别统计，再以组占比加权得到整卷累计分布：

    F_paper(x) = Σ_g (w_g / W) * (组 g 中总分 ≤ x 的人数 / 组 g 样本人数)

先算甲卷 F_A(cutoff)，再在乙卷整数分 0..150 上找满足
F_B(x) ≥ F_A(cutoff) 的最低 x。全程使用 Fraction 精确分数比较，
仅在输出时转浮点，避免浮点误差导致边界取分错误。

性能与一致性：
- 每个 (paper, group_key) 的汇总明细只在缓存未命中（或 group_versions.rev
  变化）时读取；命中时直接复用已取得的 0..150 累计人数数组，跳过该组的
  score_summary 明细查询。
- 版本核对、明细读取与缺样判断、两卷曲线计算都使用调用方传入的同一个
  只读快照连接（端点用 db.read_snapshot() 包成一个 BEGIN 事务），
  因而一次试算所见的缺样结果与两条曲线来自同一份已提交数据；
  试算期间提交的录分/更正不会拆散本次结果，只会在下一次试算生效。
"""
from __future__ import annotations

from fractions import Fraction
from sqlite3 import Connection

from .cache import GroupSnapshot, build_cumulative, group_cache
from .config import SCORE_MAX, SCORE_MIN
from .models import RefGroup, group_key_to_scores, make_group_key


class MissingSampleError(Exception):
    """参考人数大于 0 的组在某一卷缺样。"""

    def __init__(self, missing: list[dict[str, object]]):
        super().__init__("参考组在部分卷别缺样，本次不出数")
        self.missing = missing


def _group_distribution(conn: Connection, paper: str, group_key: str) -> dict[int, int]:
    """读取某 (卷型, 公共题组) 的汇总明细：总分 -> 人数。"""
    rows = conn.execute(
        "SELECT total_score, headcount FROM score_summary "
        "WHERE paper = ? AND group_key = ?",
        (paper, group_key),
    ).fetchall()
    return {int(r["total_score"]): int(r["headcount"]) for r in rows}


def _revisions(
    conn: Connection, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], int | None]:
    """在当前快照内取回各键的组分布版本号；从未写入过的组为 None。

    group_versions 每个出现过的组只有一行，整表一次读回，避免逐组往返；
    它与随后的 score_summary 读取处于同一事务快照。
    """
    rows = conn.execute("SELECT paper, group_key, rev FROM group_versions").fetchall()
    known = {(r["paper"], r["group_key"]): int(r["rev"]) for r in rows}
    return {key: known.get(key) for key in keys}


def _group_snapshot(
    conn: Connection, key: tuple[str, str], rev: int | None
) -> GroupSnapshot:
    """按 rev 取缓存累计快照；版本不一致则在当前快照内重读明细并重建。"""
    cached = group_cache.get(key, rev)
    if cached is not None:
        return cached
    paper, group_key = key
    dist = _group_distribution(conn, paper, group_key)
    snapshot = GroupSnapshot(rev=rev, cum=build_cumulative(dist))
    group_cache.put(key, snapshot)
    return snapshot


def _weighted_cdf(
    snapshots: dict[str, GroupSnapshot],
    weights: dict[str, Fraction],
    score: int,
) -> Fraction:
    total = Fraction(0, 1)
    for group_key, weight in weights.items():
        snapshot = snapshots[group_key]
        total += weight * Fraction(
            snapshot.below_or_equal(score), snapshot.total
        )
    return total


def equate(
    conn: Connection,
    cutoff_a: int,
    reference_groups: list[RefGroup],
) -> dict[str, object]:
    # 仅保留参考人数 > 0 的组（保持请求中的组顺序，决定缺样列表顺序）
    active = [g for g in reference_groups if g.reference_count > 0]
    active_by_key = {make_group_key(g.common_scores): g for g in active}
    total_ref = sum(g.reference_count for g in active)
    weights: dict[str, Fraction] = {
        gk: Fraction(g.reference_count, total_ref) for gk, g in active_by_key.items()
    }

    # 本次试算涉及的全部 (卷, 组) 键，先在同一快照内核对版本
    keys = [(paper, group_key) for group_key in weights for paper in ("A", "B")]
    revisions = _revisions(conn, keys)

    # 缺样核对：每个有效组在甲、乙两卷都必须有样本。
    # 顺序与基线一致：按参考组顺序，每组先 A 后 B。
    missing: list[dict[str, object]] = []
    snapshots: dict[str, dict[str, GroupSnapshot]] = {"A": {}, "B": {}}
    for group_key in weights:
        for paper in ("A", "B"):
            key = (paper, group_key)
            snapshot = _group_snapshot(conn, key, revisions[key])
            if snapshot.total == 0:
                missing.append(
                    {
                        "paper": paper,
                        "common_scores": group_key_to_scores(group_key),
                    }
                )
            else:
                snapshots[paper][group_key] = snapshot
    if missing:
        raise MissingSampleError(missing)

    target = _weighted_cdf(snapshots["A"], weights, cutoff_a)

    # 乙卷：找 F_B(x) >= target 的最低整数分
    equivalent_score = SCORE_MAX
    for score in range(SCORE_MIN, SCORE_MAX + 1):
        if _weighted_cdf(snapshots["B"], weights, score) >= target:
            equivalent_score = score
            break

    def cdf_curve(paper: str) -> list[dict[str, object]]:
        return [
            {
                "score": score,
                "cumulative_ratio": float(_weighted_cdf(snapshots[paper], weights, score)),
            }
            for score in range(SCORE_MIN, SCORE_MAX + 1)
        ]

    return {
        "paper_a_cutoff": cutoff_a,
        "paper_b_equivalent_score": equivalent_score,
        "paper_a_cumulative_ratio": float(target),
        "paper_b_cumulative_ratio_at_equivalent": float(
            _weighted_cdf(snapshots["B"], weights, equivalent_score)
        ),
        "total_reference_count": total_ref,
        "group_weights": [
            {
                "common_scores": group_key_to_scores(gk),
                "reference_count": active_by_key[gk].reference_count,
                "weight": float(weights[gk]),
            }
            for gk in weights
        ],
        "paper_a_cdf": cdf_curve("A"),
        "paper_b_cdf": cdf_curve("B"),
    }
