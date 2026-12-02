#!/usr/bin/env bash
# 缓存优化场景的可试跑 API 请求集合（依赖 curl；有 jq 时自动美化输出）。
#
# 用法：
#   docker compose up -d --build     # 或本地 uvicorn（见 README）
#   bash scripts/demo_cache.sh
#
# 也可指定地址：BASE=http://127.0.0.1:8000 bash scripts/demo_cache.sh
#
# 脚本用独立 ID 前缀 CD 录入 12 人小样本（q1 三组：60/75/90），
# 演示：连续试算缓存复用 -> 调参考人数 -> 换参考组的明细读取 ->
# 跨组更正时移出/移入分布更新 -> 原组移空仍报 409 ->
# 试算与更正并发的状态码核对。所有录入均为 upsert，重复运行会把
# CD 开头的考生重置回初始样本，可反复试跑。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
TMP_DIR="$(mktemp -d /tmp/equate-cache-demo.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

jqf() { if command -v jq >/dev/null 2>&1; then jq .; else cat; fi; }

post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }

# post_code PATH JSON EXPECTED_CODE [OUTFILE]：发起 POST，核对状态码，
# 响应体写入 OUTFILE（默认 $TMP_DIR/last.json）并输出到 stdout。
post_code() {
  local path="$1" body="$2" expected="$3" out="${4:-$TMP_DIR/last.json}" code
  code="$(curl -sS -o "$out" -w '%{http_code}' -X POST "$BASE$path" \
    -H 'Content-Type: application/json' -d "$body")"
  if [ "$code" != "$expected" ]; then
    echo "!! POST $path 期望 HTTP $expected，实际 HTTP $code" >&2
    cat "$out" >&2 || true
    exit 1
  fi
  cat "$out"
}

rec() { # EXAM_ID PAPER SCORE Q1
  post /records "$(printf '{"exam_id":"%s","paper":"%s","total_score":%s,"common_scores":{"q1":%s}}' \
    "$1" "$2" "$3" "$4")" >/dev/null
}

BODY_60_75='{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 75}, "reference_count": 1000}
  ]
}'
BODY_60_90='{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 90}, "reference_count": 1000}
  ]
}'
BODY_COUNT_CHANGED='{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 100},
    {"common_scores": {"q1": 75}, "reference_count": 900}
  ]
}'

echo "== 0. 健康检查 =="
get /health | jqf

echo
echo "== 1. 录入 12 人样本（q1=60/75/90 三组，甲乙两卷） =="
# g60：A {90,110}，B {80,100}
rec CD-A60-1 A 90 60; rec CD-A60-2 A 110 60
rec CD-B60-1 B 80 60; rec CD-B60-2 B 100 60
# g75：A {80,120}，B {70,100}
rec CD-A75-1 A 80 75; rec CD-A75-2 A 120 75
rec CD-B75-1 B 70 75; rec CD-B75-2 B 100 75
# g90：A {100,120}，B {90,110}
rec CD-A90-1 A 100 90; rec CD-A90-2 A 120 90
rec CD-B90-1 B 90 90; rec CD-B90-2 B 110 90
echo "12 人已录入（重复运行会重置这些 CD* 考生）"

echo
echo "== 2. 第一次试算 [g60,g75] cutoff=100（冷缓存：4 个组键读明细） =="
post_code /trials/equate "$BODY_60_75" 200 "$TMP_DIR/t1.json" | jqf
echo "    手算：F_A(100)=1/2；F_B(80)=1/2 -> 乙卷最低分 80"

echo
echo "== 3. 同一请求再试算（分布未变 -> 复用累计人数、跳过明细；响应应逐字节一致） =="
post_code /trials/equate "$BODY_60_75" 200 "$TMP_DIR/t2.json" | jqf
if cmp -s "$TMP_DIR/t1.json" "$TMP_DIR/t2.json"; then
  echo "✔ 两次响应逐字节一致"
else
  echo "✗ 两次响应不一致" >&2
  diff "$TMP_DIR/t1.json" "$TMP_DIR/t2.json" >&2 || true
  exit 1
fi

echo
echo "== 4. 只调参考人数（g60=100/g75=900）：分布缓存仍复用，权重应变为 0.1/0.9 =="
post_code /trials/equate "$BODY_COUNT_CHANGED" 200 | jqf

echo
echo "== 5. 换掉参考组 g75 -> g90（g60 命中缓存，仅新换入的 g90 读明细） =="
post_code /trials/equate "$BODY_60_90" 200 "$TMP_DIR/t4.json" | jqf
echo "    手算：F_A(100)=1/2；F_B(90)=1/2 -> 乙卷最低分 90"

echo
echo "== 6. 跨组更正：g75 四人全部移到 g60（移出键与移入键的分布都更新） =="
post /records '{"exam_id":"CD-A75-1","paper":"A","total_score":95,"common_scores":{"q1":60}}' | jqf
post /records '{"exam_id":"CD-A75-2","paper":"A","total_score":120,"common_scores":{"q1":60}}' | jqf
post /records '{"exam_id":"CD-B75-1","paper":"B","total_score":85,"common_scores":{"q1":60}}' | jqf
post /records '{"exam_id":"CD-B75-2","paper":"B","total_score":100,"common_scores":{"q1":60}}' | jqf

echo
echo "== 7. g75 已移空但仍在参算 -> 照旧 409，逐项列出 A/B 与 q1=75 =="
post_code /trials/equate "$BODY_60_75" 409 | jqf

echo
echo "== 8. 只参算 g60：移入分布已生效，乙卷最低分应为 85 =="
post_code /trials/equate '{"paper_a_cutoff":100,"reference_groups":[{"common_scores":{"q1":60},"reference_count":1}]}' 200 | jqf

echo
echo "== 9. 试算遇上更正：4 个读线程各 20 次试算，同时主线程反复更正 CD-A60-1 =="
burst="$TMP_DIR/burst"; mkdir -p "$burst"
reader() {
  local idx="$1"
  for _ in $(seq 1 20); do
    curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$BASE/trials/equate" \
      -H 'Content-Type: application/json' -d "$BODY_60_90" >> "$burst/r${idx}.codes"
  done
}
for i in 1 2 3 4; do reader "$i" & done
for i in $(seq 1 10); do
  score=$([ $((i % 2)) -eq 0 ] && echo 105 || echo 90)
  post /records "$(printf '{"exam_id":"CD-A60-1","paper":"A","total_score":%s,"common_scores":{"q1":60}}' "$score")" >/dev/null
done
wait
# 恢复初始样本，方便下次重跑
rec CD-A60-1 A 90 60
echo "并发试算状态码分布（应全部 200；试算期间更正照常提交，不出现 500）："
cat "$burst"/r*.codes | sort | uniq -c | sed 's/^/    /'
if grep -qv '^200$' "$burst"/r*.codes; then
  echo "✗ 并发试算出现非 200 状态码" >&2
  exit 1
fi
echo "✔ 80 次并发试算全部 200；快照一致性的确定性交错核对见 tests/test_cache_optimization.py"

echo
echo "全部缓存场景请求完成。可运行：PYTHONPATH=.pylibs:. python3 scripts/verify_cache.py 查看明细读取计数实测。"
