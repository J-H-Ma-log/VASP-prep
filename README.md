# vasp-prep

用一句中文改 VASP 的**前处理**输入（POSCAR / INCAR / KPOINTS）。本机运行，**不算能量、不碰 POTCAR、不改源文件**。

> **版本 2.2（2026-11-08）**：主入口变成**网页**（`启动网页.bat`）与终端（`python -m vasp_core.chat`）。
> 一条链路：中文 → 模型（本地 Ollama，可关）挑操作 → 程序在**新目录**里生成
> `POSCAR / INCAR / KPOINTS / INCAR.diff / change_report.md / recipe.json` → 你看 diff → 写盘 → 自己上传超算。
>
> 早期版本里的 POTCAR 拼接、ML 预弛豫、收敛核验、`cluster.py` 上传等能力**已移出主链路**
> > **许可** [MIT](LICENSE)　|　**引用** 用本工具产出的成果请注明来源（见 [§16](#16-许可引用与作者)）　|　**作者** Junhao-Ma
> （代码仍保留，见 §9 与 §11，按需使用）。

---

## 0. 先看这几份文档

> `docs/` 是**本地自用文档**，没有随仓库发布（已列入 `.gitignore`）。
> 下面列表说的是这个目录里有什么，克隆仓库的人看不到这些文件。

| 文档（本地 `docs/` 下） | 回答什么问题 |
|---|---|
| `架构与流程.md` | **代码怎么跑**：四层架构、主流程图、函数级调用链、出错看哪层 |
| `代码流程图.md` | **纯流程图**：模块依赖、启动、预览/写入时序、批量/数据库分支（Mermaid 图） |
| `小白也能看懂的程序流程.md` | **零基础版**：用比喻 + 图示讲"一句话怎么变成算例目录" |
| `逐行讲代码/` | **逐行版**：10 份文档，按真实行号讲每个文件/函数/每一行，附一次真实执行的 trace |
| `网页使用.md` | 怎么双击启动、界面每个控件干什么、模型怎么接、常见报错怎么办 |
| `工作流.md` | 模型和工具各干什么、一次需求经过哪几步、五道闸门、配置改哪里 |
| [`CHANGELOG.md`](CHANGELOG.md) | v1→v4 每一版做了什么、修了什么（这一份在仓库里） |
| `Git与PyCharm新手.md` | 不会 git 也能用：存档/回退/标签/推到 Gitee，以及 PyCharm 配置 |

统一入口（不用记模块名）：

```bash
python -m vasp_core webui      # 网页
python -m vasp_core chat       # 终端
python -m vasp_core batch -h   # 批量
python -m vasp_core db -h      # 数据库
```


---

## 1. 它做什么、不做什么

| 能做（自动） | 不能做（必须人工，或另找工具） |
| --- | --- |
| 扩胞、替换原子、批量换元素、空位、加原子、应变、真空层、固定原子、重排元素 | DFT+U（LDAU*）、杂化泛函、vdW、NELECT —— 一律拒绝自动写 |
| **切表面（任意 Miller 指数）**、加吸附质、固定底层 —— 需 pymatgen/ase，随 `chgnet_env` 自带 | POTCAR 内容生成（本工具**不生成** POTCAR，由你在超算按元素顺序拼） |
| 改 INCAR 的 41 个已知键（ENCUT/EDIFF/ISMEAR/SIGMA/ISIF/IBRION/MAGMOM/IVDW…） | 结构弛豫 / 收敛测试 / 磁序设计（可选 `ml.py` 预弛豫，默认关闭） |
| 生成 Gamma / Monkhorst-Pack / Line-mode / 显式 KPOINTS | 自动提交作业、上传下载、判读结果（`verify.py` 保留但不在网页链路） |
| 读现有 INCAR 保注释、只改指定键，出 unified diff | 物理正确性判断 |

结构类操作是**无损**的：Selective dynamics 的 T/F、速度块、注释行、尾部内容都会原样保留。

---

## 2. 目录结构

```
vasp-prep/
├── 启动网页.bat              # 双击启动（自动找 Python 的绝对路径，开浏览器）
├── CHANGELOG.md              # v1→v4.1 版本历史
├── .gitignore                # 运行产物不进版本库
├── webui_launcher.py         # 启动垫片（把项目根塞进 sys.path）
├── tools/detect_python.bat   # 找解释器：只返回 python.exe 的绝对路径
├── web/index.html            # 网页（单文件，无框架）
├── vasp-prep.toml            # 配置：路径 / 模型 / 端口 / 隐私档
├── vasp_core/
│   ├── __main__.py           # 统一入口：python -m vasp_core webui|chat|prep|batch|db
│   ├── errors.py             # 异常 + 退出码
│   ├── poscar.py             # 读写 POSCAR + 15 个结构操作（无损）
│   ├── incar.py              # 类型表、白名单、预设（含 none）、变更表、一致性
│   ├── kpoints.py            # 四种 KPOINTS
│   ├── potcar.py             # 赝势库扫描/拼接/TITEL 校验（可选，不在主链路）
│   ├── recipe.py             # 配方 v2 校验 + 按顺序执行 ops
│   ├── report.py             # change_report.md / INCAR.diff / 审计日志
│   ├── prep.py               # 命令行入口（dry-run 默认）
│   ├── nl.py                 # 中文规则翻译（不用模型）
│   ├── llm.py                # 探测 Ollama / 调 chat / 约束 JSON / trace
│   ├── service.py            # 预览与写入的共用逻辑（网页与终端都调它）
│   ├── batch.py              # 批量：扫描材料 / 参数扫描 / 批次统计（v3）
│   ├── db.py                 # 数据库检索与下载：仅 Materials Project 官方 API（v5，需 key）
│   ├── paths.py              # 统一目录规则：runs/batches/materials/imports/cache
│   ├── webui.py              # 本地网页服务（127.0.0.1:8765）
│   ├── chat.py               # 终端交互版
│   ├── config.py             # 读 vasp-prep.toml + vasp-prep.local.toml + 环境变量覆盖
│   ├── ml.py / verify.py     # 可选：CHGNet 预弛豫、OUTCAR 判收敛（默认不启用）
│   ├── cluster.py            # 可选：scp/qsub 上传提交（默认不启用）
│   └── backends/             # 可选后端：pymatgen（切面/对称性）、ase（吸附/弛豫）
├── tools.py / agent.py / vasp_mcp/   # 可选：OpenAI tools 与 MCP 服务
├── skill/vasp-prep/SKILL.md  # 给编码智能体看的技能说明（可选）
├── llm/                      # llama.cpp 方案（可选，网页方案已改用 Ollama）
├── tests/                    # 160 项 unittest
├── eval/                     # 50 句中文评测（规则层）
├── runs/                     # 单文件输出（运行时创建）
├── batches/                  # 批量输出（运行时创建）
├── materials/                # 数据库下载 / 导入的结构（运行时创建）
├── imports/                  # 手动导入区（选项，可完全不用）
├── cache/                    # 检索/导入缓存（运行时创建；v5 数据库已不需要）
└── docs/                     # 本机文档（不进版本库）：架构与流程、网页使用、工作流、批量处理、数据库下载、Git与PyCharm新手
```

---

## 3. 三分钟上手

无需安装任何东西，只要 Python ≥ 3.8：

```bash
cd vasp-prep
python -m vasp_core.prep --help
```

准备一个目录（里面放 POSCAR，可选放旧 INCAR）：

```
myrun/
├── POSCAR
├── INCAR          # 可选，作为底稿
└── recipe.json
```

`recipe.json` 最小例子：

```json
{
  "version": 2,
  "name": "cu_relax",
  "calc": "relax",
  "base_dir": ".",
  "structure": {
    "file": "POSCAR",
    "ops": [
      {"op": "supercell", "scaling": [2, 2, 1]},
      {"op": "substitute", "index": 3, "species": "Co"}
    ]
  },
  "incar": {"overrides": {"ENCUT": 520, "ISMEAR": 0, "SIGMA": 0.05}},
  "kpoints": {"mode": "gamma", "mesh": [4, 4, 1]},
  "potcar": {"dir": "~/Optpaw_PBE.54"}
}
```

先看会改什么（不写盘）：

```bash
python -m vasp_core.prep myrun/recipe.json
```

确认后写到一个**新目录**：

```bash
python -m vasp_core.prep myrun/recipe.json --write --out runs/cu_relax
```

---

## 4. 全部结构操作（按配方顺序依次执行）

| op | 参数 | 说明 |
| --- | --- | --- |
| `supercell` | `scaling: [a,b,c]` | 扩成 a×b×c |
| `substitute` | `index`, `species` | 第几个原子（1 基）换成什么 |
| `substitute_all` | `mapping: {"Cu":"Ni"}` | 按元素批量替换 |
| `vacancy` | `indices: [3]` | 删原子 |
| `add_atom` | `frac` 或 `cart`, `species`, `fixed`(可选) | 加一个原子 |
| `strain` | `matrix`(3×3), `mode: delta/absolute` | delta 是"+2%"；absolute 是绝对形变梯度 |
| `vacuum` | `axis`, `thickness`, `place` | 加真空（center 两侧各一半） |
| `fix_atoms` | `indices`, `axes: [true,true,true]` | 打开 Selective dynamics |
| `reorder_species` | `order: ["Cu","Co"]` | 重排元素顺序（记得同步 POTCAR！） |
| `translate` | `vector`, `mode: direct/frac/cart/cartesian` | 整体平移（direct 与 frac 等价；cart 按 Å） |
| `shift_layer` | `layers`, `shift`, `axis`(可选), `mode`(可选), `method`(可选), `tol`(可选) | 层间平移（v4.2.0，见第 17 节） |
| `rotate_layer` | `layers`, `angle`, `axis`(可选), `about`(可选), `pivot`(可选), `unit`(可选), `method`(可选), `tol`(可选) | 层间旋转（v4.3.0，见第 18 节） |
| `wrap` | — | 把所有原子折回原胞 |

**顺序很重要**：索引指的是"执行到这一步时的结构"。
"扩成 2x2x1，第 3 个原子换成 Co" = 先扩胞、再换第 3 个；反过来会换到另一个原子上，而 VASP 不会报错。

---

## 5. 中文两条路

### 路线 A：规则层（不用模型，推荐先跑这个）

```bash
python -m vasp_core.nl "扩成 2x2x1，第 3 个原子换成 Co，截断能 520"
python -m vasp_core.nl "..." --base myrun/recipe.json --out myrun/recipe2.json
```

覆盖 20 类固定句式；识别不了的、以及切表面/固定层/DFT+U 这类，会明确列出"必须人工"。
`eval/run_eval.py` 用 50 句真实说法评测：**当前 50/50 通过**。

### 路线 B：本地小模型（可选，跑不通 A 的句子时）

1. 按 `超算大模型部署包/00_分步手册.md` 在超算编好 llama.cpp 与 7B 模型；
2. 放到 `~/soft/llm/`，然后：

```bash
python llm/nl2recipe.py "把第 3 个原子换成 Co，扩成 2x2x1" \
  --model ~/soft/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf \
  --pp-dir ~/Optpaw_PBE.54 --out recipes/run1.json
```

内部流程：提示词 + **GBNF 约束解码**（保证语法合法）→ 括号配平取 JSON →
用 `prep.py --json` 做真校验 → 通过才写出配方；不通过会把模型原文留在 `.tmp_nl/` 里供排查。

---

## 6. 部署（超算 / 无网 / 无 pip）

```bash
# 1) 把整个目录拷上去
scp -r vasp-prep user@ln01:~/

# 2) 直接跑（不需要装包、不需要 pymatgen）
ssh user@ln01
cd ~/vasp-prep-v2
python3 -m vasp_core.prep --help

# 3) 用 TSCE(PBS) 提交
qsub vasp.sh
```

如果集群 Python 是 3.6 以下（本仓库用到 `from __future__ import annotations`，实际要求 3.8+），
就在计算节点用 module 加载 3.10（你的集群已有 `~/soft/Python-3.10`）。

---

## 7. 安全设计（为什么敢让它改文件）

1. **只写新目录**：输出目录已存在 → 退出码 5，绝不覆盖；`--force` 才覆盖。
2. **白名单**：INCAR 只接受 41 个有类型定义的键；LDAU*/NELECT/泛函等 16 个危险键一律拒绝（退出码 3）；`IVDW` 只有你点名色散时才写。
3. **写前校验**：12 条一致性规则（ISPIN/MAGMOM、ISMEAR=-5 与 NSW、ENCUT 区间、POTCAR 顺序…）。
4. **必须给 diff**：每个输出目录都有 `INCAR.diff` 与 `change_report.md`（结构变化、操作清单、检查结果）。
5. **可追溯**：默认往 `~/.vasp-prep/audit.jsonl` 追加一条记录（不可写时降级为提示，不阻塞）。

退出码：`0` 成功 / `2` 输入错误 / `3` 策略禁止 / `4` 结构错误 / `5` 目录冲突 / `6` 校验失败 / `7` 模型调用失败。

---

## 8. 测试与评测

```bash
# 1) 固定用例（纯标准库，99 项；不需要 pymatgen/ase）
python -m unittest discover -s tests

# 2) 中文理解的评测集（规则层，50 句，阈值 90%）
python eval/run_eval.py

# 3) 随机找坑：用真实 POSCAR 跑 200 轮随机操作序列（需要带 pymatgen 的解释器）
chgnet_env\python\python.exe tools\fuzz_poscar.py "C:\Users\28476\Desktop\test\MoS2\POSCAR" 200
```

第 3 项检查的是"VASP 不会报错、但结果已经算错"的那些点：
原子数==计数和==坐标数、元素不重复且连续、写读往返无损、pymatgen 能独立读回。
真实 MoS2 POSCAR 上用这套扫出来的 6 个 bug 与修复记录见本机文档
`docs/真实POSCAR验证报告.md`。

---

## 9. 能力边界（诚实清单）

- `substitute` 的 `index` 是**当前结构**的 1 基序号，不是"元素内第几个"；
- 不做 slab / 表面钝化 / 对称性标准化（这些要么人工，要么接 pymatgen 可选后端）；
- POTCAR 只拼接与校验顺序，不生成内容；真正的赝势文件必须在集群上（你有 `~/Optpaw_PBE.54`）；
- 7B 模型在"没见过的说法"上仍会漏字段——所以永远先 `--json` 校验、再看 diff。

---

## 10. 与 v1（`超算大模型部署包`）的区别

v1 的 `vasp_prep_lite.py` 是单文件原型，已知会丢 Selective/速度、scale≠1 时坐标换算错、不支持负 scale、
MAGMOM 写成 Python 列表。v2 是重写：无损读写、类型系统、12 条校验、diff/审计、44 项测试。
v1 仍可用于最小演示，正式用 v2。

---

## 11. 本地化工作流：Windows/mac 前处理 + 超算只负责算

推荐用这个分工，而不是把模型/脚本全搬到超算：

```
Windows/mac（有网、有界面）                    超算（Linux + VASP + TSCE/PBS）
  中文/配方                                     只做三件事：
    ↓ vasp_core.nl / llm/nl2recipe.py            1) 拼 POTCAR（读 POTCAR.spec + 赝势库）
  recipe.json                                     2) qsub vasp.sh
    ↓ vasp_core.prep --write                      3) qstat 看状态
  runs/cu/{POSCAR,INCAR,KPOINTS,POTCAR.spec,
           INCAR.diff,change_report.md}
    ↓ python -m vasp_core.cluster up
  scp + ssh ───────────────────────────────────▶  ~/vasp-work/cu/
                                                    ↓ 自动 --potcar-only
                                                  POTCAR（顺序已校验）
                                                    ↓ qsub
                                                  作业号
```

### 三条命令

```bash
# 0) 一次性：把工具拷到超算（之后不再传）
scp -r vasp-prep me@ln01:~/vasp-prep-v2

# 1) 本机生成（不写 POTCAR 内容，只写 POTCAR.spec）
python -m vasp_core.prep recipes/cu.json --write --out runs/cu --potcar-mode spec

# 2) 上传 + 拼 POTCAR + 提交（一条命令）
python -m vasp_core.cluster up runs/cu --host me@ln01 --pp-dir ~/Optpaw_PBE.54

# 3) 看状态 / 拉回结果
python -m vasp_core.cluster status --host me@ln01
python -m vasp_core.cluster pull runs/cu --host me@ln01
```

省事的办法：设一次环境变量

```powershell
# Windows PowerShell（写进 $PROFILE 就永久生效）
$env:VASP_HOST  = "20249980004@219.231.162.66"
$env:VASP_PP_DIR = "~/Optpaw_PBE.54"
```

```bash
# macOS / Linux
export VASP_HOST=20249980004@219.231.162.66
export VASP_PP_DIR=~/Optpaw_PBE.54
```

之后只需 `python -m vasp_core.cluster up runs/cu`。

### 为什么这样最优

| 方案 | 好处 | 代价 |
| --- | --- | --- |
| **A 本机前处理（推荐）** | 改完立刻看 diff；模型吃本机 CPU/GPU；不占 Lustre 配额；超算只算 VASP | 要传文件；POTCAR 只能在超算拼（用 `POTCAR.spec` 传递） |
| B 全在超算（v1 手册） | 不传文件 | 登录节点无网、98% 满、无 pymatgen；模型占计算队列；改一句要重登 |
| C 两边都装 | 灵活 | 两份配置会漂移，最容易出现"本机对了超算不对" |

A 的关键设计是 **POTCAR 用"清单"传递**：本机只写 `POTCAR.spec`（一行一个变体，如 `Cu_pv`），
超算上用 `--potcar-only` 按 POSCAR 元素顺序拼真赝势并校验 TITEL 顺序。
这样本机不需要几个 GB 的赝势库，也不会把 POTCAR 内容外传。

### 注意事项

- 第一次连超算建议配 ssh key（`ssh-keygen` + `ssh-copy-id`），否则每条命令都要输密码；
- 超算 PATH 里**没有 rsync**，所以这里用 tar.gz + scp；
- `pull` 只拉回 `runs/cu/remote/`，不会覆盖你本机的 POSCAR/INCAR；
- 本机是 Windows 时 `scp`/`ssh` 用系统自带 OpenSSH（Win10+ 默认有）；mac 自带；
- 传到超算的目录名默认取本地目录名，可用 `--name` 改。



---

## 12. 网页与终端（v2.2 主入口）

### 12.1 网页（推荐）

双击 `启动网页.bat` → 浏览器自动打开 `http://127.0.0.1:8765`。

界面四步：点**选择…**用系统资源管理器选**源目录**（也可直接粘贴路径）→
填**输出名称**（结果固定写到 `vasp-prep\runs\<名称>`；留空 = `<源目录名>_out`，同名自动加 `_2`）与写**一句中文** →
点**预览**看过程与 diff → 没问题点**写入**。

产出（只写到 `runs\<名称>`，源目录不改）：

```
POSCAR  INCAR  KPOINTS  INCAR.diff  change_report.md  recipe.json
```

不生成 POTCAR；不改源目录；输出目录已存在会拒绝（防覆盖）。

### 12.2 终端

```bash
python -m vasp_core.chat          # 系统 Python 即可
```

流程与网页一致：源目录 → 输出目录 → 需求 → 预览（打印日志与 diff）→ `y` 写入。

### 12.3 模型怎么接（不接也能用）

```powershell
ollama serve
ollama pull qwen2.5-coder:7b
ollama list          # 确认模型名
```

默认配置就去 `http://127.0.0.1:11434/v1` 找它；网页右上角显示"在线（xx ms）"即接通。
不接模型时自动走规则模式（扩胞/替换/空位/真空/ENCUT/K 点/应变/批量换元素都支持）。

### 12.4 为什么网页要一个 `webui_launcher.py`

早期的 `chgnet_env` 是 Windows 嵌入式 Python：`sys.path` 被 `._pth` 钉死，
`python -m vasp_core.webui` 会报 `ModuleNotFoundError`，`PYTHONPATH` 也被忽略。
运行 `.py` 文件时脚本目录自动进 `sys.path[0]`，所以用一个 29 行的垫片接管入口。
系统 Python 没有这个问题，但垫片保留着，两种解释器共用同一套启动流程。

### 12.5 启动脚本怎么找 Python（v4.1 起）

`start_webui.bat` / `启动终端.bat` 不再写死解释器路径，也不再退回裸词 `python`，
而是 `call tools\detect_python.bat`，按下面的顺序找**绝对路径**：

| 顺序 | 位置 | 什么时候用 |
|---|---|---|
| ① | 环境变量 `VASP_PREP_PYTHON` | 想强制指定某个解释器 |
| ② | 项目根目录的 `python_path.txt`（一行） | 不想动系统环境，最省事 |
| ③ | `..\chgnet_env\python\python.exe` | 老拷贝里还可能存在 |
| ④ | 注册表 `HKCU`/`HKLM\Software\Python\PythonCore` | 正常安装的 Python |
| ⑤ | `py.exe -3` | 有官方启动器 |
| ⑥ | `where python` | PATH 干净时 |
| ⑦ | `D:\Scientific Exploration Tools\Python`、`%LOCALAPPDATA%\Programs\Python\Python3*` 等 | 兜底 |

> 为什么不信裸词 `python`：cmd 是**按 PATH 顺序逐个目录**找命令的。只要 PATH 里混进一个
> 带引号的非法条目（比如 `C:\...\Xshell 8"`），cmd 在那里就停了，后面所有目录都搜不到——
> 于是明明装了 Python 也报 `'"python"' is not recognized`。改成绝对路径后，PATH 怎么坏都不影响启动。

---

## 13. 配置与换机部署

### 13.1 配置优先级

```
命令行参数 > 环境变量 > vasp-prep.toml > 代码默认值
```

| 配置项 | toml | 环境变量 |
|---|---|---|
| 模型地址 | `[llm] base_url` | `VASP_PREP_LLM_BASE` |
| 模型名 | `[llm] model` | `VASP_PREP_LLM_MODEL` |
| 端口 | `[ui] port` | `VASP_PREP_PORT` |
| 不自动开浏览器 | `[ui] auto_open=false` | `VASP_PREP_NO_BROWSER=1` |
| 只用规则 | `[llm] enabled=false` | — |

### 13.2 换到另一台电脑（3 步）

1. 拷整个 `vasp-prep` 目录（含 `web/`、`docs/`、`vasp-prep.toml`）；
2. 装 Python 3.11+；要做"切表面/加吸附质"再装 `pip install pymatgen ase`；
3. 双击 `启动网页.bat`。它会自己找解释器（找不到就把 `python.exe` 的完整路径写进
   `python_path.txt`，或设 `VASP_PREP_PYTHON`），详见 §12.5。

Windows/macOS/Linux 都一样：**不需要 root、不开外网端口、不写系统目录**。

### 13.3 换到服务器（多人共用）

```bash
# 1) 放到共享目录，所有人只读
cp -r vasp-prep-v2 /share/apps/vasp-prep
# 2) 每人各自的项目目录放 POSCAR，输出到 ~/vasp-work/runs/...
# 3) 启动（无浏览器的服务器）
VASP_PREP_NO_BROWSER=1 python3 -m vasp_core.webui --port 8765
# 4) 本机做 SSH 端口转发后访问 http://127.0.0.1:8765
ssh -N -L 8765:localhost:8765 user@server
```

注意：`127.0.0.1` 监听意味着**只有本机能访问**；多人用请各自转发自己的端口，不要绑 `0.0.0.0`。

### 13.4 超算上要做什么（与本工具无关）

本工具只产前处理文件。超算端你只需要：

```bash
cat ~/Optpaw_PBE.54/Cu/POTCAR ~/Optpaw_PBE.54/Co/POTCAR > POTCAR   # 顺序 = POSCAR 第 6 行
grep TITEL POTCAR                                                  # 核对
qsub vasp.sh
```

---

## 14. 批量处理（v3）

一句话：**一个根目录、一句需求，对下面每个材料各生成一套输入**；可选参数扫描（例如 IVDW 取 0/11/12）。

### 14.1 网页

1. 「批量」页签 → 选批量根目录（每个子文件夹里一个 POSCAR）→ **扫描材料**；
2. 写需求（如 `扩成 2x2x1，加 DFT-D3(BJ)`）；参数扫描填 `0,11,12`（留空 = 不扫描）；
3. **预览**：表里逐项列出材料、参数、**将要生成**的完整路径、原子数前后、改了什么；
4. 确认无误 → **全部写入**。

### 14.2 命令行

```bash
python -m vasp_core.batch --root D:\vasp_models --text "扩成 2x2x1" --ivdw 0,11,12          # 预览
python -m vasp_core.batch --root D:\vasp_models --text "扩成 2x2x1" --ivdw 0,11,12 --write  # 写入
```

### 14.3 输出与命名

```
batches\<批次名>\<材料名>\{POSCAR,INCAR,KPOINTS,INCAR.diff,change_report.md}
                <材料名>\ivdw_<值>\...     ← 只有参数扫描才有
        \batch_summary.csv  \batch_report.md
```

- 批次名：你填；留空 = `batch_<日期-时间>_<关键词>`；同名自动 `_2`，不覆盖。
- 材料名：取文件夹名，非法字符换 `_`；单项目标已存在 → `skip`（`--force` 才覆盖）。
- 上限：材料 ≤ 200、材料×参数 ≤ 500（`vasp-prep.toml` 的 `[batch]` 可改）。
- 任一材料失败只标红那一项，其余照常；源目录只读、mtime 不变。

细节与排错：`docs\批量处理.md`。

---

## 15. 数据库下载与导入（v5，仅 Materials Project）

一句话：**按化学式检索 MP，下载成 `materials\mp_<id>\POSCAR`**（数值 16 位小数，和官网下载件一致），下载目录可直接当批量根目录。

**v5 起检索与下载只支持 Materials Project 官方 API，且必须配 API key**
（在 <https://materialsproject.org/api> 免费注册即得）。此前的 OPTIMADE /
OQMD / AFLOW / 2Dmatpedia 通道已移除——MP 官方 API 才有稳定的结果总数与分页。

### 15.0 配 API key（一次性）

三选一，优先级：环境变量 > `vasp-prep.local.toml` > 无。

1. 网页「数据库」页签顶部粘贴 key 点「保存 key」——写入仓库旁的
   `vasp-prep.local.toml`（已在 `.gitignore`，不会进 git）。
2. 设环境变量 `MP_API_KEY`。
3. 手动编辑 `vasp-prep.local.toml`：

   ```toml
   [db]
   mp_api_key = "你的key"
   ```

### 15.1 网页

「数据库」页签：填化学式（如 `MoS2`、`LiFePO4`，写常规写法即可，程序自动按
Hill 规则换算）→ 检索 → 每页 20 条，可翻页；对行点「下载」。
本地导出的文件在下方「导入」框里选路径即可。

### 15.2 命令行

```bash
python -m vasp_core.db search --formula MoS2 --limit 10
python -m vasp_core.db search --formula MoS2 --limit 20 --offset 20   # 翻页
python -m vasp_core.db download --id mp-2815 --subdir 二维材料
python -m vasp_core.db import --path D:\exported\icsd
```

每个下载目录都带 `SOURCE.json`（库、id、URL、时间、许可 CC BY 4.0），半年后也查得清来源；
key 只用于请求头，不会写进 `SOURCE.json`。

细节与许可说明：`docs\数据库下载.md`。

---

## 16. 许可、引用与作者

**许可**：[MIT](LICENSE)。可自由使用、修改、分发、商用，**唯一要求**是保留版权声明。

**引用**：MIT 不强制引用，但如果本工具帮你产出了论文、报告或学位论文，请在
方法、数据可用性或致谢部分写明一句：

> 结构文件与输入文件由 vasp-prep 生成（https://github.com/J-H-Ma-log/vasp-prep）。


**作者 / 首次公开**：Junhao Ma，2026-11-25 起公开于 GitHub。

```bibtex
@software{ma_vasp_prep_2026,
  author  = {Ma, Junhao},
  title   = {vasp-prep: 自然语言驱动的 VASP 前处理工具},
  year    = {2026},
  version = {6.1.1},
  url     = {https://github.com/J-H-Ma-log/vasp-prep},
  note    = {MIT License}
}

---

## 17. 层间平移（v4.2.0，滑移铁电堆叠构型）

二维滑移铁电计算的核心操作之一：**只把选中的层沿面内方向平移**，其余层不动，
晶格、层间距、元素与原子顺序都不变。典型用法是把双层 MoS₂ 的顶层滑移 1/3、1/2
取高对称堆叠位，扫能量/极化曲线。

### 17.1 网页（推荐）

「层间平移」页签：选源目录 → 识别层 → 勾选要动的层（默认最上层）→
填位移（支持 `1/3` 这类分数）→ 预览 → 写入。识别出的层带成分（如 Mo2S4）、
原子数、高度范围与层间间隙。

### 17.2 配方

```json
{"op": "shift_layer",
 "layers": "top",          // 层号（1 基）、层号列表、或 "top"/"bottom"；1=最底层
 "shift": [0.5, 0.0],      // 面内 [Δa, Δb]；mode=direct 时是晶格的几分之几，支持 "1/3" 这类字符串
 "mode": "direct",         // direct（分数）或 cart（埃），默认 direct
 "axis": "c",              // 堆叠轴 a/b/c 或 0/1/2，默认 c
 "method": "auto",         // auto=按化学键合并原子面（默认）；plane=按 tol 合并
 "tol": 2.0}               // 仅 plane 用：相邻原子面间隙 ≤ tol Å 合成一层（0.2–10，默认 2.0）
```

### 17.3 命令行

```bash
# 只看分层结果（不建配方）：
python -m vasp_core.layers runs\mos2_2x2x1\POSCAR --axis c --method auto
python -m vasp_core.layers my\POSCAR --method plane --tol 1.5 --json
```

### 17.4 分层怎么算

沿堆叠轴把原子投影成分数坐标（自动处理跨晶界 z≈0/1 的原子），先按 0.35 Å
聚类成**原子面**，再合并成**材料层**：auto 用共价半径判据（相邻面任意原子对
最小镜像距离 < 1.2×共价半径和，如 Mo–S），plane 用间隙阈值。层按高度从下往上
编号。平移后自动做最小镜像距离检查，原子重叠（< 0.8 Å）会给出警告。

---

## 18. 层间旋转（v4.3.0，滑移铁电堆叠构型）

滑移铁电的第二类堆叠自由度：选中若干层做**刚体旋转**，晶胞、层间距、
元素与原子顺序都不变。与层间平移共用同一套分层与选层接口（第 17.4 节）。

### 18.1 三种转轴

| `about` | 转轴 | 允许角度 | 用途 |
| --- | --- | --- | --- |
| `stack`（默认） | 堆叠轴的层面法向 | 公度角即可 | 面内 twist：MoS₂ 双层转 60°，S 从正对位到空心位 |
| `a` / `b` / `c` | 对应晶格矢量方向 | 只能 180° | 翻层（Janus 材料），层高度会镜像 |

绕面内晶格矢量只允许 180°：其他角度会让层倾斜离开层面、破坏二维周期性，
算子直接拒绝。

### 18.2 公度校验（为什么 45° 会被拒）

晶胞不动、只转层时，层的两个面内晶格矢量转完必须还能写成原矢量组的整数
组合（行列式 ±1），否则该层与晶胞不再公度、周期性破缺。算子自动校验并在
拒绝时给出具体解释（六方晶胞公度角是 60° 的倍数，正交/四方是 90° 的倍数）。
60° 是真新构型：1H 层的 S 从 honeycomb 正对位转到空心位。

### 18.3 网页（推荐）

「层间旋转」页签：选源目录 → 识别层（与层间平移同款）→ 勾选层（默认最上层）
→ 选转轴/角度（60/120/180 快捷键）/支点 → 预览 → 写入。支点三选：
`center`（各层绕自己质心，多选层时互不影响）、`origin`（晶胞原点）、
`custom`（分数坐标，接受 `1/3` 这类分数写法）。

### 18.4 配方与命令行

```json
{"op": "rotate_layer",
 "layers": "top", "angle": 60,
 "axis": "c", "about": "stack", "pivot": "center", "unit": "deg"}
```

角度单位默认度（`unit: "rad"` 可用弧度）；`axis`/`method`/`tol` 与 shift_layer
同义（分层方式复用）。写进 recipe.json 后：

```bash
python -m vasp_core.prep recipe.json          # 干跑
python -m vasp_core.prep recipe.json --write  # 写入
```

也可以在网页「层间旋转」面板直接操作，预览 diff 后写入。

### 18.5 刚体性与安全检查

旋转是真正的刚体变换（Rodrigues 公式），层内原子两两距离逐位不变；
绕堆叠轴旋转时每个原子的层高精确不变（层间距、真空都不动）。转完自动做
最小镜像距离碰撞检查（与 shift_layer 同款，< 0.8 Å 警告），`pivot: center`
时多选的每层绕各自质心独立转，`origin`/`custom` 则共用一个支点。

---

## 19. 智能体模式（v4.4.0，模型自主改前处理文件）

一句话任务交给模型，它自己读文件、调工具、逐步修改 **POSCAR / INCAR / KPOINTS**，
每一步都经过校验并生成 diff；你全程只看到时间线和变更，点「写入」才落盘。

### 19.1 工作方式

- 源目录**只读**：开工时把 POSCAR（以及已有的 INCAR/KPOINTS）复制进
  暂存工作区 `.tmp_agent/<会话>/`，模型的所有修改都发生在暂存区。
- 模型可用的工具（16 个中的新增 8 个）：`read_file` / `read_kpoints` /
  `apply_ops`（复用全部结构算子）/ `edit_incar` / `edit_kpoints` /
  `replace_file_text`（兜底整文替换，必须过解析器校验）/ `validate_inputs`
  / `commit_job`。
- 每次修改后自动重跑一致性检查（KSPACING×KPOINTS 冲突、ISPIN×MAGMOM 等），
  结果作为 issue 反馈给模型；最后一步 `validate_inputs` 的 verdict 也会给你看。
- **写盘只有一条路**：你点「写入」。模型在网页会话里拿不到写盘权限
  （`commit_job` 会被循环层拦截为"写入需要确认"）。

### 19.2 网页与命令行

网页新增「智能体」页签：源目录 + 一句任务 → 开始 → 时间线实时滚动
（每次工具调用与结果）→ 结束后看 POSCAR/INCAR/KPOINTS 三个 diff → 写入。
页头新增**模型下拉框**：列出本地端点上的全部模型，选中即写入
`vasp-prep.local.toml`（重启仍生效）并立即探活。

命令行（适合脚本/服务器）：

```bash
python -m vasp_core.agent --source 材料目录 --task "ENCUT 调到 520，顶层沿 a 滑移 1/3"
python -m vasp_core.agent --source 材料目录 --task "..." --yes-write  # 允许模型写盘（谨慎）
```

### 19.3 模型选型

任何 **OpenAI 兼容端点**都行（默认 Ollama `http://127.0.0.1:11434/v1`），
但必须支持 function calling：

| 显存 | 推荐 | 说明 |
| --- | --- | --- |
| ~8 GB | `qwen3.5:4b`（默认） | RTX 5060 Laptop 实测可用，Agent 能力突出 |
| 12 GB+ | `qwen3:8b` / `qwen3:14b` | 工具调用更稳，复杂任务更少走偏 |

模型不支持原生 function calling 时自动降级为 **JSON 动作协议**
（`{"action": 工具名, "args": {...}}`），行为一致，无需配置。

### 19.4 安全边界

- INCAR 白名单内的键严格校验取值格式；**未知键只警告**（VASP 本身也只警告并忽略）；
  **危险键**（LDAU*、NELECT、LHFCALC 等）默认拒绝，模型必须显式 `allow_dangerous=true`
  且你能在时间线上看到。
- 隐私按端点判定：端点是本机回环地址（127.0.0.1/localhost）时工具结果全文
  可见；远程端点自动降为摘要级别。
- 会话 trace 写进暂存区的 `agent_trace.jsonl`，可回放；写入永远创建
  **新目录**，绝不覆盖。

---

## 20. 记忆与历史（v4.5.0，长任务不再"失忆"）

v4.4.0 实测暴露的问题：任务做到后半段，对话越滚越长，本地小模型（默认
上下文只有 4096）**从头部静默截断**，把系统纪律和最初的任务一起丢掉——
模型开始反复读同一个文件、最后答非所问。v4.5.0 用四道防线解决：

### 20.1 上下文预算管理

`[agent] context_chars`（默认 8000）：每轮请求前检查对话体积，超限就把
**旧轮次压缩成一行摘要**（丢掉的全文不丢——存进记忆库，需要时用
`search_history` 找回），保留系统提示、任务重述和最近几轮原文。
`[agent] keep_recent`（默认 6）控制保留多少轮。压缩时时间线会显示一条
notice，工具结果的截断阈值不变（6000 字符）。

### 20.2 重复调用去重

同一工具 + 同参数 + 中间没有写过暂存文件 → 直接返回"与第 N 轮相同"
和上次结果的开头 400 字符，不再烧上下文；一旦有写入（纪元变化）立即放行。

### 20.3 embedding 记忆库（历史算例模块的地基）

- 端点：默认本地 Ollama（`http://127.0.0.1:11434/v1`，模型 `bge-m3`）；
  也可配 SiliconFlow 等远程端点——**远程必须显式 `[memory].confirm_remote=true`
  并配 API key**（文本会出网，宁可多拦一道）。v6.0.1 起不需要在网页上
  选：配置的端点失败会自动落到本地 ollama，本地也不可用才降级。
- 存储：纯标准库 sqlite3（`.memory/memory.sqlite3`），向量余弦检索，
  文本哈希去重；embedding 失败只降级不报错（智能体照常工作）。换过
  embedding 模型（维度不同）的旧向量在检索时自动跳过，不会算出垃圾分数。
- 智能体接入：压缩时丢掉的全文自动入库；新增工具 `search_history`
  （找早前信息或翻历史算例）；会话结束时任务+答复入库。
- 索引历史算例：`python -m vasp_core.memory index` 扫 `runs/` 与 `batches/`
  下每个含 POSCAR 的目录，把"构成/晶格/INCAR 键/目录"提一条摘要入库
  ——这就是后续历史算例模块的地基；`search|stats|probe|clear` 子命令见
  `docs/记忆与历史.md`。

### 20.4 多结果会话

写入不再终结会话：点「写入」落一个 `runs/<名称>/`，会话回到待命状态，
继续输入"把顶层旋转 60°"→ 再写入第二个结果。一个会话可以产出任意多个
算例目录（`written_dirs` 在会话状态里可见），正对滑移铁电"一个结构衍生
一族堆叠构型"的工作流。

### 20.5 配置一览

```toml
[agent]
context_chars = 8000   # 对话预算（字符）；超限自动压缩
keep_recent = 6        # 压缩时保留最近几轮

[memory]
backend = "ollama"     # ollama / siliconflow / off
model = "bge-m3"       # 两边同为 1024 维，切换不需要重建库
base_url = ""          # 留空按 backend 推断
confirm_remote = false # 远程端点必须显式确认知情
api_key_env = "SILICONFLOW_API_KEY"
top_k = 3
```

## 21. 历史算例页（v4.6.0，把记忆库搬到网页上）

顶部页签新增 **历史算例**：v4.5.0 建好的 embedding 记忆库（§20.3）现在
有了网页入口——浏览、搜索、重建索引、一键复用，全部不碰命令行。

- **状态行**：后端（ollama/siliconflow/off）、embedding 模型、库内条数
  （按类型分）。`backend=off` 或端点不可用时显示"记忆库未启用"，只能
  浏览历史不能语义搜索。
- **浏览 / 搜索**：搜索框留空 = 按时间倒序列出记录；输入自然语言（如
  「MoS2 层间旋转」）走向量检索，结果按相关度排序。类型下拉可只看
  `task`（**我提交的任务**，v4.8.0）/ `case`（index_runs 索引出的算例）/
  `tool_result`（智能体压缩丢的工具全文）/ `session_summary`（会话总结）。
- **我提交的任务（v4.8.0）**：每次往 `runs\` 落盘的那一刻——单文件 /
  批量 / 层间平移 / 旋转 / 智能体写入——你提交的任务原话就会自动记一条
  `kind=task`，带上产出目录与写入来源。历史列表里一眼看到"当时我说了
  什么、结果在哪个文件夹"，不用再翻 runs 目录猜。
- **重新索引**：一键扫 `runs/` 与 `batches/`，每个含 POSCAR 的目录提
  "构成/晶格/INCAR 键"摘要入库；内容没变的算例靠文本哈希去重，反复点
  不会膨胀；解析失败的目录跳过并计数。
- **每条记录的操作**：算例记录带两个按钮——**打开目录**（资源管理器；
  受限环境自动退回网页内目录视图）和**用智能体继续**（把该目录填进
  智能体页的源目录、切过去、聚焦任务框——例如"基于这个算例把顶层
  旋转 60° 再产出一个结果"）。

接口：`GET /api/memory/stats`、`GET /api/memory/list?query=&kind=&k=&limit=`、
`POST /api/memory/index`。安全边界不变：本页纯只读 + 索引写入记忆库，
不碰 runs/ 与源目录里的任何文件。

## 22. 设置页（v6.0.1：对话模型 + 记忆层后端；embedding 模型自动）

顶部页签的 **设置** 页有两块：**对话模型**（智能体调工具、改文件的那一个）
与 **记忆模型**（历史检索用的 embedding）。对话模型的模型名仍是 `[llm]`
的一部分；embedding 的**模型名不让用户选**——选后端就够了，模型由后端
自动决定。

- **对话模型卡**：内置四预设——本地 Ollama / DeepSeek / SiliconFlow /
  OpenAI，也支持保存任意 OpenAI 兼容端点为自定义配置（名字 + 地址 +
  模型 + API key）。「测试连接」用表单里的参数临时探活（不动配置）；
  「应用」写入 `[llm]` 并立即探活——运行中的智能体会话不受影响（它在
  启动时已捕获自己的配置），只对新会话生效。API key 存在本机
  `vasp-prep.local.toml`（gitignore 内），页面绝不回显。
- **key 直通（v4.8.1）**：内置预设本身不带 key；云端端点「测试/应用」
  时表单里填的 key 会一并使用并保存，云端没 key 直接 400 说明，不再拿
  占位值打出去换回一个看不懂的 401。
- **别名容错（v6.0.1）**：`/models` 列表可能滞后于服务端别名（如
  DeepSeek 列表只有 `deepseek-flash`，而 `deepseek-chat` 实际可用）——
  探活发现"列表里没有"时会真发一个 1-token 请求确认，能用就判在线。
- **记忆模型卡（v6.0.1）**：选后端（本地 Ollama / SiliconFlow 云端 / off）
  就够了——**embedding 模型名不用选，按后端自动**（本地 `bge-m3`、
  云端 `BAAI/bge-m3`，两者同为 1024 维）。云端端点要填 API key 并勾选
  "允许云端"；它失败（余额不足、key 失效、断网）时自动落回本地 ollama，
  本地也不可用才降级为"只能浏览、不能语义搜索"。`[memory].model` 仍可
  在 `vasp-prep.local.toml` 里手工覆盖（高级用法）。
- **页头双徽章**：`modelBadge`（对话模型在线状态）+ `memoryBadge`
  （记忆库状态），双模型健康一屏看完。

隐私边界不变：`[llm] privacy=strict` 时智能体工具结果仍只给摘要；
选云端对话模型 = 你知情文本会出网（与手改 toml 等价，不再多弹确认）。


## 23. 赝势匹配（v4.9.0，POSCAR ↔ 赝势库自动配对）

顶部页签新增 **赝势匹配**：把 POSCAR（或含 POSCAR 的目录）与你的赝势库
自动配对——选元素、选变体、算 ENCUT 上限、拼出能直接用的 POTCAR。
详细说明见本机文档 `docs/赝势匹配.md`。

- **库的位置**：显式 `--lib` → `[potcar].pp_dir` → 环境变量 `VASP_PP_DIR`
  → `~/Optpaw_PBE.54`；组织形式不限（最多下探 5 层），识别靠 POTCAR
  文件名 + `TITEL` 头部；解析结果带指纹缓存，库没变就秒级返回。
- **变体选择**：默认优先级 `_pv → 纯名 → _sv → _d → _h → _3 → _2 → _s`，
  自动选中在表格里标注；网页下拉 / `--map Mo=Mo_sv` / 工具 mapping 三种
  方式固定；库里没有的 TITEL 直接报错，绝不拼半对半错的 POTCAR。
- **缺元素软失败**：匹配表照常展示、issues 标 ERROR、网页锁掉写入按钮；
  落盘时才硬拒绝。
- **写入安全**：原子写 POTCAR + POTCAR.spec；已有 POTCAR 一律拒绝覆盖
  （显式 overwrite 才行）；confirm 闸与 /api/write 同款。
- **三个入口**：网页页签、`python -m vasp_core.potcar <POSCAR或目录>
  [--lib] [--write] [--out] [--map 元素=TITEL]`、智能体工具
  match_potcar / write_potcar。

## 24. 算法套件（v5.0.0，按算法批量产出算例目录）

顶部页签新增 **算法套件**：勾一批算法，一键为每个算法产出一个"能直接
上超算"的算例目录（`<前缀>-001-<算法名>`），复刻你手排 BN-input 的流程。
详细说明见本机文档 `docs/算法套件.md`。

- **两类算法**（内置注册表，可继续加）：
  - **IVDW 系**（全部 15 个合法值 0/1/2/3/4/10/11/12/13/14/15/20/21/202/263）：
    直接写 `IVDW = N`，无需计算包；
  - **具名系**：optPBE、optB86b、optB88、vdW-DF、vdW-DF2、rev-vdW-DF2、
    SCAN+rVV10、PBE——**自动把 IVDW 注释掉**（两者互斥，BN 的 INCAR 就是
    这个风格），换 `GGA/METAGGA + LUSE_VDW + 参数` 键组，并从计算包目录
    拷 `vdw_kernel.bindat`（PBE 不带）。
- **每目录五件套**：POSCAR（可叠加结构 ops，如扩胞/层间旋转）+ INCAR +
  KPOINTS（默认 20 20 1）+ POTCAR/POTCAR.spec（赝势匹配引擎自动拼写，
  缺元素只标 ERROR 不中断其他算例）+ sub.sh（源目录放好提交脚本模板就
  原样拷贝）。迭代轮数 >1 的算法（如 SCAN+rVV10 建议 2 轮）额外写
  ITERATION.md（cp CONTCAR POSCAR 再算的操作说明）。
- **入口**：网页页签（算法勾选 + 前缀 + K 点 + 计算包目录）、
  `python -m vasp_core.algorithms <源> --algos a,b [--out --prefix --ops-json
  --kpoints --iterations 算法=N]`、智能体工具 list_algorithms / run_algorithms。
- **安全**：目录已存在一律拒绝（绝不覆盖）；整个批量产出 confirm 闸；
  写盘成功记入历史算例页「我提交的任务」。

## 25. 相似材料检索（v6.0.0，MP 一键铺算例）

v6 全流程的第一段：给一个 POSCAR，让工具在 Materials Project 里把
"相似材料"找齐并批量下载——后续对每个目录跑算法套件，就是你手排
BN-input 的完整自动化。详见本机文档 `docs/智能体.md` §3。

- **"相似"的维度**（MP `/materials/summary/` 原生参数，2026-12 实测）：
  - `mode=subset`：含任一源元素的全部体系（最宽，K2MoS4/MoS2Cl3…）；
  - `mode=same`：同元素组合（chemsys=Mo-S 精确体系）；
  - `mode=2/3`：限定元素数（elements+nelements）；
  - 可叠加：带隙区间 `gap_min/gap_max`、只要稳定相 `stable`（默认开）、
    原胞原子数上限 `nsites_max`（找低维/单胞材料）。
- **两个入口**：CLI `python -m vasp_core.similar <POSCAR> [--mode --gap-min
  --gap-max --limit --download]`；智能体工具 `find_similar_materials`
  （只读候选清单）+ `download_similar_materials`（confirm 后批量落
  `materials/<subdir>/mp_<id>/`，单条失败不中断整批）。
- **v6 全流程编排**（智能体一句话）：
  1. `find_similar_materials`（如"含 Mo 或 S 的稳定半导体，gap 0.5~2 eV"）；
  2. `download_similar_materials`；
  3. 对每个目录 `run_algorithms`（ops 放 supercell 3x3x1 + rotate_layer
     上层 60°；algos 放 IVDW 系 + optPBE）；
  4. 每个输出根目录自动生成 **ITERATIONS.md 迭代总表**（哪个算法迭代
     几轮、哪轮要 `cp CONTCAR POSCAR` 再算），单算例另有 ITERATION.md；
  5. 把算例目录树拷上超算提交即可。

## 26. 自动记忆注入（v6.1.0，对标 VASPilot 的 CrewAI memory）

之前记忆只有 `search_history` 工具，需要模型**主动**去查——小模型几乎不
会调，体感"没有记忆"。v6.1.0 改成 **vaspilot 式**：智能体每次启动/续接时，
程序自动从记忆库召回相关内容，作为第一条消息注入 prompt；模型不需要做
任何事。

- **召回靠关键词，不依赖 embedding**：材料式（MoS2/BN/In2Se3）、算法名
  （optPBE/optB86b/vdW-DF2/rVV10/SCAN/D3/D4/TS/MBD）、参数（IVDW=11、
  ENCUT=500…）、操作词（扩胞/旋转/真空/赝势/迭代…）、历史路径
  （runs/…、batches/…）；按类目加权 + 30 天内时近加成。
- **embedding 只做补充**：可用时追加相似度 ≥0.35 的条目，不可用静默跳过。
  关键：`remember_many` 现在**文本永不丢**——embedding 坏了，文字照样入库，
  关键词召回不受影响（所以"embedding 无效可以不用弄"也成立）。
- **注入内容**：`【记忆】以下是记忆库里与你当前任务可能相关的历史…只作
  参考`，最多 `top_k` 条（默认 3）、`auto_memory_chars` 字符（默认 800）。
  同时推一条 notice："已自动注入 N 条相关历史记忆（关键词：…）"。
- **压缩不丢注入块**：上下文预算压缩历史时，注入块随 `carry` 保留。
- **开关**：`[agent] auto_memory = true/false`、`top_k`、`auto_memory_chars`。
- **失败静默**：记忆库打不开、召回异常都不影响任务本身。

