# TURNAROUND运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/show_handoffs_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/cinemaready/overview` | 默认额度和样例处置 |
| `POST /api/cinemaready/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/cinemaready/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m cinemaready.entry evaluate --input sample_data/show_handoffs_sample.json --capacity 9
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。

## 当班估时公报

工作台「当班估时公报」面板和下列路由驱动同一套签发、回放、关窗与对账流程。版本登记与公报在服务进程内追加保存，重训失败时按规则回退或返回 409 暂停分派。

| 路由 | 方法 | 用途 |
|---|---|---|
| `/api/cinemaready/bulletin/publish` | POST | 按 `cutoff_day` 关窗收单、重训/回退并签发估时 |
| `/api/cinemaready/bulletin/versions` | GET | 查看版本登记册、停用状态与污染实绩 |
| `/api/cinemaready/bulletin/void` | POST | 声明实绩作废（`key`、`voided_day`、`reason`） |
| `/api/cinemaready/bulletin/<id>` | GET | 查看单份公报摘要 |
| `/api/cinemaready/bulletin/<id>/replay` | POST | 用单据复算，逐单核对签发票据 |
| `/api/cinemaready/bulletin/<id>/close` | POST | 关窗封存（`closed_day`，仅一次） |
| `/api/cinemaready/bulletin/<id>/credential` | GET | 下载含版本、采信实绩、票据的对账凭证 |

`publish` 请求体在 `records`、`cutoff_day`、`capacity`、`strategy` 外，可传 `training_fault` 字符串模拟重训故障，用于演练回退与暂停链路。回放时混入 `received` 晚于关窗工日的改单，会进入晚到隔离而不改变票据。

```sh
# 签发当班估时（关窗工日取样例 as_of）
docker compose exec -T app python -m cinemaready.entry bulletin publish \
  --input sample_data/show_handoffs_sample.json --capacity 9
# 声明一条训练实绩作废，再重训/回退签发
docker compose exec -T app python -m cinemaready.entry bulletin void CH-1101 --voided-day 97 --reason 传感器故障
docker compose exec -T app python -m cinemaready.entry bulletin publish \
  --input sample_data/show_handoffs_sample.json --cutoff-day 100
# 关窗封存、回放复算与导出凭证
docker compose exec -T app python -m cinemaready.entry bulletin close <公报编号> --closed-day 104
docker compose exec -T app python -m cinemaready.entry bulletin replay <公报编号> \
  --input sample_data/show_handoffs_sample.json
docker compose exec -T app python -m cinemaready.entry bulletin credential <公报编号>
```
