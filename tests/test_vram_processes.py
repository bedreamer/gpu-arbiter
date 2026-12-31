"""arbiter/vram.py 的 nvidia-smi 明细解析：query_detail / query_processes / snapshot_all。

不碰 GPU、不跑真的 nvidia-smi：用本机实测输出（RTX 4080 SUPER / 驱动 610.88）做 fixture，
把 ``subprocess.run`` 换成返回固定文本的替身，``shutil.which`` 一并换成「装过」。
"""

import subprocess

import pytest

from arbiter import vram

# `nvidia-smi --query-gpu=index,name,driver_version,memory.total,memory.used,memory.free,
#  utilization.gpu,temperature.gpu,fan.speed,power.draw,power.limit --format=csv,noheader,nounits`
# 的本机实测输出（11 列）。
_DETAIL_LINE = (
    "0, NVIDIA GeForce RTX 4080 SUPER, 610.88, 16376, 1095, 14953, 0, 44, 0, 10.43, 320.00\n"
)

# `nvidia-smi -i 0` 裸表格：上半是 GPU 汇总表（不能被当成进程行），下半是 Processes 表。
# Processes 表里 2084 / 5348 / 11472 三行是实测原样；后两行按同样列宽补出两种边界：
# 单进程显存有值（`1234MiB`）、权限不足（`[Insufficient Permissions]`，这一行拿不到进程名）。
_TABLE_OUT = r"""\
+-----------------------------------------------------------------------------------------+
| NVIDIA-SMI 610.88                 Driver Version: 610.88         CUDA Version: 13.0     |
|-----------------------------------------+------------------------+----------------------+
| GPU  Name                 Persistence-M | Bus-Id          Disp.A | Volatile Uncorr. ECC |
| Fan  Temp   Perf          Pwr:Usage/Cap |           Memory-Usage | GPU-Util  Compute M. |
|=========================================+========================+======================|
|   0  NVIDIA GeForce RTX 4080 SUPER    WDDM  |   00000000:01:00.0  On |                  N/A |
|  0%   44C    P8             10W /  320W |    1095MiB /  16376MiB |      0%      Default |
|                                         |                        |                  N/A |
+-----------------------------------------+------------------------+----------------------+

+-----------------------------------------------------------------------------------------+
| Processes:                                                                              |
|  GPU   GI   CI              PID   Type   Process name                        GPU Memory |
|        ID   ID                                                               Usage      |
|=========================================================================================|
|    0   N/A  N/A            2084    C+G   ...in\git-credential-manager.exe      N/A      |
|    0   N/A  N/A            5348      C   ...pData\Local\tela\bin\tela.exe      N/A      |
|    0   N/A  N/A           11472    C+G   C:\Windows\explorer.exe               N/A      |
|    0   N/A  N/A           20001      C   ...\python.exe                     1234MiB    |
|    0   N/A  N/A           30001      C   [Insufficient Permissions]            N/A      |
+-----------------------------------------------------------------------------------------+
"""

# 只有表头、一条进程行都没有（GPU 空着）：要返回 []，而不是 None。
_TABLE_EMPTY = r"""\
| Processes:                                                                              |
|  GPU   GI   CI              PID   Type   Process name                        GPU Memory |
|        ID   ID                                                               Usage      |
|=========================================================================================|
+-----------------------------------------------------------------------------------------+
"""

# 全部是 N/A（Windows WDDM 的常态）：进程能列出来，但单进程显存拿不到。
_TABLE_ALL_NA = r"""\
|    0   N/A  N/A            2084    C+G   ...in\git-credential-manager.exe      N/A      |
|    0   N/A  N/A            5348      C   ...pData\Local\tela\bin\tela.exe      N/A      |
"""

_DETAIL_ARGS = (
    "--query-gpu=index,name,driver_version,memory.total,memory.used,memory.free,"
    "utilization.gpu,temperature.gpu,fan.speed,power.draw,power.limit"
)


class _SmiStub:
    """nvidia-smi 替身：按参数里的 `--query-gpu` 分流，返回预设的 stdout 与退出码。"""

    def __init__(self, detail=_DETAIL_LINE, table=_TABLE_OUT, detail_rc=0, table_rc=0, exc=None):
        self.detail, self.table = detail, table
        self.detail_rc, self.table_rc = detail_rc, table_rc
        self.exc = exc
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):  # noqa: ARG002  替身忽略 timeout 等关键字
        self.calls.append(list(args))
        if self.exc is not None:
            raise self.exc
        is_query = any(a.startswith("--query-gpu") for a in args)
        rc = self.detail_rc if is_query else self.table_rc
        stdout = self.detail if is_query else self.table
        return subprocess.CompletedProcess(args, rc, stdout=stdout, stderr="")


@pytest.fixture()
def smi(monkeypatch):
    """把 nvidia-smi 换成替身；返回 stub 以便改 stdout / 退出码 / 断言调用参数。"""
    stub = _SmiStub()
    monkeypatch.setattr(vram.shutil, "which", lambda name: "nvidia-smi" if name == "nvidia-smi" else None)
    monkeypatch.setattr(vram.subprocess, "run", stub)
    return stub


# --------------------------------------------------------------------------- query_detail
def test_query_detail_parses_real_output(smi):
    """11 列逐列对上：整数列是 int，功耗是 float，字段名与契约一字不差。"""
    detail = vram.query_detail(0)

    assert detail == {
        "index": 0, "name": "NVIDIA GeForce RTX 4080 SUPER", "driver": "610.88",
        "total_mib": 16376, "used_mib": 1095, "free_mib": 14953,
        "util_pct": 0, "temp_c": 44, "fan_pct": 0, "power_w": 10.43, "power_limit_w": 320.0,
    }
    assert isinstance(detail["power_w"], float)
    assert isinstance(detail["used_mib"], int)


def test_query_detail_uses_query_gpu_command(smi):
    """命令行就是契约里那一条：--query-gpu=... + --format=csv,noheader,nounits + -i <gpu>。"""
    vram.query_detail(0)

    args = smi.calls[0]
    assert args[0] == "nvidia-smi"
    assert _DETAIL_ARGS in args
    assert "--format=csv,noheader,nounits" in args
    assert args[-2:] == ["-i", "0"]


def test_query_detail_unparsable_numeric_columns_become_none(smi):
    """`[N/A]`（无风扇的卡 / 受限容器）置 None，其余列照旧，绝不抛。"""
    smi.detail = (
        "0, NVIDIA GeForce RTX 4080 SUPER, 610.88, 16376, 1095, 14953, 0, [N/A], [N/A], 10.43, 320.00\n"
    )

    detail = vram.query_detail(0)

    assert detail["temp_c"] is None
    assert detail["fan_pct"] is None
    assert detail["util_pct"] == 0
    assert detail["power_w"] == 10.43


def test_query_detail_keeps_comma_inside_gpu_name(smi):
    """型号里带逗号（`NVIDIA A100-SXM4, 80GB`）不能把列错位：数值列固定在最后 8 个。"""
    smi.detail = "1, NVIDIA A100-SXM4, 80GB, 535.104, 81920, 100, 81820, 5, 40, 30, 60.5, 400.00\n"

    detail = vram.query_detail(0)

    assert detail["index"] == 1
    assert detail["name"] == "NVIDIA A100-SXM4, 80GB"
    assert detail["driver"] == "535.104"
    assert detail["total_mib"] == 81920
    assert detail["used_mib"] == 100
    assert detail["free_mib"] == 81820
    assert detail["power_limit_w"] == 400.0


def test_query_detail_returns_none_on_nonzero_exit(smi):
    smi.detail_rc = 1

    assert vram.query_detail(0) is None


def test_query_detail_returns_none_on_garbled_output(smi):
    """列数不够 / 空输出都算「解析不了」→ None（不是抛异常）。"""
    smi.detail = "N/A\n"
    assert vram.query_detail(0) is None

    smi.detail = ""
    assert vram.query_detail(0) is None


def test_query_detail_returns_none_when_nvidia_smi_missing(monkeypatch):
    """没装 nvidia-smi：直接 None，连子进程都不起。"""
    stub = _SmiStub()
    monkeypatch.setattr(vram.shutil, "which", lambda _: None)
    monkeypatch.setattr(vram.subprocess, "run", stub)

    assert vram.query_detail(0) is None
    assert stub.calls == []


def test_query_detail_returns_none_on_timeout(smi):
    smi.exc = subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=vram._SMI_TIMEOUT_S)  # noqa: SLF001

    assert vram.query_detail(0) is None


def test_query_detail_returns_none_when_binary_vanishes(smi):
    """which 说有、真起进程时文件没了（FileNotFoundError）：同样吞掉返回 None。"""
    smi.exc = FileNotFoundError("nvidia-smi")

    assert vram.query_detail(0) is None


def test_smi_timeout_budget_stays_within_contract(smi):
    """契约：两次 nvidia-smi 的总超时 ≤ 8s → 单次 4s。"""
    vram.query_detail(0)

    assert vram._SMI_TIMEOUT_S <= 4.0  # noqa: SLF001


# --------------------------------------------------------------------------- query_processes
def test_query_processes_parses_processes_table(smi):
    """C / C+G 两种类型都认；GPU 汇总表的行不能被当成进程。"""
    procs = vram.query_processes(0)

    assert [p["pid"] for p in procs] == [2084, 5348, 11472, 20001, 30001]
    assert procs[0] == {
        "pid": 2084,
        "name": r"...in\git-credential-manager.exe",
        "short": "git-credential-manager.exe",
        "type": "C+G",
        "used_mib": None,
    }
    assert procs[1]["type"] == "C"
    assert procs[1]["name"] == r"...pData\Local\tela\bin\tela.exe"
    assert procs[1]["short"] == "tela.exe"


def test_query_processes_short_is_last_path_segment(smi):
    r"""完整路径（`C:\Windows\explorer.exe`）与省略前缀（`...\...`）都取最后一段。"""
    procs = vram.query_processes(0)

    assert procs[2]["name"] == r"C:\Windows\explorer.exe"
    assert procs[2]["short"] == "explorer.exe"


def test_query_processes_used_mib_only_from_mib_column(smi):
    """`1234MiB` → 1234；`N/A` → None（WDDM 下这一列基本都是 N/A）。"""
    procs = vram.query_processes(0)

    assert procs[3]["used_mib"] == 1234
    assert procs[0]["used_mib"] is None
    assert procs[1]["used_mib"] is None


def test_query_processes_keeps_insufficient_permissions_row(smi):
    """`[Insufficient Permissions]` 的进程名照原文留着，不去编名字、也不丢这一行。"""
    procs = vram.query_processes(0)

    row = procs[4]
    assert row["name"] == "[Insufficient Permissions]"
    assert row["short"] == "[Insufficient Permissions]"
    assert row["type"] == "C"
    assert row["used_mib"] is None


def test_query_processes_uses_bare_nvidia_smi_command(smi):
    """进程清单来自裸 `nvidia-smi -i <gpu>` 的 Processes 表，不是 query 接口。"""
    vram.query_processes(0)

    assert smi.calls[0] == ["nvidia-smi", "-i", "0"]


def test_query_processes_empty_table_is_empty_list(smi):
    """表里一条进程都没有 → []（「确实没进程」），跟 None（「读不到」）不是一回事。"""
    smi.table = _TABLE_EMPTY

    procs = vram.query_processes(0)

    assert procs == []
    assert procs is not None


def test_query_processes_returns_none_when_unavailable(smi):
    """非 0 退出 → None。"""
    smi.table_rc = 1

    assert vram.query_processes(0) is None


def test_query_processes_returns_none_when_nvidia_smi_missing(monkeypatch):
    monkeypatch.setattr(vram.shutil, "which", lambda _: None)

    assert vram.query_processes(0) is None


def test_query_processes_returns_none_on_timeout(smi):
    smi.exc = subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=vram._SMI_TIMEOUT_S)  # noqa: SLF001

    assert vram.query_processes(0) is None


# --------------------------------------------------------------------------- snapshot_all
def test_snapshot_all_reports_per_process_memory_true(smi):
    """有一条进程的 used_mib 有值 → per_process_memory=True。"""
    snap = vram.snapshot_all(0)

    assert snap["ok"] is True
    assert snap["gpu"] == 0
    assert snap["detail"]["name"] == "NVIDIA GeForce RTX 4080 SUPER"
    assert len(snap["processes"]) == 5
    assert snap["per_process_memory"] is True
    assert isinstance(snap["ts"], float)
    assert set(snap) == {"ok", "gpu", "detail", "processes", "per_process_memory", "ts"}


def test_snapshot_all_per_process_memory_false_when_all_na(smi):
    """全是 N/A（Windows WDDM 常态）→ per_process_memory=False，但进程清单照样给。"""
    smi.table = _TABLE_ALL_NA

    snap = vram.snapshot_all(0)

    assert snap["ok"] is True
    assert len(snap["processes"]) == 2
    assert snap["per_process_memory"] is False


def test_snapshot_all_detail_failure_keeps_processes(smi):
    """query-gpu 挂了只让 ok=False，进程清单照旧返回。"""
    smi.detail_rc = 1

    snap = vram.snapshot_all(0)

    assert snap["ok"] is False
    assert snap["detail"] is None
    assert len(snap["processes"]) == 5
    assert snap["per_process_memory"] is True


def test_snapshot_all_processes_failure_is_none_not_empty(smi):
    """裸 nvidia-smi 挂了 → processes=None（不是 []），per_process_memory=False。"""
    smi.table_rc = 1

    snap = vram.snapshot_all(0)

    assert snap["ok"] is True
    assert snap["processes"] is None
    assert snap["per_process_memory"] is False


def test_snapshot_all_never_raises(smi):
    """两次子进程都炸：照样返回一个完整 dict（调用方是 HTTP 处理函数，不能 500）。"""
    smi.exc = RuntimeError("boom")

    snap = vram.snapshot_all(0)

    assert snap["ok"] is False
    assert snap["detail"] is None
    assert snap["processes"] is None
    assert snap["per_process_memory"] is False
    assert isinstance(snap["ts"], float)
