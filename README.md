# DOWNLOAD 下载任务台账

**[查看已发出的下载任务](docs/tasks/README.md)** · [登记一项任务](docs/task-onboarding.md) · **[查看已有数据资产与覆盖图](docs/assets/README.md)** · [查阅下载参数与经验](docs/data-sources.md)

这里按一次下载指令记录目标、进度、存放位置和可以复用的配置。新需求先查已有覆盖，再确定需要补取的部分。使用同一 ECMWF 账户时，按任务串行推进，已有订单先查状态再续跑。各组年度任务可在当前批次传输时[预提交下一笔订单](docs/data-sources.md#年度订单预提交)。

## 全国 ERA5 再分析任务

负责客户端 `workstation-fc01` 的 [era5-china](catalog/research/clients/workstation-fc01.json) 正在运行。完整范围、15 个变量、直连/Range 恢复配置与完成验收标准见[任务说明](docs/tasks/era5-china.md)。代码由原 ERA5 工程保管，本仓库记录可共享的任务参数和截至 2026-11-25 23:06 CST 的进度快照。公开仓库不保存 CDS 凭据、请求 ID、绝对路径、原始数据或续跑状态。

## ECMWF 分组历史预报下载

范围为 2020—2025 年，前四组采用中国及周边矩形 72–137°E、0–55°N，海运组的大气场和海浪场均取全球。各组规则输出网格 0.25°，每天 00、12 UTC 两次起报。参数编号、分组、业务时效分界和步长见 `plan.json`。

## 任务与数据明细

| 要查什么 | 文件 |
|---|---|
| MARS 各组各年的计划及执行记录 | [年度任务表](catalog/tasks.csv) |
| 已有哪些文件，放在哪里 | [数据位置索引](catalog/assets.csv) |
| 如何定位年度文件、登记验收结果 | [年度数据登记说明](docs/clients.md) |
| 多来源研究项目、数据储备与下载任务 | [研究数据目录](catalog/research/README.md) |
| 如何复现测速、解释耗时 | [测速说明](docs/benchmark.md) · [四单实测结果](benchmarks/hydrodynamics-2024.json) |

## 五组清单

| 组名与命令参数 | 产品层次 | 完整字段清单 |
|---|---|---|
| 水动力 hydrodynamics | 大气单层 | `tp 2t 2d 10u 10v ssrd strd sp tcc` |
| 流域水文 hydrology | 大气与陆面单层 | `tp sf 2t 2d 10u 10v sp ssrd strd e sro ssro sd swvl1 swvl2 swvl3 swvl4` |
| 新能源 energy | 近地面、100 米风和云辐射 | `100u 100v 10u 10v 2t 2d sp ssrd fdir tcc lcc mcc hcc` |
| 天气 weather | 大气单层 | `tp 2t 2d 10u 10v sp msl tcc tcwv` |
| 天气 weather | 850、700、500、200 hPa，每层相同 | `gh t u v q` |
| 海运 shipping | 大气单层 | `10u 10v msl vis` |
| 海运 shipping | 海浪单层 | `swh mwd mwp pp1d shww mdww mpww shts mdts mpts` |

- 水动力的九项依次是总降水、2 米气温、2 米露点、10 米纬向与经向风、地表向下短波与长波辐射、地面气压、总云量。
- 流域水文另关注降雪水当量 sf、总蒸发 e、地表径流 sro、地下径流 ssro、积雪水当量 sd 和四层土壤体积含水量 swvl1–4。径流分量单位为水深，转换为断面流量需要汇流计算。累计量按原窗口、单位和符号处理。
- 天气组用海平面气压 msl 和整层水汽 tcwv 配合地面场；高空为位势高度 gh、温度 t、风分量 u/v、比湿 q。低层风湿诊断水汽输送，500 hPa 高度刻画槽脊，200 hPa 风分析高空急流。山地诊断用地面气压筛掉地下等压面。
- 新能源组保存轮毂附近的 100 米风分量、地表总向下短波 ssrd、地表水平面直射太阳辐射 fdir，以及总云量 tcc 和低、中、高云量 lcc/mcc/hcc。fdir 是水平面直射分量，光伏应用时区分于法向直射辐照度。
- 海运组保留 10 米风、海平面气压和能见度 vis。海浪按“高度、方向、周期”分开：混合浪 swh/mwd/mwp，谱峰周期 pp1d；风浪 shww/mdww/mpww；总涌浪 shts/mdts/mpts。海浪格点保留海陆掩膜和缺测，大气与海浪均采用全球 0.25° 网格，90°N–90°S、0–359.75°E，经度接缝不重复；海浪场有效范围取决于模式海域。

## 取到每次起报的业务终点

2024-11-12 06 UTC 起实施 IFS 49r1。对所选 00/12 UTC 的大气确定性和 WAM 确定性预报，2024-11-12 00 UTC 及此前取到 +240 h，2024-11-12 12 UTC 及此后取到 +360 h。保留原来的输出密度：0–72 h 每 3 h，从 +78 h 起每 6 h。每次起报分别有 53 或 73 个计划时效。2024 年 633 次旧制起报和 99 次新制起报归入同一起报年。跨升级点分开请求，年度末的有效时间可以进入次年。

上述上限是业务产品时效，目标字段在账户档案中的实际返回覆盖须经 GRIB 消息核验。累计字段的 +0 h 按返回情况保留。缺少任何要求的正时效、层次或起报会阻止该包标为完整。第 11–15 天可单独用早年的中期集合研究；次季节与季节预报有自己的起报、成员和统计窗口，需另立清单。

## 使用

从仓库根目录执行以下命令。已验证的环境为 Windows、Python 3.12、ecCodes 2.43.0 和 ECMWF Web API 客户端 1.7.0。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run.ps1 plan -Group weather -Year 2024
```

请使用自己的 ECMWF MARS 历史档案账户。可以按客户端标准方式配置用户主目录的 `.ecmwfapirc`，或在本仓库根目录建立同格式的 `.env` JSON 文件，包含 `url`、`key` 和 `email` 三个字段。预览下载计划无需密钥。正式下载前用 `check` 检查网络、凭据配置和解码环境，再运行测速及年度下载。

```powershell
.\run.ps1 check -Group hydrodynamics
.\run.ps1 benchmark -Group hydrodynamics -Year 2024
.\run.ps1 year -Group hydrodynamics -Year 2024
```

以上命令默认保存到 `output`。可为各次运行指定相同的 `-DataRoot` 以复用已核验数据。其他平台可直接运行 `python download.py --help` 查看等价参数。

按水动力、流域水文、新能源、天气、海运顺序逐组推进。默认只运行水动力组。显式指定 `-Group all` 时按上述顺序下载指定年份，各组独立落盘。各组年的执行状态见[年度任务表](catalog/tasks.csv)。

MARS 目录查询、下单、状态轮询和结果传输均使用系统路由直连，忽略代理环境变量及系统 HTTP 代理。`check` 生成的 `connection.json` 应显示 `network_mode` 为 `direct`。如果 VPN 接管系统路由，需让 ECMWF 流量走本地直连。

五个组的年度生产下载默认按产品和自然月合单。程序保留已核验文件与已提交订单，将当月连续缺失且预报时效相同的起报合为一单。按同产品、同变量组合的已核验 GRIB 估算下载体积并留 10% 余量，无样本时按目标网格估算。预计超过 50 GB 或 60 万场时才因大小拆单。目录仍检查字段覆盖，磁带数量单独记录。下载当前批次时[预提交下一笔订单](docs/data-sources.md#年度订单预提交)。[ECMWF 文件大小上限](https://confluence.ecmwf.int/spaces/WEBAPI/blog/2015/04/29/65223787/Limit%2Btarget%2Bsize) · [场数上限](https://confluence.ecmwf.int/spaces/WEBAPI/blog/2015/04/01/65223785/Limit%2Bnumber%2Bof%2Bfields)

批量队列按组完成 2020–2025 年，再推进下一组。顺序为水动力、流域水文、新能源、天气、海运。已核验年份直接复用，海运逐年估算存储需求后再提交年度批次。

流域水文组可用 `./run.ps1 year -Year 2020 -Group hydrology` 补取指定年份。每单只请求 9 个附加变量 `sf e sro ssro sd swvl1 swvl2 swvl3 swvl4`，其余 8 个变量引用同年已核验的水动力组归档。

### 水动力组本机监控

```powershell
.\.venv\Scripts\python.exe dashboard.py
```

打开 `http://127.0.0.1:8765`。总览每 5 秒更新各年核验进度，默认跟随当前下载年份。点击年份可查看当年的月度状态、实时传输和批次用时。点击「跟随当前任务」恢复自动切换。将下载输出保存为 `.local/hydrodynamics-年份.stdout.log` 和对应 `stderr.log` 以显示更多运行阶段。续跑日志可以在 `.stdout.log` 前加后缀。自定义数据根时，让面板的 `--root` 指向同一目录。

输出目录为 `full_range/组名/surface|pressure|wave/`；全球海运产品在对应目录再加 `global/`。各包分别保留配置、连接与测速日志以及年度 GRIB 和核验结果。

## 水动力组同磁带试取

每个订单始终包含同一起报全部九个要素和全部计划时效。在 2 月（+240 h）和 12 月（+360 h）各做一次单起报对照及一次尝试扩大批量的试取，两轮变换先后顺序，使用不同日期。每组条件只测一个订单。最多四个数据订单，任何时刻本进程仅等待一个在途请求；实际完成的样本可在合并全年时复用。

逐年下载先查候选合单的 LIST, OUTPUT=COST。常规批量最多 8 个连续起报。场数符合预期且为 0 带时直接取数。其他情况再查询首起报作基准，并按可用批量从大到小回退，已查询的批量在此次选择中复用。首个起报为磁盘在线时只接受 0 带，涉及 1 带时只接受至多 1 带。成本返回缺失或单起报需多带时停止。目录估算反映查询时的存储状态，数据位置和排队策略可能变化。`-Batch` 指定常规候选上限。

每轮至多 5 个目录请求；整个试验上限为 10 个目录请求加 4 个数据订单，一笔完成再提交下一笔。原始成本在 年份/cost/，查询字段数、物理磁带数和目录耗时在 costs.jsonl。timings.jsonl 记录 Web API 等待激活、档案等待和处理、传输与核验时间。report 汇总至 tape_pilot_年份.json，仅在同轮两次实际采用不同批量且预计带数一致时计算每起报等待时间差。另列计入所有目录查询开销的端到端秒/起报。日志未观察到激活状态时，独立等待指标留空。两轮观察只供初选，不能由此断定所有日期存在统一最优批量。
天气组等压面从 MARS 请求位势 `z`（129），按 IFS 标准重力加速度 9.80665 m/s² 换算为位势高度 `gh`（156，gpm），再按原计划核验四个层次的五个变量。[ECMWF 位势高度换算说明](https://confluence.ecmwf.int/spaces/CKB/pages/158636068/ERA5%2Bcompute%2Bpressure%2Band%2Bgeopotential%2Bon%2Bmodel%2Blevels%2Bgeopotential%2Bheight%2Band%2Bgeometric%2Bheight)

目录查询回执保存在年度目录的 `cost/*.list.json`，收到结果并解析后清理。传输超时可从同一结果重试。月度目录场数不足时先复查一次，仍有缺口则保留缺口记录，待补齐后再验收全年。

逐批与年度核验包括起报、时效、有效时间、字段、等压面层次、网格、累计窗口、重复和缺失。年度归档采用流式拼接，需同时容纳原批次和年度输出。
## 2024 年水动力组实测

四个订单共核验 18 次起报、10,206 个字段，数据总量 1.178 GB。两个时段的单起报和合单均由 MARS 目录报告为 0 张磁带。

| 时段 | 时效上限 | 单起报（秒/起报） | 8 起报合单（秒/起报） |
|---|---:|---:|---:|
| 2 月 | +240 h | 158.032 | 111.488 |
| 12 月 | +360 h | 177.610 | 204.828 |

用时包含目录查询、服务端处理、传输与本地核验。每种组合在每个时段各测一次，2 和 4 起报未单独计时。上述实测使用先查单起报的旧顺序。发布版已改为先查合单；按这四单的旧日志，2 月和 12 月的合单各可省一次目录查询（36.328 和 148.953 秒）。新顺序的端到端耗时尚待重新实测。

部分 ECMWF GRIB1 表 128 的累计场只编码预报端点，包括降水、辐射以及流域水文组的降雪 `sf`、蒸发 `e`、地表径流 `sro` 和地下径流 `ssro`。新能源组的直射太阳辐射 `fdir` 在表 228 中也有这种编码。脚本接受这些字段的原始编码并保留原始报文。解释统计窗口时须结合产品的累计定义。

官方依据：[IFS 49r1 实施与大气、海浪时效表](https://confluence.ecmwf.int/spaces/FCST/pages/414584216/Implementation+of+IFS+Cycle+49r1) · [IFS 大气变量](https://www.ecmwf.int/en/forecasts/datasets/set-i) · [WAM 海浪变量](https://www.ecmwf.int/en/forecasts/datasets/set-ii)。

MARS 磁带成本查询文档：[Access MARS](https://confluence.ecmwf.int/pages/viewpage.action?pageId=140379551)。
