# -*- coding: utf-8 -*-
"""_fixtures.py —— 测试共用的真实结构样本。

【为什么内嵌而不是读 batches/】batches/ 在 .gitignore 里（用户自己的计算数据），
    换一台机器克隆仓库就没有这个文件；测试必须只依赖仓库内的东西。
    这里内嵌的是真实算过的双层 MoS2（batches/batch_20261113-0849_edit/MoS2/POSCAR），
    六方晶胞、Selective dynamics、带速度块，和用户手里的输入一模一样。
"""

import shutil
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 真实双层 MoS2（2H 堆叠，c 轴堆垛 + 15.5 Å 真空）。
# 结构事实（手算+实测核对，测断言用）：
#   晶格 a=3.1905640694 Å（六方，a=b）、c=24.8367528758 Å，c⊥ab
#   层 1（底层）= 原子 2,5,6（Mo(0,0,z) + 2×S），层 2（顶层）= 原子 1,3,4
#   层内 Mo-S ≈ 1.55 Å；层间 S-S ≈ 3.09 Å；真空 ≈ 15.51 Å
MOS2_POSCAR = """MoS2
1.0
  3.1905640694  0  0
  1.5952820347  2.7631095365  0
  0  0  24.8367528758
  Mo  S
  2  4
Selective dynamics
Direct
  0.3333333333  0.3333333333  0.449841244   T   T   T
  0  0  0.2000159312   T   T   T
  0.6666666667  0.6666666667  0.5125854638   T   T   T
  0.6666666667  0.6666666667  0.3871455972   T   T   T
  0.3333333333  0.3333333333  0.2626888694   T   T   T
  0.3333333333  0.3333333333  0.1372504776   T   T   T

  0  0  0
  0  0  0
  0  0  0
  0  0  0
  0  0  0
  0  0  0
"""

MOS2_D_AXIS = 24.8367528758
MOS2_GAP = 3.0911        # 层 1↔层 2 间隙（Å）
MOS2_VACUUM = 15.5147    # 环回真空（Å）
MOS2_LAYER1 = [2, 5, 6]  # 1 基原子号
MOS2_LAYER2 = [1, 3, 4]


class Base(unittest.TestCase):
    """临时目录基类：与 test_core.py 的 Base 同一套约定（原因见那里注释）。"""

    def setUp(self):
        # 不用 tempfile 默认目录：本机 TEMP 在沙箱外，写会 PermissionError；
        # 也不用 mkdtemp：Python 3.14 上它建的 0o700 目录自不可写（已知怪癖）。
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"case_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def write(self, name: str, text: str) -> Path:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def mos2(self, name: str = "MoS2") -> Path:
        """把双层 MoS2 写进 <tmp>/<name>/POSCAR，返回目录（read_poscar 用）。"""
        d = self.tmp / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        return d


class FakeEmbedClient:
    """假 embedding 后端：词袋式确定性向量（不联网，向量维度 16）。

    向量构造：对固定词表逐词命中 +1，其余维度为 0——两个文本的相似度
    完全由共同词决定，测试里"搜什么就命中什么"可预测。
    """

    DIM = 16
    VOCAB = ("encut", "incar", "poscar", "mos2", "旋转", "平移", "真空",
             "kpoints", "晶格", "层间", "顶层", "扩胞", "slab", " stacking",
             "能量", "收敛")

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls = 0
        self.model = "fake-bge-m3"   # VectorStore.stats() 会读 client.model

    def embed(self, texts):
        self.calls += 1
        if self.fail:
            from vasp_core.memory import MemoryUnavailable
            raise MemoryUnavailable("fake 后端故意失败")
        vecs = []
        for t in texts:
            v = [0.0] * self.DIM
            low = t.lower()
            for i, w in enumerate(self.VOCAB):
                if w.lower() in low:
                    v[i] = 1.0
            vecs.append(v)
        return vecs

    def probe(self):
        return {"dims": self.DIM, "latency_ms": 0.1}

