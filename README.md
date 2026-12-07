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

`sort relabel` 在联合台架一次登记整组换签（请求体见下表与下文“换签请求”）。`fixtures/relabel-swap.json` 是“只投 P1、第 1 拍正常读签、第 2 拍 T1 进 M 后同拍互换 P1/P2 并附 T1 现场复核”的请求样例（`expected_revision=4`、`at_tick=2`）；它必须接在 `joint` 开账、`scan-feed`、`scan-read`、`scan-gate` 之后。随后步进的版本号依次为 5、6、7、8，对应第 3–5 拍；`tests/test_relabel.py` 用仓内标准库完整复算了逐盘接续、排队盘作废、二次换回空封与 E 满等待等过程，`python3 -B -m trayloop demo` 也包含 `relabel-continuation` 场景。

## 请求字段

所有写请求都是单个 JSON 对象。下表列出业务字段。每行另须提供非空字符串 `request_id`、整数 `expected_revision` 和整数 `at_tick`。`seed` 传 `0`、`0`，其他命令提供当前版本，即时命令用当前拍，`step` 用当前拍加一。接受一次版本加一。同键同命令同 JSON 返回首次回执，JSON 对象键序无关。同键异命令或异载荷返回 `REQUEST_CONFLICT`。拒绝不写业务版本或历史，无需清除挂起事务，可用新请求键更正。

| 命令 | 必填业务字段 | 可选字段 |
| --- | --- | --- |
| `seed` | `config`, `trays`, `bags`, `flights` | `credentials`, `loaded` |
| `sort feed` | `tray`, `bag`, `line` | |
| `sort correct` | `tray`, `line`, `label`, `flight`, `slot`, `reason`, `expected_binding_revision` | |
| `sort relabel` | `changes` | `checks` |
| `merge offer` | `tray`, `bag`, `line`, `credential` | |
| `load offer` | `tray`, `bag`, `credential` | |
| `step` | | `slips`, `reads` |

`line` 为 `A` 或 `B`。`tray`、`bag`、`label`、`flight`、`slot`、`credential` 和更正 `reason` 使用非空字符串。绑定版本从 1 起。`slips` 为盘号到整数滑移的映射，缺省为 0。`reads` 为盘号到标签字符串或 `null` 的映射，缺省为失读。映射仅能为该拍合格托盘提供输入。两张表可省略。

### 换签请求 `sort relabel`

换签纠正的是实体行李与标签的对应关系；袋号、重量、航班和目标槽位沿用各袋当前绑定，请求中不提供这些字段。

- `changes` 为非空数组，每项为 `{bag, expected_binding_revision, label, reason}`：`expected_binding_revision` 是该袋当前绑定版本（与 `sort correct` 同一计数器，开账为 1，每追加一条绑定加一），`label` 是本笔生效的新标签，`reason` 为换签理由。组内袋号不得重复；允许两袋直接互换，也允许任意长度的闭环。
- 参加者状态必须是 `WAITING`（待投）或 `ON_TRAY`（随盘）；`LOADED`（已装）拒绝，码 `BAG_LOADED`。
- 整组提交后，全部袋（包括未参加者）的现行标签必须两两唯一：组内新标签重复、或新标签撞上未参加袋的现行标签，均为 `LABEL_TAKEN`。任一参加袋的预期版本过时为 `BINDING_REVISION`。任何校验失败都不写请求、版本或历史，`show` 看到的版本与绑定保持提交前状态；可用同一或新请求键更正后重送。
- `checks` 为可选的现场复核数组，每项为 `{tray, passage, bag, label}`。`passage` 是盘上现行通行号整数（即 `show` 托盘行里的 `passage`；也接受 `["T1",1]` 形式的通行键）。每条复核必须对应本笔实际生效的一条绑定：盘号存在、该盘当前载有该袋、通行号与盘一致、`label` 等于该袋在本笔的新标签，否则 `CHECK_NOT_EFFECTIVE`（盘号未知为 `UNKNOWN_TRAY`）。同笔内复核不得重复。
- 成功后每个参加袋各追加一条 `kind:"RELABEL"` 绑定（带 `relabel_request`、`relabel_revision` 和 `previous`），旧绑定原样保留；托盘的段、坐标与通行号不变。组记录写入 `relabels` 表，被接受的复核写入 `checks` 表并发出 `FIELD_CHECK` 决定；回执的 `RELABEL` 决定列出整组变更与复核。请求仍受 `request_id` 幂等约束：重开库后原样重送只返回原回执。

### 换签如何管到两次实际交接

换签把一个新的“换签纪元”（该请求的 revision）盖在新绑定上。步进在两个交接点核对当前纪元的授权：

1. **闸后合流放行**（`buffer.admit` 前的 `relabel.enforce_pending`）：`pending` 里的旧等待项若已不能匹配现行绑定且没有本纪元复核，立即作废——删除 `pending` 行、在 `cancels` 表另记一笔（内含原 `routes` 闸位裁决快照），发出 `RELABEL_CANCEL`，并经既有异常通道把盘转送 E（`RELABEL_REDIRECT`）。原读样、`routes` 裁决和 `handoffs` 一律不改写。E 满时 `reject_to_e` 发 `EXCEPTION_WAIT`（`cause=RELABEL_UNAUTHORIZED`），实体留在原线末端继续占位，后续每拍由 `relabel.advance` 重试，直到 E 腾出。
2. **装载端**（`loading.finish`）：盘走到 M 末端时先取 `relabel.authority`。无当前纪元授权则发 `LOAD_DECISION`（`reason=RELABEL_UNAUTHORIZED`、`candidate=null`）并走既有异常通道，绝不装机；E 满同样原地等待。

授权有三种，回执的 `LOAD_DECISION` / `MERGE_DECISION` 以 `authority` 字段指出实际依据：

- `TICKET`：该盘当前通行号下的票与现行绑定的版本、标签（及航班槽位）完全一致——未经过读点的盘在换签后用新标签正常读样，即得到这种授权；
- `FIELD_CHECK`：换签时随报的逐盘复核精确匹配本换签纪元、盘、通行号、袋与新标签。本台架选定的做法是**逐盘接续**：这份复核接续那张原本有效的票，回执通过 `authority.check.relabel_request` 指出凭哪份复核放行；原票仍记在旧绑定下、状态不变。
- `LEGACY`：现行绑定不是换签产生的（例如尚未换签，或异常台更正后重投产生的新绑定），沿用原票/路由链。

关键边界：复核只对它所对的那一笔换签纪元有效。之后再发生一笔换签（即使标签字符串变回原样），现行绑定的 `relabel_revision` 已变，旧票（绑定版本不符）和第一次换签的复核都不能为最后一次换签作证；必须有新复核或换签后的正常读票。所有路径仍服从原拍序、净空、轮询仲裁、回空背压与截载规则。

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

`show` 接受 `--tick`、`--tray`、`--bag`、`--flight`。指定拍包含该拍的全部已提交即时命令，并从原始请求重建快照。输出 `snapshot`、`desk`、`unit_totals`、`totals` 和 `history`，其中 `history` 元素包含 `input` 和 `receipt`。`audit` 在独立 SQLite 内存库重放原始请求，核对请求身份、回执、实体快照和封存清单。差异报告 `tick`、`table`、`entity` 及 `AUDIT_MISMATCH`。原库通过只读连接打开。

| 业务结果 | 理由码 |
| --- | --- |
| 读样 | `MATCH` 命中，`MISREAD` 失读，`TAG_MISMATCH` 标签不一致，`WINDOW_MISSED` 越过签票窗口 |
| 冻结 | 保留读样失败原因，或使用 `TICKET_IMMATURE`、`BINDING_CHANGED`、`TICKET_CONSUMED`、`BOUNDARY_M` |
| 合流 | `MERGE_CAPACITY` 容量满，`MERGE_CLEARANCE` 净空不足，`ROUND_ROBIN_WAIT` 本拍已有赢家，`ADMITTED` 已接收 |
| 装载 | `CUTOFF` 已截载，`UNKNOWN_SLOT` 槽位不存在，`SLOT_OCCUPIED` 槽位已占，`OVERWEIGHT` 超重，`OFF_CENTER` 偏心，`RETURN_FULL` 回空满，`ACCEPTED` 已装 |
| 换签交接 | `RELABEL_UNAUTHORIZED` 换签后拿不到当前纪元授权（旧票/旧等待项/旧复核均失效），取消放行并走异常通道 |
| 转移及占位 | `EXCEPTION_FULL` 保留原位并带 `cause`，`UNLOADED` 卸包送 R，`EMPTY_RETURNED` 回池，`LINE_MOTION`、`MERGE_MOTION`、`RETURN_MOTION` 表示段内运动，`OPENING_POSITION` 为具名初始位置 |
| 即时操作证据 | `OPENING` 初始化绑定，`FEED` 投入，`CORRECT` 台位更正，`MERGE_OFFER`、`LOAD_OFFER` 为独立交接。更正的绑定记录保留调用者给出的 `reason` |
| 换签证据 | `BINDING` 追加绑定（换签同样发出，绑定带 `kind:"RELABEL"`），`RELABEL` 整组登记，`FIELD_CHECK` 一条现场复核成为接续授权，`RELABEL_CANCEL` 旧等待项作废，`RELABEL_REDIRECT` 作废盘转 E；交接决定的 `authority.kind` 为 `TICKET`、`FIELD_CHECK` 或 `LEGACY` |

退出 0 表示命令接受或幂等重放。步进可以同时包含多个业务阻塞与拒收决定。退出 2 表示命令、输入或审计拒绝，JSON 错误使用 `ok:false` 和 `reason`。退出 3 表示 SQLite 存储失败 `STORAGE`。`argparse` 的语法错误会直接输出用法。拒绝码按来源如下。

- 输入解析和结构使用 `INPUT_FILE`、`INVALID_JSON`、`DUPLICATE_KEY`、`NON_INTEGER_NUMBER`、`FIELDS`、`ARRAY`、`MAP`、`IDENTIFIER`、`INTEGER_RANGE`、`COMMAND`。
- 存储与请求检查使用 `SCHEMA_VERSION`、`NOT_SEEDED`、`ALREADY_SEEDED`、`REQUEST_CONFLICT`、`REVISION_CONFLICT`、`TICK_CONFLICT`。
- 开账检查使用 `UNKNOWN_BENCH`、`LINE_CONFIG`、`CENTER_RANGE`、`DUPLICATE_ENTITY`、`SCENARIO_SIZE`、`OPENING_LOAD`、`POSITION_CREDENTIAL` 以及槽位和质量相关码。
- 投入、更正和独立承接检查使用 `UNKNOWN_LINE`、`LINE_FULL`、`UNKNOWN_TRAY`、`UNKNOWN_BAG`、`UNKNOWN_FLIGHT`、`UNKNOWN_SLOT`、`BAG_NOT_WAITING`、`TRAY_NOT_EMPTY`、`NOT_AT_DESK`、`BINDING_REVISION`、`LABEL_TAKEN`、`CUTOFF`、`WRONG_BENCH`、`BOUNDARY_CREDENTIAL`、`TERMINAL_OCCUPIED`、`MERGE_CAPACITY`、`MERGE_CLEARANCE`。
- 换签组检查使用 `BAG_LOADED`（参加者已装）、`CHECK_NOT_EFFECTIVE`（复核与本笔生效绑定/盘/通行号不对应），并复用 `FIELDS`、`ARRAY`、`DUPLICATE_ENTITY`、`IDENTIFIER`、`INTEGER_RANGE`、`UNKNOWN_BAG`、`UNKNOWN_TRAY`、`BINDING_REVISION`、`LABEL_TAKEN`。
- 步进资格用 `INELIGIBLE_SLIP`、`INELIGIBLE_READ`。状态校验使用 `READ_INVARIANT`、`BAG_TRAY_INVARIANT`、`IDENTITY_INVARIANT`、`BAG_STATE_INVARIANT`、`PIECE_INVARIANT`、`FLIGHT_INVARIANT`、`PENDING_INVARIANT`、`CAPACITY_INVARIANT`、`POSITION_INVARIANT`、`SPACING_INVARIANT`、`TRAY_IDENTITY_INVARIANT`、`CONSERVATION_INVARIANT`。

## 拍序与实算结果

每拍先封存到截止拍的航班，再推进原有 E/R，随后推进 M 旧盘、推进并冻结 A/B、处理支线异常请求、仲裁 M 入口。新进段盘下一拍才运动。M 头盘满足 `y=min(L,x+v)`，后盘还受前方留段盘坐标减间距约束。入口看旧盘移动后的最后坐标和当前容量。装载对重量求和，对每袋重量乘槽臂求矩，再用 `Cmin*W ≤ J ≤ Cmax*W` 进行包含端点的比较。

下面的坐标和重量由 `demo` 的夹具回执与断言复算。各行独立开账。

| 场景 | 拍末坐标与实算结果 |
| --- | --- |
| 扫描正常 | 第 1 拍 A@6 签票，第 2 拍 M@0，第 3 拍 M@4，第 4 拍装 F，2 g、4 g·cm、2 cm，空盘 R@0，第 5 拍 R@3，第 6 拍回池 |
| 失读重送 | 第 1 拍 A@6，第 2 至 4 拍 E@0、E@3、E@6，旧版本更正不改变占位。第 5 拍重读，第 6 拍进 M，第 8 拍装 G，2 g、4 g·cm、2 cm，F 封存为空 |
| 滑移与延迟 | −2 cm/拍使第 1 拍 A@4，可签票。+2 cm/拍使第 1 拍 A@8，跨读点但越窗。延迟 2 拍的票到第 3 拍才成熟，第 2 拍已冻结入 E |
| 合流与截载 | 第 2 拍 A 先进 M@0，第 3 拍 A 在 M@4、B 在 B@10，净空 4 小于 5。第 4 拍 A 卸载后 B 入 M@0，第 5 拍 B 到 M@4。截止拍 7 时，第 6 拍装 B，F 为 4 g、4 g·cm、1 cm。截止拍 6 时，F 仅封存 A 的 2 g、0 g·cm，B 第 6 拍退 E@0，第 8 拍到 E@6，更正后第 12 拍装 G，2 g、4 g·cm、2 cm |
| 槽位偏心 | 期初 4 g、−8 g·cm。加 2 g 到 +2 cm 时，结果 6 g、−4 g·cm、−2/3 cm。改到 +6 cm 时，候选 6 g、4 g·cm、2/3 cm，原单元保持 4 g、−8 g·cm，第 4 拍实退 E@0。第 6 拍从 E@6 更正，第 10 拍提交前中断重开仍在第 9 拍，同键重试装一次，第 11 拍封存 |
| 回空背压 | 初始头尾 M@8、M@3，旧空盘 R@0。第 1 拍 M@8、M@3 不变，旧空盘 R@3。第 2 拍旧盘回池，头卸载进 R@0，尾到 M@7。第 3 拍尾到 M@8，R@3 仍满。第 4 拍尾卸载进 R@0，M 为空，两件均已装 |
| 换签逐盘接续 | `joint` 原参数只投 P1：第 1 拍 T1@6 以 `tag-P1` 签票，第 2 拍 T1 进 M@0；同拍（tick 2）互换 P1/P2 标签并附 T1 通行号 1 的现场复核，P1/P2 各追加绑定 rev2，T1 位置与通行号不变。第 3 拍 T1@4，第 4 拍装载端以 `FIELD_CHECK` 接续装入 F 的 `plus`（2 g、4 g·cm、2 cm），T1 进 R@0，第 5 拍 F 封存清单含 P1 |
| 换签排队作废与二次换回 | 双投时第 1 拍两盘正常读签，第 2 拍 T1 进 M@0、T2 以 `ROUND_ROBIN_WAIT` 留在 B@10；同拍换签只报 T1 复核。第 3 拍 T2 的旧等待项被 `RELABEL_CANCEL` 作废并转 E@0（原 `TICKET_CONSUMED` 裁决保留），第 4 拍 E@3，T1 凭复核装 F；第 5 拍 F 清单含 P1、T2 到 E@6。若在第 3 拍后把标签原样换回且不附复核（新换签纪元 rev7），第 4 拍 T1 在 M 末端得 `RELABEL_UNAUTHORIZED` 转 E@0，第 5 拍 F 空封；旧票（绑定 rev1）与第一次复核（rev5）均不能为末次换签作证。E 满时被作废盘留在原线末端，`EXCEPTION_WAIT` 带 `cause=RELABEL_UNAUTHORIZED`，E 腾出后下一拍转 E |

事务通过 `BEGIN IMMEDIATE` 串行校验请求、版本与状态，原始事件、实体变更与回执一起提交。测试使用提交前故障注入和独立连接验证回滚与版本竞争。正常使用可在丢失回执时原样重送请求。
