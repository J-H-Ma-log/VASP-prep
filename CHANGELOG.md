# 版本历史（v1 → v6.1.2）

> v2 / v3 当时没有单独存档，代码是连续演进的，**无法还原成独立快照**；
> 这里按功能阶段如实记录"每一版做了什么、为什么改、怎么验证"。
> Git 里只有当前代码的提交与 `v4.0.0` 标签；往后每改一次就多一个提交。

## v6.1.2 — 余额不足（402）给出可执行提示（2026-12-04）

**背景**：用户把记忆层切到硅基流动后，"测试连接"一直报
`HTTP 402: {"code":30001,"message":"Sorry, your account balance is
insufficient"}`，看上去像 key 或地址配错了。实际是：硅基流动的免费
embedding（bge-m3）也要求**账户余额 ≥ 0**，新号余额常为 0，连免费模型
也返回 402；充 ¥1 即可。界面上只说"测试失败"用户无从判断。

**修改**

- `llm._http_reason`：新增 402 分支——"云端账户余额不足（免费模型也要求
  余额为正）；充值任意金额后再试"，不再混进 401/403 的 key 文案。
- `memory.balance_hint()`（新）：识别 402/balance/insufficient/余额/欠费，
  返回一句可执行提示——"云端账户余额 ≤ 0：硅基流动连免费 bge-m3 也要求
  余额为正，充值任意金额（¥1 即可）后重试；这期间自动使用本地 Ollama。"
- `/api/memory/test` 的 fallback 响应带 `hint` 字段；网页记忆卡在
  "云端不可用 → 已自动改用本地 Ollama"下面直接显示这条提示。

**验证**

- test_llm_messages：402 → 含"余额"且不含"API key"；
- test_memory：402 / insufficient / "余额不足" 三种写法都出提示，
  401/断网/空串不出提示；
- test_webui：fallback 响应 `hint` 含"¥1"与"余额"；
- 全量 579 项，仅 `test_db` 3 项既有环境失败（本机已配 MP key）。

## v6.1.1 — 修复智能体"写入失败"：留空名称与重名后缀（2026-12-04）

**背景**：用户上传 BN 结构、扩成 9×9×1 后点「写入输出目录」，红字报
"写入失败，暂存未动"。排查发现两个页面承诺没兑现的问题：

1. 输出名称留空时，网页写着"留空 = 源目录名_out"，但后端
   `agent_service.write()` 收到空名字直接抛"输出名称不能为空"；
2. 网页写着"同名自动加 `_2`"，后端却只会抛 `FileConflict`。

**修复**（`vasp_core/agent_service.py`）

- 空名字回退到 `<源目录名>_out`（再空则 `agent_out`）；纯特殊字符
  （如 `///`）仍明确报错，不猜。
- 目标目录已存在时自动找 `_2`、`_3`……（`_free_out_dir`），绝不覆盖；
  上限 `_999`。
- 前端失败提示带上完整原因（"写入失败，暂存未动：<原因>"），
  不再只显示一句笼统的话。

**验证**

- `tests/test_agent_service.py`：原"重名被拒"改为"自动加 `_2` 且旧目录
  原样保留"；新增"留空 → `<源目录名>_out`、再写一次 → `_2`"；
  18 项全绿。
- 全量 576 项，仅 `test_db` 3 项既有环境失败（本机已配 MP key）。

## v6.1.0 — 自动注入记忆（对标 VASPilot 的 CrewAI memory）（2026-12-04）

**背景**：v6.0.x 的记忆只有 `search_history` 工具，要模型**主动**去查；
4B 级本地模型几乎从不调用，体感就是"没有记忆"。VASPilot 用的是 CrewAI
`memory=True`：每个任务开始前框架自动检索短期/实体/长期记忆并注入
prompt，模型不需要做任何事。

**新增**

- `vasp_core/automemory.py`：**关键词召回**（不依赖 embedding，纯标准库）。
  - 提取材料式（MoS2、BN、In2Se3）、算法名（optPBE/optB88/optB86b/
    rev-vdW-DF2/vdW-DF2/rVV10/SCAN/D3/D4/TS/MBD）、参数（IVDW=11、
    ENCUT=500…）、操作词（扩胞/旋转/平移/真空/赝势/迭代…）、历史路径
    （runs/xxx、batches/xxx）。
  - 打分按类目加权（材料 3.0、参数/算法/路径 2.0、操作 1.0），加 30 天内
    时近加成；命中不够时退化为"最近 2 条"提示，而不是给空。
  - 输出受 `top_k`（默认 3）与 `limit_chars`（默认 800）约束。
- 可选**语义补充**：embedding 可用时在关键词结果之后补充相似度 ≥0.35 的
  条目；不可用就静默跳过——关键词路径永远保底。
- **文本永不丢**：`VectorStore.remember_many` 在 embedding 不可用（未启用/
  端点失败）时仍把文字入库（向量为空）。之前是整批丢，导致"embedding 一
  坏，历史全没"。
- 智能体启动/续接时自动召回：
  - `agent_service.start()` 与 `resume()` 生成注入文本，作为首条 user 消息
    （`seed_summary`），并推一条 notice："已自动注入 N 条相关历史记忆"。
  - `run_agent` 压缩历史时把注入块放进 `carry` 一起保留，不会被压掉。
  - 全程失败静默——记忆层坏了绝不让任务失败。
- 配置：`[agent]` 新增 `auto_memory`（默认 true）、`auto_memory_top_k`（3）、
  `auto_memory_chars`（800）。

**修改**

- `memory.py` 增加 `recent_texts()`（关键词召回的数据源）；`remember_many`
  的单条结果新增 `embedded` 字段，语义从"整批成功/失败"改为"文本必存，
  向量可选"。
- `agent.py` 的 `_compact_messages(..., carry=...)` 支持保留注入块。

**测试**

- 新增 `tests/test_automemory.py`（24 项）：关键词提取、打分排序、预算截断、
  语义补充、最近兜底、store 关闭/空库文案、`remember_many` 降级语义。
- test_memory 相应断言改为"文本入库但无向量"；test_agent_session 新增
  "自动记忆注入后压缩仍保留"。
- 全量 571 项，仅剩 test_db 3 项基线失败（本机已配 MP key），零新增。

**验证**

- 用真实历史任务造库（MoS2 扩胞+旋转、BN 真空、In2Se3 算法对比），检索
  "再做一次 MoS2 的扩胞和旋转，这次用 IVDW=2" → 只命中 MoS2 那条；无关
  请求退化为最近记录；`backend=off` 时返回空且提示"记忆层关闭"。
- 版本四处同步 6.1.0。

## v6.0.2 — 记忆层"实际可用性"如实上报（2026-12-04）

**背景**：用户配 SiliconFlow 云端 embedding，点「测试连接」只看到
`HTTP 402: account balance is insufficient`，以为功能坏了。实际是
**余额为 0**，且本机 Ollama 没启动——两条路都不通，但界面只报了云端的
错，没告诉他"本地其实可以顶上来"。

**修复**

- `POST /api/memory/test` 改成**链路测试**：配置的端点失败时立刻探本地
  Ollama；本地可用 → 返回 200 + `fallback=true`，界面显示"云端不可用
  （原因）；已自动改用本地 Ollama（bge-m3，1024 维）"。本地也不可用 →
  400 同时报两边的错，并给出"启动 Ollama 或充值"的行动指引。
- 隐私/配置错误（没勾"允许云端"、没 key、backend=off）仍然如实 400，
  不被本地兜底掩盖——那是"配错了"，不是"服务暂时不可用"。
- `POST /api/memory/config` 应用后回显 `effective`（实际使用的模型 /
  是否可用）；不可用时界面直接提示"启动 Ollama 或检查云端余额"。

**测试卫生**

- `test_batch` 的默认 `Config()` 原来指向本地 Ollama：机器上 Ollama 一
  启动，每个 batch 预览都会真跑一次本地模型（16s/例、结果不确定）。
  关闭 `cfg.llm.enabled` 后该模块 274s → 2.3s，仍走离线规则。
- test_webui 新增 1 项：云端 402 + 本地可用时，测试连接必须报
  `fallback` 而不是假装失败。

**验证**

- 本机启动 Ollama 后：`bge-m3` 输出 1024 维；`memory.open_store` 实际
  使用本地 `bge-m3`；`search("MoS2 扩胞")` 命中 3 条（case/task）。
- 全量 547 项仅剩 test_db 3 项基线失败（本机已配 MP key），零新增。
- 版本四处同步 6.0.2。

## v6.0.1 — 云端模型直连 + embedding 自动（2026-12-04）

**背景**：用户反馈两件事——DeepSeek 云端模型"还是连不上"（设置页
「测试连接」永远 401，可 key 是刚复制的）；embedding 模型不该让用户
选（"就跟 vaspilot 一样"）。

**根因（三个都是真 bug）**

1. `llm._get_json` 完全不发 `Authorization` 头——`probe`/`list_models`
   探测云端端点一律 401；而 `chat` 是发的，所以"对话能用、测试连接
   永远红"。（实测用户 key 直连 `/models` 与 `/chat/completions` 均 200。）
2. DeepSeek 的 `/models` 列表已改成 `deepseek-flash` / `deepseek-v4-pro`，
   配置的 `deepseek-chat` 是服务端别名——只看列表会误判"模型不存在"。
3. 设置页把 embedding 的**模型名**也摆给用户选（后端/key 需要选，模型
   是后端实现细节）；选了 SiliconFlow 又余额不足（402）时，记忆层整块
   不可用。

**修复**

- `llm._get_json` 支持带 key；`probe`/`list_models` 传 `_api_key(cfg)`
  （本地占位值 `ollama` 不发送）。
- 401/403/404 的报错带上端点自己的错误消息（区分 key 无效 / 余额不足）。
- `probe` 在"模型不在列表"时真发一个 1-token 请求确认别名，能用判在线；
  结果缓存 120 秒（`/api/status` 每次刷新都会探活，不能拖慢页面）。
- 设置页保留"记忆模型"卡（后端/key/地址/允许云端），但**去掉
  embedding 模型输入**：模型是后端实现细节，按后端自动（本地
  `bge-m3`、云端 `BAAI/bge-m3`），跟 vaspilot 一样不需要用户选。
- `memory.open_store`：远程后端解析失败或请求失败时自动落本地 ollama
  `bge-m3`（失败一次即永久切换本会话）；本地也不可用才降级。
- 检索按维度过滤：换 embedding 模型后旧向量跳过，不硬算点积。

**验证**

- 真机：`llm.probe` 对 DeepSeek 返回 available=True（458 ms，reason
  含"服务端别名"）；`/models` 401 消失。
- test_llm_messages 新增 5 项（Bearer 头、占位 key 不发、别名在线/离线、
  401 带端点原话）；test_memory 新增 6 项（远程失败落本地、双失败降级、
  维度不一致跳过、模型按后端自动/显式优先/云端自动）；test_webui 新增
  1 项（应用后落盘 `model = ""` 且回显 model_auto）；全量 546 项零新增
  失败（仅剩 test_db 3 项：本机已配 MP key）。
- 版本四处同步 6.0.1。

## v6.0.0 — 相似材料检索：MP 一键铺算例（2026-12-03）

**背景**：v6 路线图收口（智能体大版本的核心能力）。用户最终目标：
"上传 MoS2 → MP 下所有相似性质材料（不只 MoS2）→ 全部扩 3×3×1 →
上层旋转 60° → 按 IVDW=2,3,11,12,20 + optPBE + kernel 前处理 → 说明
哪个迭代哪个不迭代 → 目录像 BN-input，直接上超算"。v4.9.0（赝势匹配）
与 v5.0.0（算法套件）已就位，本版补齐第一段：相似材料的检索与批量下载。

**新增**

- `vasp_core/similar.py`（新，~230 行）：
  - `build_params`：mode=subset（elements=，含任一源元素）/ same
    （chemsys= 精确体系）/ 数字（elements+nelements 限定元素数）；
    可叠 band_gap_min/max、is_stable、nsites_max——全部是 MP
    `/materials/summary/` 原生参数（2026-12 实测语法；"(0.5,2)" 区间
    写法 400，dimensionality 字段不下发）。
  - `find_similar`：读源 POSCAR 元素 → 分页拉满 limit（封顶 200）→
    Candidate 清单（extra 带 chemsys/带隙/稳定标记/检索模式）；
    `_sort_fields` 不认时自动去参重试。
  - `download_similar`：批量落 `materials/<subdir>/mp_<id>/`（复用
    db.download，POSCAR 16 位小数 + SOURCE.json）；单条失败只记录
    不中断整批；已存在跳过。
  - CLI `python -m vasp_core.similar <POSCAR> [--mode --gap-min/max
    --no-stable --nsites-max --limit --download --subdir --json]`。
- 智能体工具 `find_similar_materials`（只读）与
  `download_similar_materials`（mutating，confirm 闸）→ 工具表 21 → 23；
  vasp_mcp selftest 同步。
- `algorithms.py`：`_write_iterations_summary`——每批产出在输出根写
  **ITERATIONS.md 迭代总表**（每算例迭代轮数、要不要 CONTCAR→POSCAR、
  状态），满足"说明哪个迭代哪个不迭代"。
- 文档：README §25、docs/智能体.md §3 工具表扩到 23。

**验证**

- `tests/test_similar.py` 17 项（FakeMP 打桩 db._http_json：参数语义/
  分页/过滤/limit/无 key 不发请求/批下载+重跑跳过/单条失败不中断/
  find→download 端到端/tools 23）。
- 真网冒烟（双层 MoS2）：same→1 条（MoS2 本身）；subset→37 条跨体系；
  subset+gap 0.5-2→9 条半导体；mode=2→1 条。
- test_tools/test_agent_tools/test_algorithms 计数同步（23）；
  全量 534+ 项仅剩 test_db 3 项基线失败（本机已配 MP key），零新增。

## v5.0.0 — 算法套件：按算法批量产出算例目录（2026-12-03）

**背景**：v6 路线图第二块拼图（全能版）。滑移铁电结合能对比要手排
十几个色散修正算例：IVDW 与 optPBE 的键组互斥（忘注释 IVDW = 白跑）、
vdW-DF 家族要拷 vdw_kernel.bindat、POTCAR 段序要跟 POSCAR 一致、
有的算法要 CONTCAR 反复迭代。用户给出了 BN-input 的手工样板
（`BN-序号-算法` 目录、五件套 + kernel + sub.sh），要求程序化复刻；
并拍板：不止样板里的 20 个——**所有 IVDW 合法值和对应计算包都要支持**，
迭代规则程序内置默认 + 用户可改，sub.sh 模板原样拷贝。

**新增**

- `vasp_core/algorithms.py`（新，~420 行）：
  - `Algorithm` 注册表（23 个）：15 个 IVDW 系（合法值程序化生成）+
    8 个具名（optPBE/optB86b/optB88/vdW-DF/vdW-DF2/rev-vdW-DF2/
    SCAN+rVV10/PBE，键组取 VASP wiki 标准值）；`resolve_algo` 大小写
    宽容别名；`available_algorithms`。
  - `apply_algorithm`：注释 IVDW（comment_keys）→ 写算法键组 → 迭代
    说明；基线没有 IVDW 也补说明行（BN 的 `#   IVDW = 11` 风格）。
  - `run_algorithm_set`：源 POSCAR + 可选 ops（扩胞/层间旋转…）→ 每算法
    一个 `<前缀>-<序号>-<key>` 目录：POSCAR/INCAR/KPOINTS(默认 20 20 1)/
    POTCAR+spec（复用赝势匹配引擎）/sub.sh 模板拷贝/vdw_kernel.bindat/
    ITERATION.md（迭代轮数>1 时）；目录已存在拒绝；单算例失败不中断。
  - CLI `python -m vasp_core.algorithms <源> --algos a,b|--all [--out
    --prefix --ops-json --kpoints --iterations 算法=N --dry-run]`。
- `vasp_core/incar.py`：INCAR_TYPES 加 7 键（LUSE_VDW/AGGAC/PARAM1/
  PARAM2/ZAB_VDW/BPARAM/METAGGA，现 53 键）；GGA 枚举加 MK/ML/RE；
  **DANGEROUS_KEYS 移出 GGA/METAGGA/LUSE_VDW**（算法表要固定写这些键，
  智能体也要能改）；新 `comment_keys(lines, keys)`（幂等注释）。
- `vasp_core/config.py`：`AlgorithmsConfig`（`[algorithms].package_dir`）。
- `vasp_core/service.py`：`algorithms_list` / `run_algorithms_service`。
- `vasp_core/webui.py`：`GET /api/alg/list`、`POST /api/alg/run`
  （confirm 闸，成功记入历史算例「我提交的任务」）。
- 网页第 10 页签「算法套件」：算法勾选（IVDW 系/具名系两组）+ 前缀 +
  K 点 + 计算包目录 + 结果表（目录/算法/状态/文件/issues）。
- 智能体工具 `list_algorithms`（只读）与 `run_algorithms`（confirm 闸，
  支持 ops 与 iterations 覆盖）→ 工具表 19 → 21；vasp_mcp selftest 同步。
- 文档：README §24、docs/算法套件.md（新）。

**验证**

- `tests/test_algorithms.py` 32 项：注册表/apply_algorithm（注释、键组、
  迭代说明）/comment_keys 幂等与新键校验/批量产出 BN 风格目录/POTCAR
  缺元素不中断/sub.sh 缺失只 WARN/重跑拒绝/dry-run/迭代覆盖/tools 21/
  webui /api/alg/* 端到端。
- test_tools/test_agent_tools/test_mcp selftest 同步 21；全量 517 项仅剩
  test_db 3 项基线失败（本机已配 MP key），零新增。
- 冒烟（迷你库 + 双层 MoS2）：`ivdw-11 + optpbe + scan-rvv10` 三目录
  产出齐全；optPBE 的 INCAR IVDW 已注释、kernel 就位；SCAN 的
  ITERATION.md 写明两轮迭代；重跑拒绝；dry-run 不落盘。

## v4.9.0 — 赝势匹配：POSCAR ↔ 赝势库自动配对（2026-12-03）

**背景**：手配 POTCAR 是新手最容易翻车的步骤——元素顺序写错、变体
选错（Mo 与 Mo_sv 的 ENCUT 差一截）、库里缺元素照样拼出半截文件。
v6 路线图的第一块拼图：用户把赝势库放进一个文件夹，工具自己配对。

**新增**

- `vasp_core/potcar.py`（202 → ~500 行）：
  - `scan_library_cached` + 指纹缓存（文件数 + 最新 mtime_ns + 总字节）；
    同 mtime 粒度内改文件靠总字节数兜底也能触发重建。
  - `match_poscar(source, lib_root, *, mapping, priority)`：逐元素匹配
    变体（默认优先级 `_pv → 纯名 → _sv → _d → _h → _3 → _2 → _s`），
    返回匹配表 rows / chosen / total_enmax / issues / ok；mapping 指定
    库里不存在的 TITEL 硬报错；缺元素软失败（表格照常出、issues 标
    ERROR）——预览要能看见缺什么。
  - `write_potcar_for(..., overwrite)`：拼接 POTCAR + POTCAR.spec，
    原子写；已有 POTCAR 一律 FileConflict，显式 overwrite 才覆盖。
  - CLI：`python -m vasp_core.potcar <POSCAR或目录> [--lib DIR]
    [--write] [--out DIR] [--map 元素=TITEL]... [--json]`。
- `vasp_core/config.py`：`PotcarConfig`（`[potcar].pp_dir`，env
  `VASP_PP_DIR` 回退）+ `save_local_potcar_dir`。
- `vasp_core/service.py`：`potcar_status` / `match_potcar_service` /
  `write_potcar_service`。
- `vasp_core/webui.py`：`GET /api/pp/status`、`GET /api/pp/match`
  （?map=Mo=Mo_sv 多值 mapping）、`POST /api/pp/write`（confirm 必填）。
- 网页第 9 页签「赝势匹配」：状态行、源/库目录（带目录选择）、匹配表
  （每元素变体下拉 + issues + ENMAX 合计）、写入；缺元素锁写入按钮。
- 智能体工具 `match_potcar`（只读）与 `write_potcar`（mutating，
  confirm 闸）→ 工具表 17 → 19；`vasp_mcp` selftest 同步 19。
- 文档：README §23、docs/赝势匹配.md（新）。

**修复**

- `/api/pp/match` 不再把匹配表自带的 `ok` 覆盖成 `true`——缺元素时
  网页靠它锁写入按钮（端到端测试抓的）。

**验证**

- `test_potcar_match.py`（新，13 项）：变体选择、优先级、mapping 硬
  校验、指纹缓存重建（改文件后 rebuild）、缺元素软失败、confirm 闸、
  拒绝覆盖、default_lib_root。
- `test_webui.py` 赝势页 5 项（共 106）：status 形状、完整库匹配
  chosen=["Mo","S"]、缺元素 200+ok=false、write confirm 闸 + 落盘
  POTCAR/POTCAR.spec、已有 POTCAR 拒绝且内容不动。
- `test_tools` / `test_agent_tools` 注册与 dispatch 用例同步 19 工具。
- 全量测试零新增失败（基线仅剩 test_db 3 项：本机已配 MP key）。
- 版本四处同步 4.9.0（`__init__` / webui Server 头 / CITATION.cff /
  README bibtex）。

## v4.8.1 — 设置页 key 直通：云端预设配 key 不再靠猜（2026-12-02）

**背景**：用户应用 DeepSeek 预设后 401 反复出现。排查发现两处设计坑：
① 内置预设只带地址与模型名、不带 API key，点「应用」时 key 框根本
不参与——`[llm].api_key` 仍是占位值 "ollama"，发给 DeepSeek 必 401，
而正确姿势（存自定义端点）界面上没有任何提示；② 「测试连接」在 key
留空时会拿 "ollama" 当 key 打出去，得到一个看不出原因的 401。

**修改**

- `/api/llm/test`：云端端点（非回环）key 为空 → 直接 400「必须填
  API key（本地 Ollama 不需要）」，不再发出注定失败的请求。
- `/api/llm/endpoint`：接收表单 key 框；优先级 = profile 存过的 key >
  表单现填的 key。云端预设现在可以"填 key → 应用"一步配好，key 随
  应用落盘 `local.toml`（此前只有存自定义端点才带 key）。云端且两级
  都没 key → 400 并给出两条出路。
- `/api/llm/endpoints` 的 `current` 增加 `api_key_set`；网页「当前生效」
  行在云端端点时标注 key 状态，未配置直接写明"这就是 401 的原因"。
- 网页端点下拉切换时，云端预设的 key 框 placeholder 改为
  「云端端点：在这里填 API key，点「应用」会一并保存」。

**验证**

- `test_webui` 增 3 项、改 1 项（+104 总计）：远程测试空 key 400、
  key 透传进 probe 配置、云端预设带 key 应用并落盘（local.toml 出现
  key）、云端预设空 key 应用 400 + 本地预设不受影响。
- 全量 467 项无新增失败（基线仅剩 test_db 3 项）。
- docs/网页使用.md §15 更新操作步骤。

## v4.8.0 — 历史里显示"我提交的任务"（2026-12-02）

**背景**：历史算例页只显示结构摘要（case），"这是哪句话跑出来的"要靠
猜；而且非智能体写盘（单文件 / 批量 / 层间平移 / 旋转）完全不进记忆库。
用户明确要求：看到自己发出的工作原话；所有写入都记；排进现有列表，
不另开卡片。

**新增**

- `memory.remember_task(store, text, *, dir, source, name, label)`：把
  一次写盘成功的"任务原话 + 产出目录"记为 `kind=task`。store 为 None、
  原话为空、**任何异常**（sqlite / embedding 断网）一律静默返回 None——
  记忆层绝不影响写盘本身。meta 存库前统一 `str()` 归一（调用点常直接传
  WindowsPath，sqlite 绑不了 Path 对象——首版就在这里静默失败过）。
- 三个写盘钩子：`/api/write`（覆盖单文件 / 层间平移 / 旋转，label=
  recipe_write）、`/api/batch/write`（batch_write）、
  `agent_service.write()`（agent_write，走 `_session_memory` 重建库连接）。
- 网页历史算例页：类型下拉新增「我提交的任务」；task 记录显示
  「📝 我提交的任务 · 写入来源（中文）· 时间」，带 **打开目录** 与
  **用智能体继续** 按钮。
- `search_history` 工具 kind 枚举与说明补 `task`（智能体也能查"既往
  提交过什么任务"）。
- 探活报错文案 `llm._http_reason`：401/403 → "API key 无效或没填——云端
  端点要填真实的 key（本地 Ollama 不需要 key）"；404 → "地址不对——检查
  base_url 是否以 /v1 结尾"；probe() 与 list_models() 共用。用户在设置页
  看到"HTTP 401（端点可能不是 OpenAI 兼容）"无法照着修，即此问题。

**验证**

- 新增 `tests/test_llm_messages.py` 4 项；`test_memory` 增
  `RememberTaskTests` 3 项（共 29 项）；`test_webui` 增 2 项端到端：
  `/api/write` 后 kind=task 可查（原话 / dir / label / source 全对 +
  降级库不影响写入成功）、智能体写入后任务入库——Path 归一 bug 只有
  这种"走 HTTP 再查库"的测试能抓到，单测传的都是字符串。
- 全量 464 项无新增失败（基线仅剩 test_db 3 项：本机已配 MP key）。
- 文档：README §21 补 task 说明、docs/记忆与历史.md 新增 §9、
  docs/网页使用.md 新增 §14.1；版本四处同步 4.8.0。

## v4.7.0 — 设置页：云端模型与双模型同屏（2026-12-01）

**背景**：双模型并行架构 v4.5.0 就已存在（`[llm]` 对话模型与 `[memory]`
embedding 模型零耦合），但云端对话模型要手改 toml 重启，`[memory]` 没有
网页入口，两个模型的健康状态也不同屏。

**新增**

- 网页第 8 个页签 **设置**（`#page-settings`，单列）：对话模型卡 +
  记忆模型卡同屏；页头新增 `memoryBadge` 徽章（refreshStatus 顺带刷新，
  与 modelBadge 并列——双模型健康一屏看完）。
- `config.py`：`LLM_PRESETS` 四预设（ollama-local/deepseek/siliconflow/
  openai）；`Config.llm_profiles`（`[llm.profiles.<名字>]` 嵌套表，
  tomllib 3.11+ 真解析，旧 Python 优雅退化为空）；通用
  `_set_section_key(section, updates)`（单键替换/插入/追加，段内顺序
  保持）；`save_local_llm_endpoint` / `save_local_llm_profile`（名字限
  `[A-Za-z0-9_-]{1,40}`，防点号写歪嵌套；整块替换同名 profile）/
  `save_local_memory_config`（backend 白名单 + confirm_remote TOML 布尔）。
- `webui.py` 7 条路由：`GET /api/llm/endpoints`（预设+自定义合并，
  `_merged_llm_profiles`：同名 profile 只覆盖连接参数、label/builtin
  保持预设；key 永不回显，只有 api_key_set 布尔）、`POST /api/llm/test`
  （表单参数临时探活不动配置）、`POST /api/llm/endpoint`（应用端点：
  落盘 + 内存 CFG.llm 生效 + probe；运行中会话已捕获自己的配置不受
  影响）、`POST /api/llm/profile/save`、`GET|POST /api/memory/config`
  （应用后重建记忆库单例——`open_store(use_cache=False)`：缓存按路径
  不按配置，不关缓存会拿回旧端点的库）、`POST /api/memory/test`
  （resolve_endpoint 隐私门 + probe 返回 dims/延迟）。
- `web/index.html`：设置页两卡（端点下拉预填、测试/应用/存自定义、
  记忆层 backend/模型/key/confirm_remote/测试/应用）；应用记忆配置后
  自动刷新历史算例页。

**修复**

- `/api/llm/test` 初版把 LlmConfig 直接传给 `llm.probe`——probe 读
  `cfg.llm.*` 需要完整 Config，AttributeError → 500；包一层
  `Config(llm=...)` 修复。

**验证**

- `test_webui` 增 `TestSettings` 9 项（端点列表形状、离线测试、参数
  校验、应用+持久化（probe 打桩不打外网）、未知端点、profile 保存合并
  与 key 绝不回显、memory 配置读取与应用 off、非法 backend、记忆测试
  离线与远程未确认）——`LOCAL_CONFIG_FILE` 指进测试 tmp，CFG 全字段
  addCleanup 还原，绝不写仓库配置、绝不污染真实记忆库。
- 全量 402+ 项无新增失败（基线仅剩 test_db 3 项：本机已配 MP key）。
- 版本四处同步 4.7.0；README §22、docs/网页使用.md §15、CHANGELOG 本节。

## v4.6.0 — 历史算例页：记忆库搬上网页（2026-12-01）

**背景**：v4.5.0 的 embedding 记忆库只有命令行和智能体内部工具两个入口，
用户在网页上看不到也用不上。历史算例模块的"地基"（向量库、索引、检索、
隐私门）已就位，这一版把脸面建起来。

**新增**

- 网页顶部第 7 个页签 **历史算例**（`web/index.html` `#page-history`）：
  库状态行（后端/模型/条数）、语义搜索框（留空 = 按时间浏览）、类型
  过滤（case/tool_result/session_summary）、「重新索引」按钮；每条算例
  记录带 **打开目录**（受限环境自动退回网页内目录视图）与
  **用智能体继续**（填源目录 + 切页签 + 聚焦任务框）两个按钮——检索到
  的历史直接变成下一步工作的起点。全部 DOM 用 `textContent` 构建
  （记录文本是模型输出，不做 innerHTML 拼接）。
- `memory.py`：`VectorStore.list_recent(kinds, limit)`——按时间倒序浏览
  （无分数），降级库返回 `([], reason)`。
- `webui.py` 三条路由：`GET /api/memory/stats`（嵌套 stats）、
  `GET /api/memory/list`（query 语义检索 / 无 query 浏览）、
  `POST /api/memory/index`（roots/limit 校验）；模块级
  `_memory_store()` 单例（网页与智能体共用同一 sqlite 连接，测试可替换
  `webui._MEMORY_STORE` 指向临时库）。

**验证**

- `test_memory` 增 `ListRecentTests` 4 项（倒序 / kinds 过滤 / 降级 /
  limit）；`test_webui` 增 4 项（stats 形状 / 浏览+搜索+kind 过滤 /
  index 校验与打桩——`index_runs` 打桩绝不碰用户真实库 / limit 非整数
  400）。
- 真机冒烟（本机 Ollama bge-m3 在线、库内 7 个算例）：stats/browse/
  语义搜索「MoS2 层间旋转」→ MoS2 算例相关度 0.55+ 排前 / kind 过滤
  全部通过。
- 版本四处同步 4.6.0；README §21、docs/网页使用.md §14、
  docs/记忆与历史.md §8、CHANGELOG 本节。

## v4.5.0 — 上下文预算、embedding 记忆与多结果会话（2026-12-01）

**背景**：v4.4.1 实测长任务（"扩胞一份，再旋转 60° 一份"）只产出一个
结果且最终答非所问。从 trace（会话 20261201-183231-428b8b）确诊三重
根因：① 12 轮对话 ~30KB（约 1 万 token）远超 Ollama 默认上下文，从头部
静默截断，系统纪律与最初任务被丢掉；② 模型跑去反复读历史目录
`runs/MoS2-IVDW-2/POSCAR`（系统提示没有告知暂存区路径），单次结果
4.4–5.9KB；③ `agent_service.write()` 在 `written` 终态拒绝二次写入——
一个会话只能产出一个结果，多结果在网页流程里结构上不可能。

**新增**（`vasp_core/memory.py`，纯标准库 sqlite3 + urllib）

- embedding 记忆库：`VectorStore`（docs 表 + float32 向量 BLOB + 纯 Python
  余弦检索 + 文本哈希去重 + 批量整批原子）；`EmbeddingClient`（OpenAI
  兼容 /v1/embeddings，批量 32）；`resolve_endpoint` 隐私门（远程端点必须
  `confirm_remote=true` 且有 API key；解析失败当远程）；`open_store` 永不
  抛——端点不可用返回降级库，绝不拖垮智能体。
- 内置端点：Ollama 本地（默认 `bge-m3`，1024 维）与 SiliconFlow，配置切换；
  `index_runs` 扫 `runs/`+`batches/` 每个含 POSCAR 的目录提摘要入库
  （kind=case，哈希去重，坏文件跳过）——历史算例模块的地基。
- CLI `python -m vasp_core.memory index|search|stats|probe|clear`。
- 配置 `[agent]`（context_chars=8000 / keep_recent=6）与 `[memory]`
  （backend/model/base_url/confirm_remote/api_key_env/top_k）。

**修改**

- `agent.py`：上下文预算管理（超限把旧轮次压成一行摘要，assistant 块为
  压缩边界；丢掉的全文进记忆库）；同名同参工具调用去重（写盘后纪元变化
  放行）；系统提示注入暂存区路径并禁止翻 runs/ 旧文件；新工具
  `search_history`（共 17 个）；会话答复入库；`--context-chars /
  --keep-recent / --no-memory`。
- `agent_service.py`：**写入不再终结会话**（written_to → written_dirs 列表，
  状态回 done）；`resume(session_id, instruction)` 续接同一暂存区跑下一
  阶段，前情摘要自动从事件流抽取；`start` 装配记忆层。
- `webui.py`：新路由 `POST /api/agent/resume`；版本 4.5.0。
- `web/index.html`：智能体页签新增续接输入框与"已写入 N 个结果"显示，
  写入后可直接继续执行下一步。
- `tools.py`：`workspace_status` 默认 24 条（原 200）、`read_structure`
  默认 max_atoms 8（原 20）——工具结果瘦身；新增 `search_history`。
- `vasp_mcp/server.py` selftest 工具数 8 → 17（修复 selftest 假失败）；
  `tools.py` 暂存目录从仓库外 `.tmp_build` 移到仓库内（Windows 沙箱/
  受限环境写不了仓库外的问题，与测试同步修正）。
- `config.py`：`AgentConfig` / `MemoryConfig` / 环境变量覆盖
  （`VASP_PREP_MEMORY=off` 一键整关）。

**修复**

- 事件层去重桩只带了 `result` 键，网页看到 `dedup=null`——事件补
  `dedup`/`note` 字段。
- 压缩 notice 文案歧义；无记忆层时明确"丢弃的全文不保留"。

**验证**

- 新增 `tests.test_memory` 22 项（隐私门四拒两放、客户端失败指引、库的
  入库/去重/降级/过滤/统计、index_runs）；`test_agent_session` 增至 35 项
  （压缩/去重/记忆钩子 10 项）；`test_webui` 39 项（resume 续接与多次
  写入端到端）；`test_agent_tools` 26 项、`test_agent_service` 17 项随
  17 工具与多结果语义更新。
- 全量 394 项：除 test_db 3 项既有失败（本机已配 MP key，"无 key 应报错"
  断言不再成立）与 test_tools 沙箱写入仓库外目录的既有错误外，无新增
  失败；v4.5.0 顺带把 test_tools 的 31 个仓库外写入错误修复归零。

## v4.4.1 — 智能体空响应容错（2026-12-01）

**背景**：实测 Ollama `qwen3.5:4b` 跑智能体，第 7 轮（喂入 5 个
read_structure 结果后）模型返回 `content=""` 且 `tool_calls=[]` 的纯空响应，
v4.4.0 直接抛错终止会话，没有任何诊断。

**根因**（从 `.tmp_agent/<会话>/workspace/agent_trace.jsonl` 核实）：
本地小模型 + Ollama 的常见组合病——① Ollama 默认上下文窗口小，
多轮工具结果把 prompt 挤爆后被静默截断，模型看到残缺输入直接吐 EOS；
② qwen3 系思考模型会把输出放进非标准的 `message.reasoning` 字段、
`content` 留空（我们此前不读这个字段）。

**修复**（`vasp_core/agent.py`）

- 空响应不再一炸了之：先给模型追加一条提醒（"你的上一条回复是空的，
  请直接调用一个工具或给出最终答复"）并重试，连续 3 次才停止，
  停止时带完整诊断（finish_reason、reasoning 是否非空、上下文体量、
  Ollama 提示设 `OLLAMA_CONTEXT_LENGTH=16384`）。
- `call_model` 顺带捕获 `finish_reason` 与非标准 `reasoning`/
  `reasoning_content` 字段，写进 trace（`has_reasoning`），供诊断。
- 回放给端点的 assistant 消息只保留标准字段（role/content/tool_calls），
  剥掉诊断键与 reasoning 等非标准扩展，避免严格网关拒绝。
- 单条工具结果超过 6000 字符截中间保留头尾（缺口明确标注，
  不伪造完整性），保护小上下文本地模型。
- 上下文总量超过 30000 字符时发 WARN 提示（约 7.5k token）。

**验证**

- `tests.test_agent_session` 25 项（新增 5 项：空响应重试后恢复、
  3 次空响应带 Ollama 诊断停止、reasoning 字段回放剥离、截断单元 +
  端到端截断标记进入 tool 消息）；agent 相关测试全绿。

## v4.4.0 — 智能体模式：模型自主修改 POSCAR/INCAR/KPOINTS（2026-12-01）

**新增**

- **智能体工作流**（本次主体）：一句自然语言任务交给模型，它自己读文件、
  调工具、逐步修改前处理三件套；每步经过校验并生成 diff，用户点「写入」
  才落盘 `runs/<名称>/`（新目录，绝不覆盖）。
  - 源目录**只读**：开工时把 POSCAR（及已有 INCAR/KPOINTS）复制进暂存
    工作区 `.tmp_agent/<会话>/`（`vasp_core/workspace.py`），所有修改只
    发生在暂存区；失败的操作天然不落盘（全成功才写回）。
  - **KPOINTS 解析器**（`kpoints.parse_kpoints_text`）：gamma/MP/line/
    explicit 四模式解析、行内注释剥离、错误全中文带行号——智能体"读现有
    K 点"的前提，此前只有生成器没有解析器。
  - **8 个新工具**（`tools.py`，共 16 个）：`read_file`、`read_kpoints`、
    `apply_ops`（复用全部结构算子）、`edit_incar`（白名单严格校验 + 未知键
    只警告 + 危险键需 `allow_dangerous`）、`edit_kpoints`、
    `replace_file_text`（兜底整文替换，必须过解析器往返校验；POSCAR 构成
    变化需显式 `allow_structure_change`）、`validate_inputs`（一致性检查
    + verdict）、`commit_job`。暂存类工具只对智能体会话开放（需要上下文
    注入 Workspace，MCP/无会话调用得到明确的 no-session 错误）。
  - **事件化模型循环**（`agent.py` 重构）：`run_agent` 生成器逐事件产出
    （turn/tool_call/tool_result/final…），CLI 与网页消费同一条事件流；
    模型不支持原生 function calling 时自动降级 **JSON 动作协议**
    （`{"action":...}` / `{"final":...}`），连续两次坏 JSON 才报错；
    `cancel_check` 支持协作式停止。
  - **写盘闸**：`commit_job`/`write_inputs` 属 mutating 工具，循环层在
    `yes_write=False`（网页会话恒为此值）时拦截为"写入需要确认"——
    模型在网页里永远拿不到写盘权限。
  - **网页会话管理**（`agent_service.py`）：同一时刻一个活跃会话、后台
    线程跑循环、事件增量轮询、协作停止、`write` 走 `ws_commit` 并附
    `agent_report.md`（任务/模型/时间/变更文件）。
  - **网页**：第 6 页签「智能体」（源目录+任务 → 时间线实时滚动 → 三个
    diff → 写入）；页头新增**模型下拉框**（`GET /api/llm/models` 列出端点
    全部模型，选中写 `vasp-prep.local.toml` 并立即探活——`config.py` 新增
    `save_local_llm_model`，重启仍生效）。
  - 新路由：`GET /api/agent/status`、`POST /api/agent/start|stop|write`、
    `GET /api/llm/models`、`POST /api/llm/model`。
  - 命令行：`python -m vasp_core.agent --source 目录 --task "..."`
    （`--yes-write` 才允许模型写盘）。
  - **隐私按端点判定**：回环地址（127.0.0.1/localhost）端点工具结果全文
    可见，远程端点自动降为摘要级别。
  - 默认模型 `qwen3.5:4b`（RTX 5060 Laptop 8GB 档；`qwen3:8b`/`qwen3:14b`
    为 12GB+ 档备选）；详见 `docs/智能体.md`。

**修改**

- `tools.py`：`_register` 支持 handler 需要会话上下文（`takes_ctx` 自动
  探测）与 `staging` 标记（暂存类写操作）；`dispatch(name, args, ctx)`；
  `__version__` 随包更新到 4.4.0。
- `web/index.html`：页头模型下拉框、智能体页签与其时间线/diff 渲染逻辑
  （复用层间平移/旋转的分层表格与 diff 页签样式）。
- `.gitignore`：补 `.tmp_agent/`、`agent_trace.jsonl`、`tests/_tmp/`。
- 修复 `tests.test_batch` 的偶发失败：批次默认名带分钟级时间戳，两次预览
  恰好跨过分钟边界时名字不同、触发不了 `_2` 后缀；改用固定批次名测试
  （`unique_dir` 的后缀行为不变，只是不再掷骰子）。

**验证**

- 新增 5 组测试共 101 项全绿：`tests.test_workspace` 30（暂存区增删改查、
  全批原子性、危险键/未知键策略、K 点 roundtrip、commit 绝不覆盖）、
  `tests.test_agent_tools` 26（16 工具注册表、no-session 拒绝、写盘闸、
  confirm/path 校验）、`tests.test_agent_session` 20（假模型驱动完整回合、
  role:tool 回放、JSON 兜底降级、连续坏 JSON、取消、无效参数）、
  `tests.test_agent_service` 17（探活拦截、单会话约束、增量轮询、停止、
  写入与绝不覆盖）、`tests.test_webui` 增 8（新路由形状、智能体端到端
  start→轮询→写入、模型切换隔离）。
- 全量回归：除既有的 34 个环境性失败（31 个 test_tools 沙箱拒写
  `.tmp_build` + 3 个 test_db 本机已配 MP key）外全部通过，零新增失败；
  全量 356 项（v4.3.1 时 253 项）。

## v4.3.1 — "没有这个接口"要能自己说明白（2026-11-30）

**修复 / 改进**

- 现象：网页「层间旋转」页签识别层正常，点预览报 **"没有这个接口"**。
  根因有两层：
  1. `web/index.html` 每次请求都从磁盘现读，而 `webui.py` 的 Python 路由只在
     进程启动时加载一次——**旧进程 + 新网页**时，新页面去调旧进程不认识的
     `POST /api/rotate/preview`，404。
  2. 更隐蔽的是"重启"并没有替换旧进程：`http.server` 默认
     `allow_reuse_address=True`，Windows 上两个 webui 能**同时**监听
     `127.0.0.1:8765`，连接随机落到新旧任一份代码上——所以表现为"有时能
     预览、有时报没有这个接口、页头版本还是空的"（实测 8765 同时挂着两个
     监听进程）。
  - 现在启动前先探测端口上是否已有 webui：有就打印对方 PID 与版本并退出
    （退出码 3），不再悄悄开第二个；`_Server.allow_reuse_address = False`，
    第二个实例绑定直接失败（WinError 10048），兜底换端口时会明确打印新地址。
  - "新旧混跑"以后一眼可辨：404 文案带方法与路径
    （`没有这个接口：POST /api/rotate/preview`），并对 `/api/*` 追加提示
    "网页是新版本时报这个错，说明 webui 进程还在跑旧代码，关闭后重新启动即可"。
- 页头新增**服务端版本**徽章（`服务端 v4.3.1`），数据来自 `GET /api/status`
  新增的 `version` 字段；网页文件版本与进程版本不一致时先看这里。

**验证**

- `tests.test_webui` 30 项（新增 2 项：第二个实例绑同端口必须抛 OSError、
  探测函数能认出运行中的 webui）+ `tests.test_service` 25 项，全绿。
- 用当前代码起服务端实测：`POST /api/rotate/preview`（真实 BN 双层、
  顶层转 60°）→ 200 且 `job.summary.ok=true`；`POST /api/nonexistent` → 404
  文案含路径与重启提示；`GET /api/status` → `version: 4.3.1`；
  同一端口再起一个实例 → 探测到 PID/版本并返回 3；关闭后立即重绑成功
  （TIME_WAIT 不会卡住正常重启）。

## v4.3.0 — 层间旋转（滑移铁电堆叠构型）（2026-11-30）

**新增**

- 新算子 `rotate_layer`（`vasp_core/rotation.py`，纯标准库，无第三方依赖）：
  选中若干层做**刚体旋转**，晶胞、层间距（绕堆叠轴时）、元素、原子数与原子
  顺序都不变；与 `shift_layer` 共用同一套分层（`detect_layers`）与选层接口。
  - 转轴 `about`：`stack`（默认，堆叠轴的层面法向 = 倒格矢方向）做面内 twist；
    `a`/`b`/`c`（晶格矢量方向）只允许 180° 翻层（Janus 场景），其他角度会让
    层倾斜离开层面、破坏二维周期性，直接拒绝；
  - **公度校验**：晶胞不动、只转层时，层的面内晶格矢量转完必须仍是原矢量组
    的整数组合（行列式 ±1），否则拒绝并给出可读解释（六方公度角 = 60° 的
    倍数、正交/四方 = 90° 的倍数，并报出具体映射系数如 0.2989·a + 0.8165·b）；
  - 支点 `pivot`：`center`（默认，多选层时各层绕自己质心）、`origin`（晶胞
    原点，多选层共用）、分数坐标（支持 `"1/3"` 分数写法）；
  - 角度 `unit`：`deg`（默认）或 `rad`；角度等价于 360° 整数倍时原样返回不产
    生假 diff；
  - 刚体性：Rodrigues 变换保证层内原子两两距离逐位不变；绕堆叠轴旋转时每个
    原子层高精确不变；转完做最小镜像碰撞检查（< 0.8 Å 警告，与 shift_layer
    同款）。
- 网页第 5 页签「层间旋转」：识别层（同层间平移）→ 勾层 → 转轴/角度
  （60/120/180 快捷键）→ 支点（层质心/原点/自定义分数）→ 预览/写入；
  前端提前拦截空输入、非数字角度与"绕面内轴非 180°"，公度校验以后端为准。
- 服务层 `service.preview_rotate`（复用 v4.2.0 的 `preview_ops`/`_stage_job`
  链路）；网页接口 `POST /api/rotate/preview`（识别层复用 `GET /api/layers`，
  写入复用 `/api/write`）。
- 文档：README 新增第 18 节与 op 表行；`docs\层间旋转.md`（新，与
  `docs\层间平移.md` 姊妹篇）；`docs\网页使用.md` 第 12 节。

**修改**

- `recipe.OP_SPECS` 注册 `rotate_layer`（必填 `layers`/`angle`，可选
  `axis`/`about`/`pivot`/`unit`/`method`/`tol`），`apply_ops` 透传。
- LLM 提示词新增 `rotate_layer` 说明与规则（角度不公度、轴说不清 → 必须人工，
  不硬猜）。

**验证**

- 新增 35 项测试全绿：`tests/test_rotation.py` 28 项（公度角边界、刚体性按
  1e-6 Å 断言、翻层镜像语义、pivot 三种语义、参数校验、配方白名单与透传）+
  service/webui 增量 7 项（`preview_rotate` 常规与自定义支点、坏角度、
  `/api/rotate/preview` + `/api/write` 端到端、缺参/坏参 400）；
  全量 `python -m unittest discover -s tests` 与基线一致（仅既有环境项）。
- 真实双层 MoS₂ 验收：顶层转 60° 后层内键长逐位不变（2.412826/2.412047/
  3.115519 Å）、分数 z 全部精确不变、坐标确实改变、折回 [0,1)；绕 a 翻 180°
  底层纹丝不动、顶层高度镜像；30°/45°/90° 与"绕 a 转 60°"均被拒绝且报错
  给出映射系数。

## v4.2.1 — 网页自适应浏览器窗口（2026-11-30）

**修复**

- 网页不随浏览器窗口大小变化：旧 CSS 里 `main` 自己是
  `grid-template-columns: 400px 1fr` 的两列网格，但它的直接子元素是
  4 个页签容器 div（3 个隐藏的不占格），于是可见页永远落进 400px 的
  第一列，右侧 `1fr` 整列空白——窗口拉多宽内容都不跟着长（v4.0 加页签时引入）。
  现在 `main` 改为普通块级容器，每个页签容器自己排：
  - 单文件 / 层间平移：左表单 400px + 右结果区随窗口伸缩（`minmax(0,1fr)`）；
  - 批量 / 数据库：单列通栏；
  - 窗口 ≤900px 时全部叠成一列（保持原有窄窗口行为）。
- 其他自适应加固：`.row` 可换行、行内成组输入均分宽度（窄窗口自动折行）；
  页签栏可换行；长路径提示 `overflow-wrap` 不断行溢出；批量/层间/数据库
  结果表格容器 `overflow-x` 横向滚动，窄窗口不再撑破页面。
- `hidden` 属性兜底 `[hidden] { display: none !important; }`：给 `#page-*`
  设置 `display:grid` 后，作者样式会压过浏览器默认的
  `[hidden]{display:none}`——v4.2.1 首版一打开网页就把四个页签全显示出来、
  页签按钮失效。同一条兜底还顺带修了数据库分页条（`.picker` 的
  `display:flex` 同样压过 hidden，v4.1 起一直常显）的老泄漏。

**验证**

- `python -m unittest tests.test_webui` 全绿（改动只涉及 `web/index.html` 的
  `<style>` 与版本号，无接口变化）。无头浏览器（Edge / Chrome，含
  `--no-sandbox --disable-crashpad`）在本机沙箱内无法启动（crashpad
  `OpenProcess 拒绝访问`），像素级截图未做；改用服务端核对：实际启动
  webui，curl 抓取首页确认新 CSS 全部下发、旧 `main` 网格已移除、
  `<style>` 括号配平 62/62、`Server: vasp-prep/4.2.1`；
  页签切换机制核对：`[hidden]` 兜底 + JS 仍用 `.hidden` 属性切换四个页面。
  请实机拖动窗口核对两列/单列切换与页签显示。

## v4.2.0 — 层间平移（滑移铁电堆叠构型）（2026-11-30）

**新增**

- 新算子 `shift_layer`（`vasp_core/layers.py`，纯标准库，无第三方依赖）：
  - 分层识别 `detect_layers`：沿堆叠轴投影分数坐标，在最大环向间隙处剪开保证
    线性有序（跨晶界 z≈0/1 的原子自动归同层）；0.35 Å 聚类成**原子面**后合并成
    **材料层**——`method=auto` 用共价半径判据（相邻面任意原子对最小镜像距离
    < 1.2×共价半径和，如 Mo–S 1.55 Å 归同层、层间 S–S 3.09 Å 不合并），
    `method=plane` 用间隙阈值 `tol`（0.2–10 Å，默认 2.0）；
  - 选层：层号（1 基）、层号列表、`"top"`/`"bottom"`；全选报错（提示改用 translate）；
  - 平移：只动选中层，`mode=direct`（分数，支持 `"1/3"` 这类字符串）或
    `mode=cart`（Å，面内两方向，垂直分量自动清零）；越界自动折回（wrap）；
  - 平移后对移动×未动原子做最小镜像距离检查（沿轴差 > 6 Å 的对预筛跳过），
    < 0.8 Å 追加警告；Selective dynamics 的 flags 跟随原子，速度保留。
- 网页第 4 页签「层间平移」：识别层（成分/原子数/高度/厚度/间隙表）→ 勾层
  （默认最上层，顶层/底层快捷键）→ 填位移（分数快捷键 0/⅓/½/⅔）→ 预览/写入；
  任何参数改动自动作废旧预览，防止"预览 A、改参数、直接写入"。
- 服务层结构化入口：`service.preview_ops` / `service.preview_layer` /
  `service.detect_source_layers`；网页接口 `GET /api/layers`、
  `POST /api/layer/preview`（写入复用 `/api/write`，预览-写入两步不变）。
- CLI：`python -m vasp_core.layers POSCAR [--axis c] [--method auto|plane]
  [--tol X] [--json]`，只读分层预览。
- MCP/LLM 工具链：`shift_layer` 进入配方白名单（OP_SPECS），模型提示词同步
  （`llm.py` SYSTEM_PROMPT 增补 shift_layer 说明与"层号不明宁可 needs_human"规则）。

**修复**

- `translate` 的 `mode` 三处不一致（实现只认 direct/cart、README 写 frac/cart、
  模型提示词示例写 cartesian）：统一为别名归一 `normalize_mode`
  （direct/d/frac/fractional/fraction→direct；cart/cartesian/angstrom/ang/c→cart），
  文档同步。

**验证**

- `python -m unittest discover -s tests` → 本次新增 test_layers.py 等用例全过；
  既有环境性失败（test_db 需 MP key 的 3 项、test_tools 沙箱拒写仓库外目录的
  31 项）与本次无关。
- 真实双层 MoS₂（`batches\batch_20261113-0849_edit\MoS2\POSCAR`，6 原子）验收：
  auto 识别 2 层（每层 MoS2，3 原子）、plane tol=1.0 拆 6 面 / tol=2.0 合 2 层；
  整体平移 +0.5 使一层跨晶界后仍识别 2 层（周期回绕不拆层）；
  顶层 [0.5, 0] 分数平移后仅顶层坐标变化、层间距与晶格不变。

## v4.1.1 — 启动脚本不再依赖 PATH（2026-11-29）

**修复**

- 双击 `启动网页.bat` / `启动终端.bat` 报 `'"python"' is not recognized`、程序起不来：
  - 根因一：脚本写死 `..\chgnet_env\python\python.exe`（旧内嵌环境已被移走），找不到就退回裸词 `python`，
    而 `"%PY%"` 带引号时 cmd 不会按 PATH 搜索，必然失败；
  - 根因二：Windows 的 PATH 里混进了一个带引号的非法条目（`C:\...\Xshell 8"`），
    cmd 按 PATH 逐项搜索时在那里就停了，它后面的目录（包括 Python）全都找不到——
    所以"在别的窗口里 `python` 能用、双击 bat 却不行"。
- 新增 `tools/detect_python.bat`：只返回 `python.exe` 的**绝对路径**，按 7 级顺序查找
  （`VASP_PREP_PYTHON` → `python_path.txt` → `..\chgnet_env` → 注册表 HKCU/HKLM →
  `py.exe -3` → `where python`（每个候选真跑一次，自动跳过 Microsoft Store 别名）→ 常见安装目录）。
- 两个启动脚本改为 `call tools\detect_python.bat`；找不到时打印三种自救办法（安装 / `python_path.txt` / 环境变量），
  并提示"PATH 里可能有引号"这一常见原因。
- `.gitignore` 增加 `python_path.txt`（本机路径，不进版本库）。

**验证**

- `detect_python.bat` 三个分支实测：注册表命中、`python_path.txt` 生效、`VASP_PREP_PYTHON` 指向坏路径时自动回退。
- 双击链路实测：`start_webui.bat` 打印 `[1/2] Python: D:\...\python.exe`、`version 3.14.6`、`[2/2]`，
  `GET /api/status` 返回 `ok=true`。
- 全量 6 模块 153 项测试 `OK`。

## v4.1.0 — 精度对齐 MP + 数据库只留 MP 官方 API（2026-11-29）

**破坏性变更**

- 数据库页/命令**只保留 Materials Project**，且**只走官方 API**（`api.materialsproject.org`），必须配置 API key：
  - 不再支持 OQMD / AFLOW / 2Dmatpedia 检索，也不再走免 key 的 OPTIMADE 公共端点；
  - 本机导出的 CIF/POSCAR/zip 仍可用「导入」（ICSD、Materials Cloud 等走这里，不受影响）。
- POSCAR 数值输出改为**固定 16 位小数**（晶格、坐标、速度），与 MP 官网下载件（pymatgen 生成）一致；
  之前的 10 位 + 去尾零会写出 `0`、`-1` 这类整数，读回时可能被认为格式不规范。

**新增**

- MP API key 的三种配置方式（优先级从高到低）：环境变量 `MP_API_KEY` → 网页「数据库」页保存（写 `vasp-prep.local.toml`，已加 `.gitignore`）→ 手编 `vasp-prep.local.toml` 的 `[db].mp_api_key`。
  - 新增 `GET /api/db/status`（是否已配置、来源）、`POST /api/db/key`（保存 key）；key 不会回显到页面、不会进 git。
- 检索分页：`/api/db/search` 支持 `limit`/`offset` 并返回 `total`；网页带「上一页/下一页」与「第 X–Y 条 / 共 Z 条」。
- 化学式按 Hill 序自动换算后查询（`LiFePO4` → `FeLiO4P`），无结果且多元素时用 `chemsys` 兜底；
  `_sort_fields=material_id` 固定顺序，参数被拒时自动降级。
- 网络健壮性：401 兼容旧 key（改用 `?API_KEY=`）；429/5xx/断连按 1s/2s/4s 退避重试 3 次。

**修复**

- 扩胞等流程产出的 POSCAR 小数位数不足、尾零被截断（用户报告）。
- 数据库检索"只有 4–6 条、且与化学式无关"：旧实现用用户原样化学式做 `chemical_formula_reduced` 精确匹配（MP 存 Hill 序，必然 0 条），退回宽查后再用本地 Hill 式二次过滤，导致只剩前几条宽查结果（用户报告）。

**验证**

- `python -m unittest discover -s tests` → 153 项全部通过（`tests/test_tools.py` 的 McpTests 需写仓库外目录，沙箱下预存失败，与本次无关）。
- 扩胞真实验收：mp-1434 做 2×1×1 → 6 原子，晶格/坐标逐 token 匹配 `^-?\d+\.\d{16}$`。
- 无 key 验收：`db.search("MoS2", …)` 直接报错指出申请地址，且**零网络请求**。

## 文档补充 — 逐行讲代码 + 逻辑树（2026-11-12/13）

**新增**

- `docs\逐行讲代码\`：10 份文档，按真实行号逐文件/逐函数/逐行讲解（约 9,600 行），附索引 README。
- 每份文档开头新增一张 ASCII **逻辑树**（03–09）：先看调用关系，再看逐行表。
- `00-总表与一次真实执行.md` 的轨迹来自 `sys.settrace` 真实执行（0.182 s / 10,831 行事件 / 1,628 次调用）。

**说明**

- 写作期间源码零改动；发现的 12 处"代码与注释/预期不一致"记录在索引 README 第 7 节，未修（改源码会移动行号）。
- 验证：`python -m unittest discover -s tests` → 167 项全部通过。

## v4.0.0 — 批量 + 数据库（2026-11-09）

**新增**

- 批量页/命令：一个根目录下每个材料各生成一套输入；支持参数扫描（IVDW）。
  - `scan_materials()` 只读扫描；`preview_batch()` 先算目标路径不建目录；`write_batch()` 逐项落盘。
  - 输出：`batches\<批次>\<材料>\ivdw_<值>\`，附 `batch_summary.csv`、`batch_report.md`。
  - 单项失败只标红该项；源目录只读、mtime 不变；上限 200 材料 / 500 目录（可配）。
- 数据库页/命令：MP、OQMD 免 key 检索与下载（OPTIMADE），AFLOW 给链接，2Dmatpedia 走整库缓存，
  ICSD / Materials Cloud / 中科院二维铁电库走"官网导出 → 导入 CIF/POSCAR/zip"。
  - 下载目录 `materials\<provider>_<id>\{POSCAR,SOURCE.json}`。
- 统一入口 `python -m vasp_core <webui|chat|prep|batch|db>`：只做转发，减少"记模块名"的负担。
- 受限模式兜底：进程被降权时无法启动资源管理器，改为网页内目录浏览（`/api/ls` + `#dirPanel`）。

**修复**

- 批量组合漏项（`zip(good, targets)` 只产出材料数项）→ 改为按目标清单逐个配对。
- 下载候选的 URL 为空、OPTIMADE 返回结构差异、zip 内 POSCAR 无扩展名等兼容问题。
- CIF 导入对 pymatgen 的依赖给出明确报错，而不是抛 ImportError。

**验证**

- `python -m unittest discover -s tests` → 163 项全部通过。
- 真实网络：MP 检索 `MoS2` → `mp-1238797` → 下载 → pymatgen 读回 `MoS2, 3 atoms, 56.94 Å³`。
- 真实 HTTP：批量 2 材料 × 2 参数 = 4 项预览/写入；`runs` 目录列表可读。

## v3.0.0 — 批量处理（2026-11-09）

- 新增 `batch.py`：`scan_materials` / `preview_batch` / `write_batch`，以及网页「批量」页。
- 批量"同一句话只理解一次"，所有材料共用同一份 ops，避免逐材料调用模型造成前后不一致。
- 命名：批次名可留空（`batch_<日期-时间>_<关键词>`），同名自动 `_2`，不覆盖。
- 预览表暴露"将要生成"的完整路径，解决"文件到底写哪去了"。

## v2.0.0 — 单文件前处理（2026-11-08）

**核心**

- `poscar.py`：无损读写（保留 Selective 标记、速度、注释），12+ 个结构操作，操作后校验
  `natoms == sum(counts) == len(fracs)`。
- `incar.py`：42 个常用键的类型表、白名单、预设（`relax/static/band/none`）、危险键拒绝、一致性检查。
- `kpoints.py`：手动网格 / 长度 / Monkhorst-Pack / 线模式四种。
- `recipe.py`：配方 v2 schema，未知字段一律报错（防止"写错键名却以为生效"）。
- `prep.py`：命令行，默认**只试算**，`--write` 才落盘；只写新目录。
- `nl.py` + `llm.py`：中文 → 配方；本地 Ollama 不可用时自动退规则模式；模型只输出 JSON。

**入口**

- 网页 `webui.py`（127.0.0.1:8765，三页签），终端 `chat.py`，双击 bat 启动。
- 输出名可自定义，固定落在 `runs\` 下，重名自动 `_2`。

**修复过的真实 bug（都用真实 POSCAR 复现过）**

- 元素行写成 `Mo S Mo S` 时，扩胞把元素铺两遍 → 坐标数翻倍（8748 vs 4374）。现在读取时归一化，扩胞按去重元素铺。
- `fix_atoms` 的 T/F 写反：T 才是"可动"，旧代码把"固定"写成 T → 表面会乱跑。
- `vacuum` 会把已有大真空压小 → 改为"只加不减"。
- 速度块与 ASE 不兼容（少了空行导致 ASE 断言失败）→ 写出时保留空行、按原子数对齐。
- 纯结构编辑重新排版 INCAR，产生整片假 diff → 无改动时原样复制。

## v1.0.0 — 验证过的雏形（2026-11-06 ~ 11-07）

- `超算大模型部署包\`：分步手册、`vasp_prep_lite.py`、`validate.py`、llama.cpp 提示词与 GBNF。
- 验证过：POSCAR 读写、12 个操作、INCAR 白名单、POTCAR 拼接与 TITEL 校验。
- 已知问题（v2 全部重写）：Selective/速度丢失、缩放系数处理、POTCAR 只认一种命名。

---

## 版本号怎么定

- 主版本（v4）：能力范围变化（单文件 → 批量 → 数据库）。
- 次版本：同一范围内加操作/加页面。
- 修订：只修 bug，不改行为与输出路径。
