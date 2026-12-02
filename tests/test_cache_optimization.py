"""/trials/equate 组分布缓存与一致性的端到端测试。

覆盖任务要求：
- 同卷同组分布未变 -> 后续试算复用累计人数、跳过 score_summary 明细；
- 只调参考人数 / 换掉部分参考组 -> 未变组命中、新组才读明细；
- 跨组、跨卷更正 -> 移出与移入两个 (卷,组) 分布版本都更新、都重读；
- 原组移空但仍在参算 -> 照旧 409 列出卷型与组；
- 更正失败 -> 事务回滚、版本不变、缓存沿用原分布；
- 一次试算的缺样检查与两卷曲线来自同一份快照，试算期间的提交不拆散结果。
"""
from __future__ import annotations

import threading

import pytest

from conftest import record
from app import db as db_mod
from app import scoring
from app.cache import group_cache
from app.models import make_group_key

G60 = make_group_key({"q1": 60})
G75 = make_group_key({"q1": 75})
G90 = make_group_key({"q1": 90})

BODY_60_90 = {
    "paper_a_cutoff": 100,
    "reference_groups": [
        {"common_scores": {"q1": 60}, "reference_count": 1000},
        {"common_scores": {"q1": 90}, "reference_count": 2000},
    ],
}
BODY_60_75 = {
    "paper_a_cutoff": 100,
    "reference_groups": [
        {"common_scores": {"q1": 60}, "reference_count": 1000},
        {"common_scores": {"q1": 75}, "reference_count": 1000},
    ],
}
SINGLE_60 = {
    "paper_a_cutoff": 100,
    "reference_groups": [{"common_scores": {"q1": 60}, "reference_count": 1}],
}


def _seed_three_groups(client) -> None:
    """三组小数据集，分布形状互不相同，便于手算核对。

    A g60 {90:2, 110:1}（<=100 占 2/3）；B g60 {80:1, 100:2}
    A g90 {100:1, 120:1}（<=100 占 1/2）；B g90 {90:1, 110:1}
    A g75 {80:1, 120:2}（<=100 占 1/3）；B g75 {70:1, 100:1, 110:1}（<=100 占 2/3）
    """
    for i, score in enumerate((90, 90, 110), start=1):
        assert record(client, f"T-A60-{i}", "A", score, 60).status_code == 200
    for i, score in enumerate((80, 100, 100), start=1):
        assert record(client, f"T-B60-{i}", "B", score, 60).status_code == 200
    for i, score in enumerate((100, 120), start=1):
        assert record(client, f"T-A90-{i}", "A", score, 90).status_code == 200
    for i, score in enumerate((90, 110), start=1):
        assert record(client, f"T-B90-{i}", "B", score, 90).status_code == 200
    for i, score in enumerate((80, 120, 120), start=1):
        assert record(client, f"T-A75-{i}", "A", score, 75).status_code == 200
    for i, score in enumerate((70, 100, 110), start=1):
        assert record(client, f"T-B75-{i}", "B", score, 75).status_code == 200


@pytest.fixture()
def detail_calls(monkeypatch: pytest.MonkeyPatch):
    """记录 _group_distribution 实际读取的 (paper, group_key) 顺序。"""
    calls: list[tuple[str, str]] = []
    real = scoring._group_distribution

    def wrapper(conn, paper: str, group_key: str):  # type: ignore[no-untyped-def]
        calls.append((paper, group_key))
        return real(conn, paper, group_key)

    monkeypatch.setattr(scoring, "_group_distribution", wrapper)
    return calls


def test_repeated_trial_reuses_cumulative_and_skips_detail(client, detail_calls):
    _seed_three_groups(client)

    first = client.post("/trials/equate", json=BODY_60_90)
    assert first.status_code == 200
    # 冷启动：4 个 (卷,组) 各读一次汇总明细，顺序为组顺序 × 先 A 后 B
    assert detail_calls == [
        ("A", G60), ("B", G60), ("A", G90), ("B", G90),
    ]
    first_body = first.json()

    detail_calls.clear()
    second = client.post("/trials/equate", json=BODY_60_90)
    assert second.status_code == 200
    # 分布没变：0 次明细读取，全部复用缓存累计人数
    assert detail_calls == []
    assert second.json() == first_body
    assert group_cache.stats()["entries"] == 4


def test_changing_reference_counts_still_reuses_distributions(client, detail_calls):
    _seed_three_groups(client)
    assert client.post("/trials/equate", json=BODY_60_90).status_code == 200
    detail_calls.clear()

    # 只调参考人数（权重变为 9/10 与 1/10），分布缓存继续复用
    body = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60}, "reference_count": 900},
            {"common_scores": {"q1": 90}, "reference_count": 100},
        ],
    }
    resp = client.post("/trials/equate", json=body)
    assert resp.status_code == 200
    assert detail_calls == []
    # F_A(100) = 9/10 * 2/3 + 1/10 * 1/2 = 13/20
    assert resp.json()["paper_a_cumulative_ratio"] == pytest.approx(13 / 20)

    body_rev = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60}, "reference_count": 100},
            {"common_scores": {"q1": 90}, "reference_count": 900},
        ],
    }
    resp = client.post("/trials/equate", json=body_rev)
    assert resp.status_code == 200
    assert detail_calls == []
    # F_A(100) = 1/10 * 2/3 + 9/10 * 1/2 = 31/60
    assert resp.json()["paper_a_cumulative_ratio"] == pytest.approx(31 / 60)


def test_switching_reference_groups_reads_only_new_groups(client, detail_calls):
    _seed_three_groups(client)
    assert client.post("/trials/equate", json=BODY_60_90).status_code == 200
    detail_calls.clear()

    # 换掉 q1=90 组、加入 q1=75 组：g60 仍在参算且未变 -> 不读明细；
    # 新换入的 g75 两卷都要读一次明细。
    resp = client.post("/trials/equate", json=BODY_60_75)
    assert resp.status_code == 200
    assert detail_calls == [("A", G75), ("B", G75)]

    body = resp.json()
    # F_A(100) = 1/2 * 2/3 + 1/2 * 1/3 = 1/2
    assert body["paper_a_cumulative_ratio"] == pytest.approx(1 / 2)
    cdf_b = {item["score"]: item["cumulative_ratio"] for item in body["paper_b_cdf"]}
    # F_B(80) = 1/2 * 1/3 + 1/2 * 1/3 = 1/3 < 1/2；
    # F_B(100) = 1/2 * 1 + 1/2 * 2/3 = 5/6 >= 1/2 -> 最低分 100
    assert cdf_b[80] == pytest.approx(1 / 3)
    assert cdf_b[100] == pytest.approx(5 / 6)
    assert body["paper_b_equivalent_score"] == 100


def test_warm_trial_emits_no_score_summary_sql(client, monkeypatch):
    """SQL 层核对：热试算连 score_summary 的 SELECT 都不发出。"""
    _seed_three_groups(client)
    statements: list[str] = []
    real_connect = db_mod._connect

    def traced_connect():
        conn = real_connect()
        conn.set_trace_callback(lambda sql: statements.append(sql))
        return conn

    monkeypatch.setattr(db_mod, "_connect", traced_connect)

    def summary_selects() -> list[str]:
        return [s for s in statements if "score_summary" in s.lower()]

    statements.clear()
    cold = client.post("/trials/equate", json=BODY_60_90)
    assert cold.status_code == 200
    assert len(summary_selects()) == 4  # 每组每卷一条明细

    statements.clear()
    warm = client.post("/trials/equate", json=BODY_60_90)
    assert warm.status_code == 200
    assert summary_selects() == []  # 只剩 group_versions 版本核对

    # 换组后仅新组产生明细 SQL
    statements.clear()
    switched = client.post("/trials/equate", json=BODY_60_75)
    assert switched.status_code == 200
    assert len(summary_selects()) == 2


def test_cross_group_correction_updates_both_moved_keys_and_empty_reports_409(
    client, detail_calls
):
    record(client, "CA60", "A", 90, 60)
    record(client, "CB60", "B", 80, 60)
    record(client, "CA75", "A", 80, 75)
    record(client, "CB75", "B", 70, 75)
    body = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60}, "reference_count": 1},
            {"common_scores": {"q1": 75}, "reference_count": 1},
        ],
    }
    assert client.post("/trials/equate", json=body).status_code == 200
    detail_calls.clear()

    # 跨组更正：g75 -> g60，甲乙各一人；移出键与移入键的版本都递增
    assert record(client, "CA75", "A", 95, 60).status_code == 200
    assert record(client, "CB75", "B", 85, 60).status_code == 200

    resp = client.post("/trials/equate", json=body)
    assert resp.status_code == 409
    # g75 在两卷都已移空，但仍在参算 -> 照旧报缺样，顺序 A 后 B
    assert resp.json()["missing"] == [
        {"paper": "A", "common_scores": {"q1": 75}},
        {"paper": "B", "common_scores": {"q1": 75}},
    ]
    # 四个受影响键（移出 g75×2、移入 g60×2）全部在新快照内重读明细，
    # 包括已变空的 g75 明细读取。
    assert detail_calls == [
        ("A", G60), ("B", G60), ("A", G75), ("B", G75),
    ]

    # 移入分布已更新：只参算 g60 时，乙卷 {80,85} 的满分累计在 85 达到 1
    single = client.post("/trials/equate", json=SINGLE_60)
    assert single.status_code == 200
    result = single.json()
    assert result["paper_a_cumulative_ratio"] == pytest.approx(1.0)
    assert result["paper_b_equivalent_score"] == 85


def test_cross_paper_correction_re_reads_old_and_new_paper_keys(client, detail_calls):
    record(client, "P1", "A", 90, 60)
    record(client, "P2", "B", 80, 60)
    before = client.post("/trials/equate", json=SINGLE_60)
    assert before.status_code == 200
    assert before.json()["paper_b_equivalent_score"] == 80
    detail_calls.clear()

    # 跨卷更正：P1 从甲卷 g60 移到乙卷 g60（100 分）
    corrected = record(client, "P1", "B", 100, 60)
    assert corrected.status_code == 200
    assert corrected.json()["corrected"] is True

    resp = client.post("/trials/equate", json=SINGLE_60)
    assert resp.status_code == 409
    # 甲卷 g60 被移空且仍在参算 -> 缺样
    assert resp.json()["missing"] == [
        {"paper": "A", "common_scores": {"q1": 60}},
    ]
    # 移出键 (A,g60) 与移入键 (B,g60) 都重读
    assert detail_calls == [("A", G60), ("B", G60)]

    summary = client.get("/summary").json()
    g60_items = [
        (i["paper"], i["total_score"], i["headcount"])
        for i in summary["items"]
        if i["common_scores"] == {"q1": 60}
    ]
    assert sorted(g60_items) == [("B", 80, 1), ("B", 100, 1)]
    assert summary["examinee_count"] == 2


def test_failed_correction_keeps_original_distribution_and_cache(
    client, detail_calls, monkeypatch
):
    record(client, "F1", "A", 90, 60)
    record(client, "F2", "B", 80, 60)
    first = client.post("/trials/equate", json=SINGLE_60)
    assert first.status_code == 200
    original_body = first.json()
    assert original_body["paper_b_equivalent_score"] == 80

    detail_calls.clear()
    warm = client.post("/trials/equate", json=SINGLE_60)
    assert warm.json() == original_body
    assert detail_calls == []  # 缓存命中

    # 让新汇总格写入后、提交前失败：事务回滚，版本递增也随之回滚
    from app import repository

    real_increment = repository._increment_bucket

    def boom(conn, paper, group_key, score):  # type: ignore[no-untyped-def]
        real_increment(conn, paper, group_key, score)
        raise RuntimeError("simulated failure before commit")

    monkeypatch.setattr(repository, "_increment_bucket", boom)
    with pytest.raises(RuntimeError):
        record(client, "F1", "A", 120, 75)

    # 原记录不变
    got = client.get("/records/F1").json()
    assert got["total_score"] == 90
    assert got["common_scores"] == {"q1": 60}

    # 失败后试算仍命中原缓存、结果与失败前完全一致
    detail_calls.clear()
    after = client.post("/trials/equate", json=SINGLE_60)
    assert after.status_code == 200
    assert after.json() == original_body
    assert detail_calls == []

    # 失败的目标组 g75 没有留下任何数据
    missing_body = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60}, "reference_count": 1},
            {"common_scores": {"q1": 75}, "reference_count": 1},
        ],
    }
    resp = client.post("/trials/equate", json=missing_body)
    assert resp.status_code == 409
    assert {m["paper"] for m in resp.json()["missing"]} == {"A", "B"}


def test_trial_uses_one_snapshot_when_correction_commits_mid_trial(
    client, monkeypatch
):
    """确定性交错：试算读取明细期间提交一笔更正，本次试算必须仍用旧快照。"""
    _seed_three_groups(client)
    group_cache.clear()  # 强制本次走明细读取路径

    real_dist = scoring._group_distribution
    first_key_entered = threading.Event()
    writer_finished = threading.Event()
    writer_errors: list[BaseException] = []

    def blocked_dist(conn, paper: str, group_key: str):  # type: ignore[no-untyped-def]
        if (paper, group_key) == ("A", G60) and not first_key_entered.is_set():
            first_key_entered.set()

            def writer() -> None:
                try:
                    resp = record(client, "T-A60-1", "A", 105, 60)
                    assert resp.status_code == 200
                except BaseException as exc:  # noqa: BLE001
                    writer_errors.append(exc)
                finally:
                    writer_finished.set()

            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            assert writer_finished.wait(timeout=30)
        return real_dist(conn, paper, group_key)

    monkeypatch.setattr(scoring, "_group_distribution", blocked_dist)

    # 本次试算的快照在版本核对时建立，早于阻塞期间提交的更正
    in_flight = client.post("/trials/equate", json=BODY_60_75)
    assert in_flight.status_code == 200
    body = in_flight.json()
    assert not writer_errors
    # 旧分布 F_A(100) = 1/2*(2/3) + 1/2*(1/3) = 1/2；乙卷答案 100
    assert body["paper_a_cumulative_ratio"] == pytest.approx(1 / 2)
    assert body["paper_b_equivalent_score"] == 100

    monkeypatch.undo()

    # 更正已提交：随后的试算用新分布 F_A(100) = 1/3，乙卷答案变为 80
    after = client.post("/trials/equate", json=BODY_60_75)
    assert after.status_code == 200
    after_body = after.json()
    assert after_body["paper_a_cumulative_ratio"] == pytest.approx(1 / 3)
    assert after_body["paper_b_equivalent_score"] == 80
