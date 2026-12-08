# 回环托盘：行李合流与装载实验台

离线机场地面输送教学模型。数据、设备参数和航班均为合成定义。需要 Python 3.11+，仅使用标准库和 SQLite。模型用于固定台架实训，不用于工程设计、现场操作或合规判断。

## 从仓库根目录运行

```bash
python3 -B -m trayloop demo
python3 -B -m unittest discover -s tests -v
```

`demo` 在临时目录开独立库，输出每个场景的原始输入、实算回执、逐项断言及审计结果。以下命令依次完成一次失读、更正、查询和审计。

```bash
scratch=$(mktemp -d)
python3 -B -m trayloop init --db "$scratch/sort.db"
python3 -B -m trayloop seed --db "$scratch/sort.db" --file fixtures/sort-bench.json
python3 -B -m trayloop sort --db "$scratch/sort.db" feed --file fixtures/scan-feed.json
python3 -B -m trayloop sort --db "$scratch/sort.db" feed --file fixtures/sort-failure.json
for event in scan-miss scan-gate scan-merge scan-load; do
  python3 -B -m trayloop step --db "$scratch/sort.db" --file "fixtures/$event.json"
done
python3 -B -m trayloop sort --db "$scratch/sort.db" correct --file fixtures/sort-correct.json
python3 -B -m trayloop show --db "$scratch/sort.db" --tick 4 --tray T1 --bag P1 --flight G
python3 -B -m trayloop audit --db "$scratch/sort.db"
```

第二次 `feed` 预期退出 2，A 入口仍由 T1 占用，P2 保持待投。独立合流和装载台各先提交一笔错误交接，再提交合格交接。两个失败命令预期退出 2，版本仍为 1。

```bash
python3 -B -m trayloop init --db "$scratch/merge.db"
python3 -B -m trayloop seed --db "$scratch/merge.db" --file fixtures/merge-bench.json
python3 -B -m trayloop merge --db "$scratch/merge.db" offer --file fixtures/merge-failure.json
python3 -B -m trayloop merge --db "$scratch/merge.db" offer --file fixtures/merge-success.json
python3 -B -m trayloop show --db "$scratch/merge.db"
python3 -B -m trayloop init --db "$scratch/load.db"
python3 -B -m trayloop seed --db "$scratch/load.db" --file fixtures/load-bench.json
python3 -B -m trayloop load --db "$scratch/load.db" offer --file fixtures/load-failure.json
python3 -B -m trayloop load --db "$scratch/load.db" offer --file fixtures/load-success.json
python3 -B -m trayloop show --db "$scratch/load.db"
```

联合台架从 `fixtures/joint.json` 开账。将 `scan-feed`、`scan-read`、`scan-gate`、`scan-merge`、`scan-load`、`scan-return`、`scan-pool` 依次用于投入和步进，可从读点走完一次正常空盘循环。

## 请求字段

所有写请求都是单个 JSON 对象。下表列出业务字段。每行另须提供非空字符串 `request_id`、整数 `expected_revision` 和整数 `at_tick`。`seed` 传 `0`、`0`，其他命令提供当前版本，即时命令用当前拍，`step` 用当前拍加一。接受一次版本加一。同键同命令同 JSON 返回首次回执，JSON 对象键序无关。同键异命令或异载荷返回 `REQUEST_CONFLICT`。拒绝不写业务版本或历史，无需清除挂起事务，可用新请求键更正。

| 命令 | 必填业务字段 | 可选字段 |
| --- | --- | --- |
| `seed` | `config`, `trays`, `bags`, `flights` | `credentials`, `loaded` |
| `sort feed` | `tray`, `bag`, `line` | |
| `sort correct` | `tray`, `line`, `label`, `flight`, `slot`, `reason`, `expected_binding_revision` | |
| `merge offer` | `tray`, `bag`, `line`, `credential` | |
| `load offer` | `tray`, `bag`, `credential` | |
| `tow book` | `requests` | `forecasts`, `policy` |
| `step` | | `slips`, `reads`, `lanes` |

`line` 为 `A` 或 `B`。`tray`、`bag`、`label`、`flight`、`slot`、`credential` 和更正 `reason` 使用非空字符串。绑定版本从 1 起。`slips` 为盘号到整数滑移的映射，缺省为 0。`reads` 为盘号到标签字符串或 `null` 的映射，缺省为失读。映射仅能为该拍合格托盘提供输入。两张表可省略。

### 拖运请运（`tow book`）

`requests` 为 1 至 8 张请运单，同一航班一批只许出现一次。每张单含 `flight`、非空 `bags`（必须随箱交到的袋号，不可重复）和整数 `deadline`（最迟交接拍），可选非空 `transfer` 注明紧接转运等备注。`policy` 为 `pieces`（默认，优先保住件数最多的班次）或 `transfer`（优先保住带紧接转运的班次），仅用于同批新单的取舍排序。

一局的第一笔请运可在 `forecasts` 内带 1 至 4 条完整通道开放预报，每条最多 8 拍。所有预报必须覆盖同一组拍号；每条目为 `{tick,flights}`，`flights` 为该拍允许发往的航班数组，空数组或条目缺省表示该拍关闭。预报拍号必须晚于请运拍，航班须已在开账中定义。后续请运沿用已受理的预报，再次携带 `forecasts` 返回 `TOW_FORECAST`。

台架只有一台拖车。每拍 `step` 可在 `lanes` 给出当拍实际开放的航班名单；未开过拖运账的台架传 `lanes` 返回 `TOW_INACTIVE`，旧场景不带该字段时步进与复演方式不变。当拍消息先与当拍以前已确认的消息相容预报比对，再校验当拍名单；没有任何预报能容纳新消息时整笔步进退回，原拍次、版本和拖车状态照旧。发车的通道须在该拍开放，一程占用整车两拍：第 t 拍发车在第 t+2 拍交箱并腾车，腾车当拍可再发一箱；途中关闭只影响新发车，不影响在途交接。

签单只认已经封存且清单包含全部指定袋号的整箱，承诺记录封存拍、清单袋号与质量，实际交接写入 `tow_handoffs` 并能凭同一份清单查到。受理时在每一条仍可能发生的预报里都搜索一个或然排班（信息相同的预报分支当拍动作必须一致，分支随实际消息分化后才可不同），尽量多接本批新单；任一航班无法在所有存活预报里准点交齐则该单退回 `TOW_INFEASIBLE`。后续请运可调整尚未发车的承诺（改袋号、截止拍或转运备注），已发车或已交接的航班返回 `TOW_LOCKED`，在途车辆和既有承诺都计入运力。

| 拖运结果 | 理由码 |
| --- | --- |
| 已签准点承诺 | `PROMISED` |
| 预报下无法准点交齐 | `TOW_INFEASIBLE` |
| 航班尚未封存 | `TOW_NOT_SEALED` |
| 封存清单缺少指定袋号 | `TOW_MANIFEST_BAG` |
| 航班已发车或已交接，不可改单 | `TOW_LOCKED` |
| 当拍消息淘汰全部预报（步进拒绝） | `TOW_FORECAST` |
| 未开拖运账即传 `lanes` | `TOW_INACTIVE` |
| 第二笔请运重复携带预报、预报条数或拍长超限 | `TOW_FORECAST`、`ARRAY` |
| 办理原则取值非法 | `TOW_POLICY` |

开账字段结构如下。

| 字段 | 结构 |
| --- | --- |
| `config` | `{bench,A,B,M,E,R}`，`bench` 为 `joint`、`sort`、`merge` 或 `load` |
| `config.A` 和 `config.B` | `{length,speed,read,window_start,window_end,slip,delay}` |
| `config.M` | `{length,speed,distance,capacity}` |
| `config.E` 和 `config.R` | `{length,speed}` |
| `trays` | 盘号数组，默认全部在空盘池 |
| `bags` | `[{id,mass,label,flight,slot}]` |
| `flights` | `[{id,cutoff,unit,slots}]`，`unit` 为 `{max_mass,center_min,center_max}`，`slots` 为 `[{id,arm}]` |
| `credentials` | 独立台架可用 `{id,kind,bag}`，`kind` 为与台架匹配的 `merge` 或 `load`，授权指定待投包。也可用 `{id,kind:"position",tray,section,x,bag}` 开立期初实体占位，R 省略 `bag`，A/B 只支持读点前的位置 |
| `loaded` | 已装袋号数组，使用其目标槽位和整组期初质量及重心验收 |

长度、位置、间距与臂长为整数 cm，速度与滑移为整数 cm/拍，重量为整数 g，质量矩为整数 g·cm。台架配置整数绝对值至多 1000000，时钟和版本至多 1000000000，开账对象至多 1000。所有字段均检查结构，拒绝未知键、重复键、浮点数及将布尔值用作数值。场景配置开账后固定。

## 回执、查询与理由码

接受回执包含 `command`、`request_id`、`tick`、`revision`、`decisions`、`totals`。决定条目用 `action` 区分，含 `tick`、`revision` 及本操作的盘、袋、航班、坐标、候选值或游标等证据。质量对象使用 `mass`、`moment`、`center`，重心表示为 `{numerator,denominator}`，空单元返回 `null`。`LOAD_DECISION.actual` 是判定前单元量，实际提交后可用 `show` 的 `unit_totals` 查看新值。

`show` 接受 `--tick`、`--tray`、`--bag`、`--flight`。指定拍包含该拍的全部已提交即时命令，并从原始请求重建快照。输出 `snapshot`、`desk`、`unit_totals`、`totals` 和 `history`，其中 `history` 元素包含 `input` 和 `receipt`。拖运台账位于快照的 `tow_forecasts`（预报与开账拍）、`tow_messages`（逐拍实际通道名单）、`tow_commitments`（承诺、发车与交接状态）和 `tow_handoffs`（实际交接及其封存清单）四张表，可据此查在途箱和已交接箱；`--flight` 过滤会带出该航班的全部拖运记录。`audit` 在独立 SQLite 内存库重放原始请求，核对请求身份、回执、实体快照和封存清单。差异报告 `tick`、`table`、`entity` 及 `AUDIT_MISMATCH`。原库通过只读连接打开。

| 业务结果 | 理由码 |
| --- | --- |
| 读样 | `MATCH` 命中，`MISREAD` 失读，`TAG_MISMATCH` 标签不一致，`WINDOW_MISSED` 越过签票窗口 |
| 冻结 | 保留读样失败原因，或使用 `TICKET_IMMATURE`、`BINDING_CHANGED`、`TICKET_CONSUMED`、`BOUNDARY_M` |
| 合流 | `MERGE_CAPACITY` 容量满，`MERGE_CLEARANCE` 净空不足，`ROUND_ROBIN_WAIT` 本拍已有赢家，`ADMITTED` 已接收 |
| 装载 | `CUTOFF` 已截载，`UNKNOWN_SLOT` 槽位不存在，`SLOT_OCCUPIED` 槽位已占，`OVERWEIGHT` 超重，`OFF_CENTER` 偏心，`RETURN_FULL` 回空满，`ACCEPTED` 已装 |
| 转移及占位 | `EXCEPTION_FULL` 保留原位并带 `cause`，`UNLOADED` 卸包送 R，`EMPTY_RETURNED` 回池，`LINE_MOTION`、`MERGE_MOTION`、`RETURN_MOTION` 表示段内运动，`OPENING_POSITION` 为具名初始位置 |
| 即时操作证据 | `OPENING` 初始化绑定，`FEED` 投入，`CORRECT` 台位更正，`MERGE_OFFER`、`LOAD_OFFER` 为独立交接。更正的绑定记录保留调用者给出的 `reason` |

退出 0 表示命令接受或幂等重放。步进可以同时包含多个业务阻塞与拒收决定。退出 2 表示命令、输入或审计拒绝，JSON 错误使用 `ok:false` 和 `reason`。退出 3 表示 SQLite 存储失败 `STORAGE`。`argparse` 的语法错误会直接输出用法。拒绝码按来源如下。

- 输入解析和结构使用 `INPUT_FILE`、`INVALID_JSON`、`DUPLICATE_KEY`、`NON_INTEGER_NUMBER`、`FIELDS`、`ARRAY`、`MAP`、`IDENTIFIER`、`INTEGER_RANGE`、`COMMAND`。
- 存储与请求检查使用 `SCHEMA_VERSION`、`NOT_SEEDED`、`ALREADY_SEEDED`、`REQUEST_CONFLICT`、`REVISION_CONFLICT`、`TICK_CONFLICT`。
- 开账检查使用 `UNKNOWN_BENCH`、`LINE_CONFIG`、`CENTER_RANGE`、`DUPLICATE_ENTITY`、`SCENARIO_SIZE`、`OPENING_LOAD`、`POSITION_CREDENTIAL` 以及槽位和质量相关码。
- 投入、更正和独立承接检查使用 `UNKNOWN_LINE`、`LINE_FULL`、`UNKNOWN_TRAY`、`UNKNOWN_BAG`、`UNKNOWN_FLIGHT`、`UNKNOWN_SLOT`、`BAG_NOT_WAITING`、`TRAY_NOT_EMPTY`、`NOT_AT_DESK`、`BINDING_REVISION`、`LABEL_TAKEN`、`CUTOFF`、`WRONG_BENCH`、`BOUNDARY_CREDENTIAL`、`TERMINAL_OCCUPIED`、`MERGE_CAPACITY`、`MERGE_CLEARANCE`。
- 拖运请运使用 `TOW_INACTIVE`、`TOW_FORECAST`、`TOW_POLICY`、`TOW_NOT_SEALED`、`TOW_MANIFEST_BAG`、`TOW_LOCKED`、`TOW_INFEASIBLE`、`TOW_INVARIANT`。
- 步进资格用 `INELIGIBLE_SLIP`、`INELIGIBLE_READ`。状态校验使用 `READ_INVARIANT`、`BAG_TRAY_INVARIANT`、`IDENTITY_INVARIANT`、`BAG_STATE_INVARIANT`、`PIECE_INVARIANT`、`FLIGHT_INVARIANT`、`PENDING_INVARIANT`、`CAPACITY_INVARIANT`、`POSITION_INVARIANT`、`SPACING_INVARIANT`、`TRAY_IDENTITY_INVARIANT`、`CONSERVATION_INVARIANT`。

## 拍序与实算结果

已开拖运账时，每拍先登记当拍 `lanes` 并淘汰不相容预报，完成到拍的在途交接，再按存活预报与承诺状态决定本拍发车；随后才封存到截止拍的航班、推进原有 E/R，随后推进 M 旧盘、推进并冻结 A/B、处理支线异常请求、仲裁 M 入口。新进段盘下一拍才运动。M 头盘满足 `y=min(L,x+v)`，后盘还受前方留段盘坐标减间距约束。入口看旧盘移动后的最后坐标和当前容量。装载对重量求和，对每袋重量乘槽臂求矩，再用 `Cmin*W ≤ J ≤ Cmax*W` 进行包含端点的比较。

下面的坐标和重量由 `demo` 的夹具回执与断言复算。各行独立开账。

| 场景 | 拍末坐标与实算结果 |
| --- | --- |
| 扫描正常 | 第 1 拍 A@6 签票，第 2 拍 M@0，第 3 拍 M@4，第 4 拍装 F，2 g、4 g·cm、2 cm，空盘 R@0，第 5 拍 R@3，第 6 拍回池 |
| 失读重送 | 第 1 拍 A@6，第 2 至 4 拍 E@0、E@3、E@6，旧版本更正不改变占位。第 5 拍重读，第 6 拍进 M，第 8 拍装 G，2 g、4 g·cm、2 cm，F 封存为空 |
| 滑移与延迟 | −2 cm/拍使第 1 拍 A@4，可签票。+2 cm/拍使第 1 拍 A@8，跨读点但越窗。延迟 2 拍的票到第 3 拍才成熟，第 2 拍已冻结入 E |
| 合流与截载 | 第 2 拍 A 先进 M@0，第 3 拍 A 在 M@4、B 在 B@10，净空 4 小于 5。第 4 拍 A 卸载后 B 入 M@0，第 5 拍 B 到 M@4。截止拍 7 时，第 6 拍装 B，F 为 4 g、4 g·cm、1 cm。截止拍 6 时，F 仅封存 A 的 2 g、0 g·cm，B 第 6 拍退 E@0，第 8 拍到 E@6，更正后第 12 拍装 G，2 g、4 g·cm、2 cm |
| 槽位偏心 | 期初 4 g、−8 g·cm。加 2 g 到 +2 cm 时，结果 6 g、−4 g·cm、−2/3 cm。改到 +6 cm 时，候选 6 g、4 g·cm、2/3 cm，原单元保持 4 g、−8 g·cm，第 4 拍实退 E@0。第 6 拍从 E@6 更正，第 10 拍提交前中断重开仍在第 9 拍，同键重试装一次，第 11 拍封存 |
| 回空背压 | 初始头尾 M@8、M@3，旧空盘 R@0。第 1 拍 M@8、M@3 不变，旧空盘 R@3。第 2 拍旧盘回池，头卸载进 R@0，尾到 M@7。第 3 拍尾到 M@8，R@3 仍满。第 4 拍尾卸载进 R@0，M 为空，两件均已装 |

事务通过 `BEGIN IMMEDIATE` 串行校验请求、版本与状态，原始事件、实体变更与回执一起提交。测试使用提交前故障注入和独立连接验证回滚与版本竞争。正常使用可在丢失回执时原样重送请求。
