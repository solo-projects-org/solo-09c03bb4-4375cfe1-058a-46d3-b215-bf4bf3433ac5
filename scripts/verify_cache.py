#!/usr/bin/env python3
"""缓存优化的可复核实测脚本（进程内 TestClient，无需 Docker/端口）。

用法（在仓库根目录）：
    PYTHONPATH=.pylibs:. python3 scripts/verify_cache.py

它用一个临时 SQLite 库走完教研员的连续试算会话，并给明细读取加计数：
1. 冷试算 -> 同请求热试算（跳过全部 score_summary 明细）；
2. 只调参考人数（分布仍复用，权重变化）；
3. 换掉参考组 g90（仅新换入组读明细）；
4. 跨组更正把 g75 两组考生全部移入 g60（移出/移入四键都重读，g75 移空
   后仍参算 -> 409）；
5. 只参算 g60 验证移入分布已生效；
6. 确定性交错：试算读取首个组明细期间提交一笔更正，在途试算仍用旧快照，
   下一次试算才用新分布。

每一步打印明细读取次数、SQL 条数、缓存统计与关键结果，并断言手算预期；
退出码 0 表示全部核对通过。
"""
from __future__ import annotations

import os
import tempfile
import threading

_TMP = tempfile.mkdtemp(prefix="equate-verify-")
os.environ["DATABASE_URL"] = os.path.join(_TMP, "verify.db")
os.environ["COMMON_QUESTIONS"] = "q1"

import sys  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app import db as db_mod  # noqa: E402
from app import scoring  # noqa: E402
from app.cache import group_cache  # noqa: E402
from app.main import app  # noqa: E402
from app.models import make_group_key  # noqa: E402

G60 = make_group_key({"q1": 60})
G75 = make_group_key({"q1": 75})
G90 = make_group_key({"q1": 90})

BODY_60_75 = {
    "paper_a_cutoff": 100,
    "reference_groups": [
        {"common_scores": {"q1": 60}, "reference_count": 1000},
        {"common_scores": {"q1": 75}, "reference_count": 1000},
    ],
}
BODY_60_90 = {
    "paper_a_cutoff": 100,
    "reference_groups": [
        {"common_scores": {"q1": 60}, "reference_count": 1000},
        {"common_scores": {"q1": 90}, "reference_count": 1000},
    ],
}
SINGLE_60 = {
    "paper_a_cutoff": 100,
    "reference_groups": [{"common_scores": {"q1": 60}, "reference_count": 1}],
}

FAILURES: list[str] = []


def check(name: str, actual, expected) -> None:
    ok = actual == expected
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: actual={actual!r} expected={expected!r}")
    if not ok:
        FAILURES.append(name)


def post_record(client, exam_id, paper, score, q1):
    resp = client.post(
        "/records",
        json={
            "exam_id": exam_id,
            "paper": paper,
            "total_score": score,
            "common_scores": {"q1": q1},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def weights_of(body: dict) -> dict[str, float]:
    return {g["common_scores"]["q1"]: g["weight"] for g in body["group_weights"]}


def main() -> int:
    detail_calls: list[tuple[str, str]] = []
    summary_sql: list[str] = []
    real_dist = scoring._group_distribution
    real_connect = db_mod._connect

    def counting_dist(conn, paper, group_key):
        detail_calls.append((paper, group_key))
        return real_dist(conn, paper, group_key)

    def traced_connect():
        conn = real_connect()
        conn.set_trace_callback(
            lambda sql: summary_sql.append(sql)
            if "score_summary" in sql.lower()
            else None
        )
        return conn

    scoring._group_distribution = counting_dist  # type: ignore[assignment]
    db_mod._connect = traced_connect  # type: ignore[assignment]

    with TestClient(app) as client:
        print("== 初始数据集（q1 单公共题，每组甲乙各 2 人） ==")
        # g60：A {90,110}，B {80,100}
        post_record(client, "V-A60-1", "A", 90, 60)
        post_record(client, "V-A60-2", "A", 110, 60)
        post_record(client, "V-B60-1", "B", 80, 60)
        post_record(client, "V-B60-2", "B", 100, 60)
        # g75：A {80,120}，B {70,100}
        post_record(client, "V-A75-1", "A", 80, 75)
        post_record(client, "V-A75-2", "A", 120, 75)
        post_record(client, "V-B75-1", "B", 70, 75)
        post_record(client, "V-B75-2", "B", 100, 75)
        # g90：A {100,120}，B {90,110}（步骤 4 才被参考）
        post_record(client, "V-A90-1", "A", 100, 90)
        post_record(client, "V-A90-2", "A", 120, 90)
        post_record(client, "V-B90-1", "B", 90, 90)
        post_record(client, "V-B90-2", "B", 110, 90)
        print("  12 条记录已录入")

        print("\n== 1) 首次试算 BODY_60_75（冷缓存，4 个组键各读一次明细） ==")
        detail_calls.clear()
        summary_sql.clear()
        r1 = client.post("/trials/equate", json=BODY_60_75)
        b1 = r1.json()
        print(f"  status={r1.status_code} 乙卷答案={b1['paper_b_equivalent_score']} "
              f"F_A(100)={b1['paper_a_cumulative_ratio']:.6f}（手算 1/2，答案 80）")
        print(f"  明细读取键: {detail_calls}")
        print(f"  score_summary SQL 条数={len(summary_sql)}；缓存={group_cache.stats()}")
        check("冷试算明细读取次数", len(detail_calls), 4)
        check("冷试算 score_summary SQL 数", len(summary_sql), 4)
        check("冷试算答案", b1["paper_b_equivalent_score"], 80)
        check("冷试算 F_A(100)=1/2", round(b1["paper_a_cumulative_ratio"], 9), 0.5)

        print("\n== 2) 同一请求立即再试算（分布未变，复用累计人数） ==")
        detail_calls.clear()
        summary_sql.clear()
        r2 = client.post("/trials/equate", json=BODY_60_75)
        b2 = r2.json()
        print(f"  明细读取键: {detail_calls}")
        print(f"  score_summary SQL 条数={len(summary_sql)}；缓存={group_cache.stats()}")
        check("热试算明细读取次数", len(detail_calls), 0)
        check("热试算 score_summary SQL 数", len(summary_sql), 0)
        check("两次响应逐字段一致", b2 == b1, True)

        print("\n== 3) 只调参考人数（g60=100/g75=900），分布缓存继续复用 ==")
        detail_calls.clear()
        body_counts = {
            "paper_a_cutoff": 100,
            "reference_groups": [
                {"common_scores": {"q1": 60}, "reference_count": 100},
                {"common_scores": {"q1": 75}, "reference_count": 900},
            ],
        }
        r3 = client.post("/trials/equate", json=body_counts)
        b3 = r3.json()
        print(f"  权重={weights_of(b3)}（预期 q1=60 -> 0.1, q1=75 -> 0.9）；"
              f"F_A(100)={b3['paper_a_cumulative_ratio']:.6f}；"
              f"明细读取次数={len(detail_calls)}")
        check("调人数后明细读取次数", len(detail_calls), 0)
        check("调人数后权重 q1=60", round(weights_of(b3)[60], 9), 0.1)
        check("调人数后权重 q1=75", round(weights_of(b3)[75], 9), 0.9)

        print("\n== 4) 换掉参考组：g75 -> g90（g60 未变命中，新换入 g90 读明细） ==")
        detail_calls.clear()
        summary_sql.clear()
        r4 = client.post("/trials/equate", json=BODY_60_90)
        b4 = r4.json()
        print(f"  明细读取键: {detail_calls}")
        print(f"  score_summary SQL 条数={len(summary_sql)}")
        print(f"  F_A(100)={b4['paper_a_cumulative_ratio']:.6f}（手算 1/2）；"
              f"乙卷答案={b4['paper_b_equivalent_score']}（手算 90：F_B(90)=1/2）")
        check("换组后仅 g90 两卷读明细", detail_calls, [("A", G90), ("B", G90)])
        check("换组后 SQL 明细数", len(summary_sql), 2)
        check("换组后 F_A(100)=1/2", round(b4["paper_a_cumulative_ratio"], 9), 0.5)
        check("换组后答案 90", b4["paper_b_equivalent_score"], 90)

        print("\n== 5) 跨组更正：g75 四人全部移入 g60（移出/移入键都更新） ==")
        post_record(client, "V-A75-1", "A", 95, 60)  # A g75 80 -> A g60 95
        post_record(client, "V-A75-2", "A", 120, 60)  # A g75 120 -> A g60 120
        post_record(client, "V-B75-1", "B", 85, 60)  # B g75 70 -> B g60 85
        post_record(client, "V-B75-2", "B", 100, 60)  # B g75 100 -> B g60 100
        detail_calls.clear()
        r5 = client.post("/trials/equate", json=BODY_60_75)
        print(f"  status={r5.status_code} missing={r5.json().get('missing')}")
        print(f"  本次明细读取键: {detail_calls}")
        check("四受影响键均重读", detail_calls,
              [("A", G60), ("B", G60), ("A", G75), ("B", G75)])
        check("g75 移空仍参算 -> 409", r5.status_code, 409)
        check("缺样列表（A 后 B）", r5.json().get("missing"), [
            {"paper": "A", "common_scores": {"q1": 75}},
            {"paper": "B", "common_scores": {"q1": 75}},
        ])

        print("\n== 6) 只参算 g60：移入分布已生效，乙卷最低分应为 85 ==")
        detail_calls.clear()
        r6 = client.post("/trials/equate", json=SINGLE_60)
        b6 = r6.json()
        print(f"  F_A(100)={b6['paper_a_cumulative_ratio']:.6f}（A g60 {90,95,110,120}，"
              f"<=100 占 1/2）；乙卷答案={b6['paper_b_equivalent_score']}（预期 85）；"
              f"明细读取次数={len(detail_calls)}")
        check("移入后 g60 答案 85", b6["paper_b_equivalent_score"], 85)
        check("g60 快照复用", len(detail_calls), 0)

        print("\n== 7) 试算途中提交更正（确定性交错）：在首个组明细读取处阻塞 ==")
        group_cache.clear()
        entered = threading.Event()
        done = threading.Event()
        writer_error: list[BaseException] = []
        real_chain = scoring._group_distribution  # counting_dist -> 原始读取

        def blocked(conn, paper, group_key):
            if (paper, group_key) == ("A", G60) and not entered.is_set():
                entered.set()

                def writer():
                    try:
                        # 当前 A g60 含 V-A60-1=90；把它改成 105，跨过 100 线
                        post_record(client, "V-A60-1", "A", 105, 60)
                    except BaseException as exc:  # noqa: BLE001
                        writer_error.append(exc)
                    finally:
                        done.set()

                thread = threading.Thread(target=writer, daemon=True)
                thread.start()
                assert done.wait(timeout=30)
            return real_chain(conn, paper, group_key)

        scoring._group_distribution = blocked  # type: ignore[assignment]
        r7 = client.post("/trials/equate", json=BODY_60_90)
        b7 = r7.json()
        scoring._group_distribution = counting_dist  # type: ignore[assignment]
        # 旧快照：A g60 <=100 占 2/4（90,95），A g90 占 1/2 -> F_A=1/2；
        # F_B(90)=1/2 -> 答案 90。
        print(f"  在途试算 F_A(100)={b7['paper_a_cumulative_ratio']:.6f}（旧快照预期 0.5）；"
              f"乙卷答案={b7['paper_b_equivalent_score']}（预期 90）")
        check("在途试算无写错误", writer_error, [])
        check("在途试算沿用旧快照 F_A=1/2",
              round(b7["paper_a_cumulative_ratio"], 9), 0.5)
        check("在途试算答案 90", b7["paper_b_equivalent_score"], 90)

        r8 = client.post("/trials/equate", json=BODY_60_90)
        b8 = r8.json()
        # 更正后 A g60 {95,105,110,120}，<=100 仅 95 -> 1/4；
        # F_A=1/2*1/4 + 1/2*1/2 = 3/8；F_B(90)=1/2 仍达标 -> 答案 90。
        print(f"  更正后下一次试算 F_A(100)={b8['paper_a_cumulative_ratio']:.6f}"
              f"（新分布预期 3/8=0.375）；乙卷答案={b8['paper_b_equivalent_score']}")
        check("后续试算使用新分布 F_A=3/8",
              round(b8["paper_a_cumulative_ratio"], 9), round(3 / 8, 9))
        check("后续试算答案仍为 90", b8["paper_b_equivalent_score"], 90)

    print("\n" + "=" * 64)
    if FAILURES:
        print(f"核对失败 {len(FAILURES)} 项: {FAILURES}")
        return 1
    print("全部实测核对通过 ✔")
    print(f"临时库: {_TMP}/verify.db（脚本结束后可自行删除）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
