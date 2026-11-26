# 影厅清场交班轨

多厅影院保洁值班员用这套工作台处理影厅清场滚动预测与班组排窗。进入工作台可调整本班复核额度，查看每张影厅场次的预测、命中规则和处置，导出单班可复算记录。

## 本地运行

```sh
docker compose up -d --build
```

访问 `http://127.0.0.1:18649`。样例是可复算的模拟班次，涵盖正常历史、较迟回执、最新冲突版、缺测单和临时分区。

```sh
docker compose exec -T app python -m cinemaready.entry evaluate --capacity 8 --strategy focus
docker compose exec -T app pytest -q
docker compose down --remove-orphans
```

[字段和时间窗](docs/SPEC.md) · [模块与回归表](docs/DEPTH.md) · [HTTP 与自备数据](docs/RUNBOOK.md)

## 当班估时公报

工作台按关窗工日签发可追查的当班估时：晚到改单入站隔离、不顶掉采信实绩；特征、模型与校准区间作为同一版本一次性切换。训练实绩作废会污染用过它的版本，重训失败时回退到未污染且校准齐全的旧版，找不到合格旧版则暂停分派（HTTP 409）。关窗封存后可凭编号回放复算并下载含生效版本与采信实绩的对账凭证，规则见 [SPEC 的当班估时公报](docs/SPEC.md#当班估时公报)。
