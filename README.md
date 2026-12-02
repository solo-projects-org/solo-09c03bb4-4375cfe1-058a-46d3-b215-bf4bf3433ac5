# 甲乙卷分数线换算 API

教研员核对甲卷（A 卷）一条分数线在乙卷（B 卷）对应多少分的换算服务。
基于两卷共有的一组公共题，将考生按「公共题得分组合」分组，以参考人群的
组占比加权两卷各自的总分分布，做等百分位（累计占比）换算。

- 技术栈：FastAPI + SQLite（WAL 模式），容器化 Docker Compose 一键启动
- 所有分数（总分、各公共题得分、分数线）均为 0～150 的整数
- 公共题编号通过环境变量 `COMMON_QUESTIONS` 配置，支持多道公共题

## 换算口径

设参考人群中公共题组 g 的人数为 w_g，总人数 W = Σw_g，组占比 = w_g / W。
每卷按组分别统计总分分布，加权累计分布为：

```
F_paper(x) = Σ_g (w_g / W) × (组 g 中总分 ≤ x 的人数 / 组 g 样本人数)
```

1. 计算甲卷分数线 cutoff 处的累计占比 `F_A(cutoff)`；
2. 在乙卷整数分 0～150 上，返回满足 `F_B(x) ≥ F_A(cutoff)` 的最低整数分 x。

占比比较全程使用 `Fraction` 精确分数，仅输出时转浮点，避免边界取分误差。

**缺样规则**：参考人数大于 0 的组，若在甲卷或乙卷没有任何样本，接口返回
`409`，在 `missing` 中逐项列出卷型（A/B）与公共题得分，本次不出数。
参考人数为 0 的组不参与加权、不参与缺样判断。

## 数据一致性设计

- `examinees` 存考生原记录（匿名考生号为主键），`score_summary` 存
  「卷型 × 公共题组 × 总分 → 人数」的汇总。
- 录入/更正为单条 upsert，在一个 `BEGIN IMMEDIATE` 事务内完成：
  旧汇总格 −1 → 写考生记录 → 新汇总格 +1，一起提交；任一步失败整体回滚，
  保留原数据。更正只动该考生自己的原记录和受影响的汇总格。
- 换算走独立只读连接，只读取汇总表；WAL + 写锁保证更正期间读请求照常按
  已提交数据服务，不会读到半更新状态。

### 试算缓存与同快照一致性（/trials/equate 优化）

教研员会连续试算多条分数线、调整参考人数或更换参考组，因此试算对
「同一卷 × 同一公共题组」的分布做进程内累计人数缓存（`app/cache.py`）：

- 缓存单元是该组在总分 0～150 上的**累计人数数组** `cum[x]=Σ_{s≤x} headcount`
  与一个版本号 `rev`。命中时直接用累计人数算加权 CDF，**跳过该组的
  `score_summary` 汇总明细查询**；只改参考人数时权重变化、分布缓存照常复用。
- `group_versions(paper, group_key, rev)` 表与汇总改动在**同一写事务**内
  维护：每次录分/更正提交，受影响的 `(卷, 组)` 键 `rev + 1`。试算在同一只读
  快照事务（`db.read_snapshot()`）内先一次性核对各所需组的 `rev`：
  `rev` 与缓存标记一致才复用，否则在**同一快照**内重读该组明细并重建缓存。
  - 同卷同组改分：该键版本更新；
  - 跨组更正：移出的旧组键与移入的新组键都更新；
  - 跨卷更正：旧卷键与新卷键都更新；
  - 原组被移空但仍在参考人群中：明细读回空分布，组样本人数为 0，
    照旧返回 `409 missing_samples`；
  - 更正失败事务回滚，`rev` 与汇总一起复原，缓存继续沿用原分布。
- 一次试算的版本核对、缺样检查、甲/乙两卷 0～150 曲线全部来自同一个
  SQLite 读快照；试算期间录分与更正照常提交（WAL 读写不互斥），在途试算
  仍返回它开快照时的已提交结果，新分布只影响随后发起的试算。
- 缓存为进程内单例、线程安全；`init_db()` 建库时清空，测试重建库与
  容器重启都不会携带旧版本标记。新增 `group_versions` 表为
  `CREATE TABLE IF NOT EXISTS` 幂等迁移，沿用原 `score_data` 数据卷与
  `/data/scores.db`，旧库数据不受影响。
- API 字段、状态码、`Fraction` 精确比较与输出浮点口径均未改变；
  已用基线 HEAD 与优化后服务对同一数据集做过 15 组请求的响应文本逐字节 A/B 对比。

## 启动（Docker Compose）

```bash
docker compose up -d --build
# 健康检查
curl http://127.0.0.1:8000/health
# 交互式文档
open http://127.0.0.1:8000/docs
```

数据落在命名卷 `score_data` 内的 `/data/scores.db`。
多公共题场景修改 `docker-compose.yml` 中的 `COMMON_QUESTIONS`，例如 `"q1,q2"`。

## API

### `POST /records` — 录入或更正（按匿名考生号 upsert）

```bash
curl -X POST http://127.0.0.1:8000/records \
  -H 'Content-Type: application/json' \
  -d @examples/record.json
```

```json
{"exam_id": "A01", "paper": "A", "total_score": 90, "common_scores": {"q1": 60}}
```

- `paper` 支持 `A`/`B`，也接受中文 `甲`/`甲卷`/`乙`/`乙卷`
- 同一 `exam_id` 再次提交即更正，响应中 `corrected=true` 并返回 `previous`
- 校验失败（分数越界、卷型非法、公共题缺失/多余）返回 `422`

### `POST /trials/equate` — 换算试算（只读汇总）

```bash
curl -X POST http://127.0.0.1:8000/trials/equate \
  -H 'Content-Type: application/json' \
  -d @examples/trial.json
```

请求体含甲卷分数线与参考人群各公共题得分组的人数：

```json
{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 90}, "reference_count": 2000}
  ]
}
```

成功返回乙卷对应最低整数分、甲卷目标累计占比、组权重及两卷 0～150 的
完整加权累计分布；缺样返回 `409`：

```json
{
  "error": "missing_samples",
  "message": "参考组在部分卷别缺样，本次不出数",
  "missing": [{"paper": "B", "common_scores": {"q1": 60}}]
}
```

### 其他

- `GET /records/{exam_id}`：查单个考生已生效记录
- `GET /summary`：只读查看当前汇总分布与考生总数
- `GET /health`：健康检查与当前公共题配置

## 一键试跑

服务启动后执行（录入 44 人样本 → 试算 → 更正 → 缺样演示）：

```bash
bash scripts/demo.sh
```

演示数据集的手算结果（公共题 q1，两组参考人数 1000/2000，权重 1/3、2/3）：

| 量 | 计算 | 值 |
| --- | --- | --- |
| 甲卷 F_A(100) | 1/3×4/10 + 2/3×9/12 | 19/30 ≈ 0.6333 |
| 乙卷 F_B(90) | 1/3×3/10 + 2/3×6/12 | 13/30 < 19/30 |
| 乙卷 F_B(100) | 1/3×10/10 + 2/3×6/12 | 20/30 ≥ 19/30 |

因此甲卷 100 分对应乙卷最低整数分 **100**。

缓存优化场景另有可试跑脚本（用独立 `CD*` 考生号，重复运行会重置该批样本；
建议在全新数据卷上运行以对照文末手算值）：

```bash
bash scripts/demo_cache.sh
# 覆盖：连续同请求响应逐字节一致、只调参考人数、换参考组只重读新组明细、
# 跨组更正后移出/移入四键均刷新、移空组仍 409、80 次并发试算全部 200
```

不启动服务也可以跑带明细读取计数的实测脚本（TestClient + SQL 追踪，
逐项打印读取次数并断言手算预期）：

```bash
PYTHONPATH=.pylibs:. python3 scripts/verify_cache.py
```

## 本地开发（无 Docker 时）

```bash
# 依赖安装到项目内独立目录，不污染系统 Python
python3 -m pip install --target=.pylibs -r requirements.txt httpx pytest
PYTHONPATH=.pylibs:. \
  DATABASE_URL=./run-data/scores.db COMMON_QUESTIONS=q1 \
  python3 -m uvicorn app.main:app --port 8000

# 测试（19 个用例：换算口径、更正、缺样、事务回滚、并发读写、多公共题，
# 以及缓存命中/换组读取/跨卷跨组失效/失败沿用/试算快照一致性）
PYTHONPATH=.pylibs:. python3 -m pytest tests/
```

## 目录结构

```
app/            FastAPI 应用（config/db/models/repository/scoring/cache/main）
tests/          pytest 端到端测试（test_api / test_multi_question / test_cache_optimization）
scripts/demo.sh       基础可试跑 API 请求（44 人样本 + 更正 + 缺样）
scripts/demo_cache.sh 缓存/换组/跨组更正/并发试算的可试跑 API 请求
scripts/verify_cache.py 带明细读取计数的缓存实测脚本（TestClient）
examples/       请求体样例
Dockerfile, docker-compose.yml, requirements.txt
```
