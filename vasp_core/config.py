"""配置读取：项目根目录下的 vasp-prep.toml（没有就用默认值）。

【做什么】把"模型地址、默认目录、网页端口"这些可调项从代码里拿出来，放进一个
         人可读的文件；换电脑部署时只改这个文件，不动代码。
【为什么这样干】配置写死在代码里，换一台机器就得改源码——那是维护灾难，
         而且用户（你）没法自己调，只能找写代码的人。
【不这么干会怎样】每次换端口/换模型名都要改 .py，改错一处整晚跑不起来。
【别的办法】也可以用环境变量，但 TOML 能写注释、能分层（[llm]/[ui]），
         更适合"看得懂、改得动"的场景；环境变量只作为临时覆盖。

配置文件长这样（vasp-prep.toml）：

    [paths]
    default_source = ""
    default_output = "runs"

    [llm]
    enabled = true
    base_url = "http://127.0.0.1:11434/v1"
    model = "qwen2.5-coder:7b"
    api_key = "ollama"
    timeout = 120
    privacy = "strict"

    [ui]
    host = "127.0.0.1"
    port = 8765
    auto_open = true
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

# 项目根 = vasp_core/ 的上一级。所有相对路径都相对于它解析，
# 这样无论从哪个目录启动 python，行为都一致。
ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "vasp-prep.toml"
# 本机私有配置（key 之类不该进仓库的东西）。已加入 .gitignore；
# 后读、逐键覆盖 vasp-prep.toml 的同名键。
LOCAL_CONFIG_FILE = ROOT / "vasp-prep.local.toml"


@dataclass
class PathsConfig:
    """默认目录。空字符串表示"每次由界面选"。

    【为什么这些目录能改】每个人盘符/目录习惯不同（有人放 D 盘、有人放网盘同步目录），
        写死了就得改代码。默认值只是"开箱即用"，改成绝对路径也行。
    【相对 vs 绝对】相对路径相对项目根（vasp-prep/），绝对路径原样使用。
    """

    default_source: str = ""
    default_output: str = "runs"      # 单文件前处理
    batches_dir: str = "batches"      # 批量前处理
    materials_dir: str = "materials"  # 数据库下载
    imports_dir: str = "imports"      # 手动导入（可完全不用）
    cache_dir: str = "cache"          # 检索缓存


@dataclass
class BatchConfig:
    """批量处理的上限。设上限是为了防止"手一抖选了 2000 个文件夹"。"""

    max_materials: int = 200     # 一次最多处理多少个材料
    max_dirs: int = 500          # 材料数 × 参数数 的上限（产物目录总数）
    recursive_depth: int = 0     # 0=只看根下第一层；1=再进一层；最多 3


@dataclass
class DbConfig:
    """数据库检索/下载：只支持 Materials Project 官方 API（需要 API key）。

    key 的优先级：环境变量 MP_API_KEY > vasp-prep.local.toml 的 [db].mp_api_key。
    仓库里的 vasp-prep.toml **不要**写 key（会被提交）；本机 key 一律放
    vasp-prep.local.toml（已在 .gitignore）或环境变量。
    """

    timeout: int = 30
    mp_api: str = "https://api.materialsproject.org"
    mp_api_key_env: str = "MP_API_KEY"   # key 的环境变量名（一般不用改）
    mp_api_key: str = ""                 # 运行时注入；默认从 env / local.toml 读


@dataclass
class PotcarConfig:
    """赝势库（POSCAR ↔ POTCAR 匹配用，v4.9.0）。

    pp_dir 指向"库的那一层"（如 potpaw_PBE.54/），其下按元素名分子目录、
    每个子目录里一个 POTCAR。默认读环境变量 VASP_PP_DIR（超算惯例），
    没有→ ~/Optpaw_PBE.54。网页/CLI 里也可以每次显式指定，不依赖这里。
    """

    pp_dir: str = field(default_factory=lambda: os.environ.get("VASP_PP_DIR") or "~/Optpaw_PBE.54")


@dataclass
class AlgorithmsConfig:
    """算法套件（v5.0.0）：批量产算例时的计算包与提交脚本来源。

    package_dir 放 vdw_kernel.bindat 这类"计算包"文件（用户把 VASP 的
    外挂文件集中放一个文件夹，像放 POSCAR 库一样）；空 = 到源目录里找。
    """

    package_dir: str = ""


@dataclass
class LlmConfig:
    """本地模型（或任何 OpenAI 兼容端点）的连接参数。

    privacy:
      - "strict"：只把中文指令 + 极简摘要（原子数、元素、晶格取整）发给模型，
                  不发坐标、不发文件内容。默认值，适合云端模型。
      - "normal"：允许发结构摘要（元素、晶格、原子数），仍不发坐标。
      - "off"   ：不调用模型，只用规则模式。
    """

    enabled: bool = True
    base_url: str = "http://127.0.0.1:11434/v1"
    # v4.4.0：默认模型从 qwen2.5-coder:7b 换成 qwen3.5:4b。
    # 【为什么】coder 系列是"代码补全"取向，工具调用/智能体行为不是训练重点；
    #          qwen3.5 小尺寸的 Agent 能力反而更好（见 docs/智能体.md 的选型说明）。
    model: str = "qwen3.5:4b"
    api_key: str = "ollama"
    timeout: int = 120
    privacy: str = "strict"


# v4.7.0 内置端点预设（设置页用）：任意 OpenAI 兼容 /v1/chat/completions 都能接。
# local.toml 的 [llm.profiles.<名字>] 同名条目只覆盖连接参数（base_url/model/
# api_key），label/builtin 来自这里——所以预设列表永远有这四个兜底。
LLM_PRESETS: dict[str, dict] = {
    "ollama-local": {"label": "本地 Ollama",
                     "base_url": "http://127.0.0.1:11434/v1",
                     "model": "qwen3.5:4b"},
    "deepseek": {"label": "DeepSeek（云端）",
                 "base_url": "https://api.deepseek.com/v1",
                 "model": "deepseek-chat"},
    "siliconflow": {"label": "SiliconFlow 硅基流动（云端）",
                    "base_url": "https://api.siliconflow.cn/v1",
                    "model": "deepseek-ai/DeepSeek-V3"},
    "openai": {"label": "OpenAI（云端）",
               "base_url": "https://api.openai.com/v1",
               "model": "gpt-4o-mini"},
}


@dataclass
class UiConfig:
    host: str = "127.0.0.1"  # 只监听本机，局域网里别人访问不到
    port: int = 8765
    auto_open: bool = True  # 启动后自动打开浏览器


@dataclass
class AgentConfig:
    """智能体循环的上下文预算（v4.5.0）。

    【为什么要有预算】Ollama 默认 num_ctx≈4096 token 且**从头部截断**请求——
        system 纪律和原任务最先被丢，模型就开始"忘记自己在干什么"（v4.4.x
        实测故障）。压缩历史是唯一可靠的防线：每轮请求前估算体量，超过预算
        就把旧的工具结果压成一行摘要（全文先进记忆库，可 search_history 找回）。
    context_chars 的取值参考：qwen 中文约 1 token/字 + 思考模型还有 reasoning
        开销，8000 字符 ≈ 6-8k token，在 Ollama 默认 4096 下仍偏紧但能活；
        设了 OLLAMA_CONTEXT_LENGTH=16384 的机器可以放心调到 20000。
    """

    context_chars: int = 8000   # 每轮请求的上下文预算（字符），超过就压缩历史
    keep_recent: int = 6        # 压缩时原样保留最近几个 assistant 轮（含其工具结果）
    # 自动记忆（v6.1.0）：会话开始前把相关历史自动注入 prompt（对标 VASPilot
    # 的 CrewAI memory=True）。关键词召回不依赖 embedding；语义补充可选。
    auto_memory: bool = True
    auto_memory_top_k: int = 3      # 最多注入几条历史
    auto_memory_chars: int = 800    # 注入块的总字符上限


@dataclass
class MemoryConfig:
    """embedding 记忆层（v4.5.0）：超长历史的"无损外存"。

    原理：压缩丢掉的全文、历史算例摘要全部存进本地向量库（SQLite），
    窗口按需检索——窗口有界、历史无限。也是后续"历史算例模块"的检索底座。
    backend 两个都是 OpenAI 兼容 /v1/embeddings，同一套代码：
      * "ollama"      ：本地 http://127.0.0.1:11434/v1（先 ollama pull bge-m3），
                        数据不出本机，默认值；
      * "siliconflow" ：https://api.siliconflow.cn/v1，BAAI/bge-m3 同型号同
                        1024 维，换端点向量库不用重建——但**结构数据会出本机**，
                        必须显式 confirm_remote=true 才启用（隐私按端点判定，
                        与 llm.privacy 同一哲学）；
      * "off"         ：关闭（压缩照常工作，只是丢掉的全文不入库）。
    """

    backend: str = "ollama"
    # 空 = 按后端自动（ollama → bge-m3，siliconflow → BAAI/bge-m3）。
    # 网页不再让用户选模型：embedding 模型是后端实现细节，跟 vaspilot 一样自动。
    model: str = ""
    base_url: str = ""            # 空 = 按 backend 推断默认端点
    api_key_env: str = "SILICONFLOW_API_KEY"
    api_key: str = ""             # 运行时注入：env > local.toml > 主 toml
    confirm_remote: bool = False  # 远程端点必须显式 true：确认接受"数据出本机"
    timeout: int = 30
    top_k: int = 3                # search_history 默认返回条数


@dataclass
class Config:
    paths: PathsConfig = field(default_factory=PathsConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    batch: BatchConfig = field(default_factory=BatchConfig)
    db: DbConfig = field(default_factory=DbConfig)
    potcar: PotcarConfig = field(default_factory=PotcarConfig)
    algorithms: AlgorithmsConfig = field(default_factory=AlgorithmsConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    # v4.7.0：用户自定义的对话端点配置（设置页保存的），键=名字（如 "my-deepseek"），
    # 值={"label","base_url","model","api_key"}；与内置 LLM_PRESETS 合并展示。
    # 只存这里，加载时整块进 cfg.llm_profiles；"应用"动作才真正改 [llm]。
    llm_profiles: dict = field(default_factory=dict)
    root: Path = ROOT
    source_file: Path | None = None  # 实际读到的配置文件（None=全用默认）


def _load_toml(path: Path) -> dict:
    """读 TOML；文件不存在或 Python 太老（<3.11 没 tomllib）就返回空 dict。

    【坑】不要在这里抛异常：配置文件坏了应该是"用默认值 + 提示"，
         而不是"程序根本起不来"。所以只有语法错误才抛（由 load() 转成提示）。
    """
    if not path.exists():
        return {}
    try:
        import tomllib  # Python 3.11+ 自带；3.12/3.14 都有
    except ModuleNotFoundError:  # pragma: no cover - 兼容 3.9/3.10
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def _env_override(cfg: Config) -> Config:
    """用环境变量做一次性覆盖，方便临时切模型/端口，不污染配置文件。

    支持：VASP_PREP_LLM_BASE / VASP_PREP_LLM_MODEL / VASP_PREP_PORT
    优先级：环境变量 > vasp-prep.toml > 默认值
    """
    if v := os.environ.get("VASP_PREP_LLM_BASE"):
        cfg.llm.base_url = v
    if v := os.environ.get("VASP_PREP_LLM_MODEL"):
        cfg.llm.model = v
    if v := os.environ.get("VASP_PREP_PORT"):
        try:
            cfg.ui.port = int(v)
        except ValueError:
            pass
    # 无浏览器环境（服务器/自动化测试）用 VASP_PREP_NO_BROWSER=1 关掉自动打开
    if os.environ.get("VASP_PREP_NO_BROWSER"):
        cfg.ui.auto_open = False
    # MP：端点可覆盖；key 优先级 = 环境变量 > local.toml（后者已在 load 里套好）
    if v := os.environ.get("VASP_PREP_MP_API"):
        cfg.db.mp_api = v.rstrip("/")
    if v := os.environ.get(cfg.db.mp_api_key_env):
        cfg.db.mp_api_key = v.strip()
    # 记忆层：key 按配置的 env 名读取；VASP_PREP_MEMORY=off 可临时整体关闭
    if v := os.environ.get(cfg.memory.api_key_env):
        cfg.memory.api_key = v.strip()
    if os.environ.get("VASP_PREP_MEMORY", "").lower() in ("off", "0", "false"):
        cfg.memory.backend = "off"
    return cfg


def _apply_data(cfg: Config, data: dict) -> None:
    """把一份 TOML 解析结果逐键套到 cfg 上（键不存在就用 cfg 现值）。"""
    pa = data.get("paths", {})
    cfg.paths.default_source = str(pa.get("default_source", cfg.paths.default_source))
    cfg.paths.default_output = str(pa.get("default_output", cfg.paths.default_output))
    cfg.paths.batches_dir = str(pa.get("batches_dir", cfg.paths.batches_dir))
    cfg.paths.materials_dir = str(pa.get("materials_dir", cfg.paths.materials_dir))
    cfg.paths.imports_dir = str(pa.get("imports_dir", cfg.paths.imports_dir))
    cfg.paths.cache_dir = str(pa.get("cache_dir", cfg.paths.cache_dir))

    bt = data.get("batch", {})
    cfg.batch.max_materials = int(bt.get("max_materials", cfg.batch.max_materials))
    cfg.batch.max_dirs = int(bt.get("max_dirs", cfg.batch.max_dirs))
    cfg.batch.recursive_depth = int(bt.get("recursive_depth", cfg.batch.recursive_depth))

    db = data.get("db", {})
    cfg.db.timeout = int(db.get("timeout", cfg.db.timeout))
    cfg.db.mp_api = str(db.get("mp_api", cfg.db.mp_api)).rstrip("/")
    cfg.db.mp_api_key_env = str(db.get("mp_api_key_env", cfg.db.mp_api_key_env))
    cfg.db.mp_api_key = str(db.get("mp_api_key", cfg.db.mp_api_key))

    pc = data.get("potcar", {})
    cfg.potcar.pp_dir = str(pc.get("pp_dir", cfg.potcar.pp_dir))

    alg = data.get("algorithms", {})
    cfg.algorithms.package_dir = str(alg.get("package_dir", cfg.algorithms.package_dir))

    ll = data.get("llm", {})
    cfg.llm.enabled = bool(ll.get("enabled", cfg.llm.enabled))
    cfg.llm.base_url = str(ll.get("base_url", cfg.llm.base_url)).rstrip("/")
    cfg.llm.model = str(ll.get("model", cfg.llm.model))
    cfg.llm.api_key = str(ll.get("api_key", cfg.llm.api_key))
    cfg.llm.timeout = int(ll.get("timeout", cfg.llm.timeout))
    cfg.llm.privacy = str(ll.get("privacy", cfg.llm.privacy))
    # v4.7.0：[llm.profiles.<名字>] 嵌套表（自定义端点设置页保存用）。
    # tomllib 在 Python 3.11+ 解析嵌套表没问题；3.9/3.10 的兜底解析器
    # 认不出嵌套表（返回空 dict）——设置页会优雅退化成只有预设。
    profiles = data.get("llm", {}).get("profiles", {})
    if isinstance(profiles, dict):
        for name, prof in profiles.items():
            if isinstance(prof, dict):
                cfg.llm_profiles[str(name)] = {
                    "label": str(prof.get("label", name)),
                    "base_url": str(prof.get("base_url", "")).rstrip("/"),
                    "model": str(prof.get("model", "")),
                    "api_key": str(prof.get("api_key", "")),
                }

    ui = data.get("ui", {})
    cfg.ui.host = str(ui.get("host", cfg.ui.host))
    cfg.ui.port = int(ui.get("port", cfg.ui.port))
    cfg.ui.auto_open = bool(ui.get("auto_open", cfg.ui.auto_open))

    ag = data.get("agent", {})
    cfg.agent.context_chars = int(ag.get("context_chars", cfg.agent.context_chars))
    cfg.agent.keep_recent = int(ag.get("keep_recent", cfg.agent.keep_recent))
    if "auto_memory" in ag:
        cfg.agent.auto_memory = bool(ag.get("auto_memory"))
    cfg.agent.auto_memory_top_k = int(ag.get("auto_memory_top_k",
                                            cfg.agent.auto_memory_top_k))
    cfg.agent.auto_memory_chars = int(ag.get("auto_memory_chars",
                                            cfg.agent.auto_memory_chars))

    mm = data.get("memory", {})
    cfg.memory.backend = str(mm.get("backend", cfg.memory.backend)).lower()
    cfg.memory.model = str(mm.get("model", cfg.memory.model))
    cfg.memory.base_url = str(mm.get("base_url", cfg.memory.base_url)).rstrip("/")
    cfg.memory.api_key_env = str(mm.get("api_key_env", cfg.memory.api_key_env))
    cfg.memory.api_key = str(mm.get("api_key", cfg.memory.api_key))
    cfg.memory.confirm_remote = bool(mm.get("confirm_remote", cfg.memory.confirm_remote))
    cfg.memory.timeout = int(mm.get("timeout", cfg.memory.timeout))
    cfg.memory.top_k = int(mm.get("top_k", cfg.memory.top_k))


def load(path: str | Path | None = None) -> Config:
    """读配置。默认 vasp-prep.toml，再叠加 vasp-prep.local.toml（本机私有，键覆盖）。

    传 path 可指定主文件（测试用）；local 文件只在它是"另一份文件"时才叠加。
    """
    p = Path(path).expanduser().resolve() if path else CONFIG_FILE
    cfg = Config(source_file=p if p.exists() else None)
    _apply_data(cfg, _load_toml(p))
    if LOCAL_CONFIG_FILE.exists() and LOCAL_CONFIG_FILE.resolve() != p:
        _apply_data(cfg, _load_toml(LOCAL_CONFIG_FILE))
    return _env_override(cfg)


def save_local_db_key(api_key: str) -> Path:
    """把 MP API key 写进 vasp-prep.local.toml 的 [db].mp_api_key（本机文件，不入库）。

    只做"单键替换/追加"，不做通用 TOML 序列化：保留文件里其它行和注释。
    """
    key = (api_key or "").strip()
    if not key or len(key) > 256 or any(c.isspace() for c in key):
        raise ValueError("MP API key 不能为空，且不能含空白字符（长度 1-256）")
    if LOCAL_CONFIG_FILE.exists():
        lines = LOCAL_CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    else:
        lines = []
    # 找已有的 [db] 段与段内的 mp_api_key 行；没有就记录插入位置
    in_db = False
    db_start = -1
    key_line = -1
    insert_at = -1  # [db] 段内"最后一个键行"之后
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            in_db = (s == "[db]")
            if in_db:
                db_start = i
                insert_at = -1
            continue
        if not in_db or not s or s.startswith("#"):
            continue
        insert_at = i + 1  # 顺序扫描，始终指向当前最后一个键行之后
        if s.split("=")[0].strip() == "mp_api_key":
            key_line = i
    new_line = f"mp_api_key = {json.dumps(key)}"
    if key_line >= 0:
        lines[key_line] = new_line
    elif db_start >= 0:
        lines.insert(insert_at if insert_at > db_start else db_start + 1, new_line)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[db]")
        lines.append(new_line)
    LOCAL_CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(LOCAL_CONFIG_FILE, 0o600)  # Windows 上常被忽略，失败不致命
    except OSError:
        pass
    return LOCAL_CONFIG_FILE


def save_local_llm_model(model: str) -> Path:
    """把选中的模型名写进 vasp-prep.local.toml 的 [llm].model（本机文件，不入库）。

    【做什么】网页"模型选择"下拉框选中后调用：即时生效（调用方同时改内存里的
             CFG.llm.model），并持久化到本机私有配置，重启后仍然生效。
    【为什么写 local 而不是主配置】vasp-prep.toml 是 git 跟踪的公共文件，
             模型选择是"本机偏好"，写进去会污染提交历史；load() 本来就
             用 local 文件逐键覆盖主配置（见 load()），所以重启后依然生效。
    【实现】复用 save_local_db_key 的"单键替换/追加"套路：只动 [llm] 段的
            model 一行，文件里其它行和注释原样保留。
    """
    model = (model or "").strip()
    if not model or len(model) > 128 or any(c.isspace() for c in model):
        raise ValueError("模型名不能为空，且不能含空白字符（长度 1-128）")
    if LOCAL_CONFIG_FILE.exists():
        lines = LOCAL_CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    else:
        lines = []
    in_llm = False
    llm_start = -1
    model_line = -1
    insert_at = -1  # [llm] 段内"最后一个键行"之后
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            in_llm = (s == "[llm]")
            if in_llm:
                llm_start = i
                insert_at = -1
            continue
        if not in_llm or not s or s.startswith("#"):
            continue
        insert_at = i + 1
        if s.split("=")[0].strip() == "model":
            model_line = i
    new_line = f"model = {json.dumps(model)}"
    if model_line >= 0:
        lines[model_line] = new_line
    elif llm_start >= 0:
        lines.insert(insert_at if insert_at > llm_start else llm_start + 1, new_line)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[llm]")
        lines.append(new_line)
    LOCAL_CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return LOCAL_CONFIG_FILE


def _set_section_key(section: str, updates: dict[str, str | None]) -> Path:
    """在 local.toml 的 [section] 段里替换/追加若干键（v4.7.0 通用化）。

    【套路】沿用 save_local_db_key：只动指定键行，文件其它行与注释原样保留。
    值为 None 的键跳过不动（"只改模型名，不动地址"这类局部更新用）。
    section 必须是简单的段名（[llm] / [memory]），不接受嵌套表头。
    """
    if not section or not section.isalnum() and "_" not in section:
        raise ValueError(f"非法段名：{section!r}")
    updates = {k: v for k, v in updates.items() if v is not None}
    if not updates:
        raise ValueError("没有要写的键")
    for key, value in updates.items():
        if not key or any(c.isspace() for c in key) or "=" in key:
            raise ValueError(f"非法键名：{key!r}")
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} 的值不能含换行")
    if LOCAL_CONFIG_FILE.exists():
        lines = LOCAL_CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    else:
        lines = []
    in_section = False
    section_start = -1
    key_lines: dict[str, int] = {}
    insert_at = -1  # 段内"最后一个键行"之后
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            in_section = (s == f"[{section}]")
            if in_section:
                section_start = i
                insert_at = -1
                key_lines = {}
            continue
        if not in_section or not s or s.startswith("#"):
            continue
        insert_at = i + 1
        key_lines[s.split("=")[0].strip()] = i
    for key, value in updates.items():
        new_line = f"{key} = {json.dumps(value)}"
        if key in key_lines:
            lines[key_lines[key]] = new_line
        elif section_start >= 0:
            lines.insert(insert_at if insert_at > section_start else section_start + 1,
                         new_line)
            # 后面的键要插在刚插入的行之后，保持段内顺序
            insert_at += 1
            for k in key_lines:
                if key_lines[k] >= insert_at - 1:
                    key_lines[k] += 1
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"[{section}]")
            lines.append(new_line)
            section_start = len(lines) - 2
            insert_at = len(lines)
    LOCAL_CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return LOCAL_CONFIG_FILE


def save_local_potcar_dir(pp_dir: str) -> Path:
    """把赝势库根目录写进 local.toml 的 [potcar].pp_dir（v4.9.0 设置/匹配页用）。

    调用方负责同时更新内存里的 CFG.potcar.pp_dir，让它立即生效。
    """
    pp_dir = (pp_dir or "").strip()
    if not pp_dir:
        raise ValueError("赝势库目录不能为空")
    if "\x00" in pp_dir:
        raise ValueError("赝势库目录含非法字符")
    return _set_section_key("potcar", {"pp_dir": pp_dir})


def save_local_llm_endpoint(base_url: str, model: str, api_key: str | None = None) -> Path:
    """把"当前使用的对话端点"写进 local.toml 的 [llm]（v4.7.0 设置页"应用"）。

    base_url/model 必填；api_key=None 表示不动现有值（本地端点不填 key）。
    调用方负责同时更新内存里的 CFG.llm，让它立即生效。
    """
    base_url = (base_url or "").strip().rstrip("/")
    model = (model or "").strip()
    if not base_url.lower().startswith(("http://", "https://")):
        raise ValueError("端点地址必须以 http:// 或 https:// 开头")
    if not model or len(model) > 128 or any(c.isspace() for c in model):
        raise ValueError("模型名不能为空，且不能含空白字符（长度 1-128）")
    updates: dict[str, str | None] = {"base_url": base_url, "model": model}
    if api_key is not None:
        api_key = api_key.strip()
        if len(api_key) > 256:
            raise ValueError("API key 太长（上限 256）")
        updates["api_key"] = api_key
    return _set_section_key("llm", updates)


def save_local_llm_profile(name: str, base_url: str, model: str,
                           api_key: str) -> Path:
    """保存/更新一个自定义对话端点配置（local.toml 的 [llm.profiles.<名字>]）。

    【为什么不复用 _set_section_key】嵌套表头 [llm.profiles.<名字>] 是"整块"
    替换：同名 profile 直接整块重写，不同名追加到文件尾部；TOML 规定同名表
    定义两次是语法错误，所以这里维护"块"而不是"键"。
    名字限字母数字下划线连字符（1-40），防止点号把嵌套层级写歪。
    """
    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise ValueError("配置名只能用字母/数字/下划线/连字符（长度 1-40）")
    base_url = (base_url or "").strip().rstrip("/")
    model = (model or "").strip()
    api_key = (api_key or "").strip()
    if not base_url.lower().startswith(("http://", "https://")):
        raise ValueError("端点地址必须以 http:// 或 https:// 开头")
    if not model or len(model) > 128 or any(c.isspace() for c in model):
        raise ValueError("模型名不能为空，且不能含空白字符（长度 1-128）")
    if len(api_key) > 256:
        raise ValueError("API key 太长（上限 256）")
    header = f"[llm.profiles.{name}]"
    block = [header,
             f"label = {json.dumps(name)}",
             f"base_url = {json.dumps(base_url)}",
             f"model = {json.dumps(model)}",
             f"api_key = {json.dumps(api_key)}"]
    if LOCAL_CONFIG_FILE.exists():
        lines = LOCAL_CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    else:
        lines = []
    start = end = -1
    for i, ln in enumerate(lines):
        if ln.strip() == header:
            start = i
            end = i + 1
            for j in range(i + 1, len(lines)):
                s = lines[j].strip()
                if s.startswith("[") and s.endswith("]"):
                    break
                end = j + 1
            break
    if start >= 0:
        lines[start:end] = block
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(block)
    LOCAL_CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return LOCAL_CONFIG_FILE


def save_local_memory_config(backend: str | None = None, model: str | None = None,
                             base_url: str | None = None,
                             api_key: str | None = None,
                             confirm_remote: bool | None = None) -> Path:
    """把记忆层（embedding）配置写进 local.toml 的 [memory]（v4.7.0 设置页）。

    全部可选：None = 这一键不动。调用方负责同步内存里的 CFG.memory，
    并重建 webui 的记忆库单例（webui._MEMORY_STORE = None）。
    """
    updates: dict[str, str | None] = {}
    if backend is not None:
        backend = backend.strip().lower()
        if backend not in ("ollama", "siliconflow", "off"):
            raise ValueError("backend 只能是 ollama / siliconflow / off")
        updates["backend"] = backend
    if model is not None:
        model = model.strip()
        # 空串 = 自动（按后端选默认模型）；非空才做严格校验
        if model and (len(model) > 128 or any(c.isspace() for c in model)):
            raise ValueError("模型名不能含空白字符（长度 1-128）；留空 = 按后端自动")
        updates["model"] = model
    if base_url is not None:
        base_url = base_url.strip().rstrip("/")
        if base_url and not base_url.lower().startswith(("http://", "https://")):
            raise ValueError("端点地址必须以 http:// 或 https:// 开头（留空 = 按 backend 推断）")
        updates["base_url"] = base_url
    if api_key is not None:
        api_key = api_key.strip()
        if len(api_key) > 256:
            raise ValueError("API key 太长（上限 256）")
        updates["api_key"] = api_key
    if confirm_remote is not None:
        updates["confirm_remote"] = "true" if confirm_remote else "false"
    if not updates:
        raise ValueError("没有要写的键")
    return _set_section_key("memory", updates)


def as_dict(cfg: Config) -> dict:
    """给网页/命令行看的精简配置（不含 api_key，避免日志泄露）。"""
    return {
        "root": str(cfg.root),
        "source_file": str(cfg.source_file) if cfg.source_file else None,
        "paths": {"default_source": cfg.paths.default_source,
                  "default_output": cfg.paths.default_output,
                  "batches_dir": cfg.paths.batches_dir,
                  "materials_dir": cfg.paths.materials_dir,
                  "imports_dir": cfg.paths.imports_dir,
                  "cache_dir": cfg.paths.cache_dir},
        "batch": {"max_materials": cfg.batch.max_materials,
                  "max_dirs": cfg.batch.max_dirs,
                  "recursive_depth": cfg.batch.recursive_depth},
        "llm": {"enabled": cfg.llm.enabled, "base_url": cfg.llm.base_url,
                "model": cfg.llm.model, "privacy": cfg.llm.privacy,
                "timeout": cfg.llm.timeout},
        "ui": {"host": cfg.ui.host, "port": cfg.ui.port, "auto_open": cfg.ui.auto_open},
        # db 只给端点与"key 是否已配置"的布尔，永不输出 key 本身
        "db": {"mp_api": cfg.db.mp_api,
               "mp_api_key_env": cfg.db.mp_api_key_env,
               "mp_api_key_set": bool(cfg.db.mp_api_key)},
        "potcar": {"pp_dir": cfg.potcar.pp_dir},
        "algorithms": {"package_dir": cfg.algorithms.package_dir},
        "agent": {"context_chars": cfg.agent.context_chars,
                  "keep_recent": cfg.agent.keep_recent,
                  "auto_memory": cfg.agent.auto_memory,
                  "auto_memory_top_k": cfg.agent.auto_memory_top_k,
                  "auto_memory_chars": cfg.agent.auto_memory_chars},
        # 记忆层同样永不输出 api_key；远程端点是否已确认也如实上报
        "memory": {"backend": cfg.memory.backend, "model": cfg.memory.model,
                   "base_url": cfg.memory.base_url,
                   "api_key_set": bool(cfg.memory.api_key),
                   "confirm_remote": cfg.memory.confirm_remote,
                   "top_k": cfg.memory.top_k},
    }
