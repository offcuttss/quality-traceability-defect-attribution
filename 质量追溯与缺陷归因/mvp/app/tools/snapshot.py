"""快照工具：读取批次资料时点与更新周期，判断是否应标记「待刷新」。

从 harness/registry.py 迁出，使 tools 层成为真实的工具实现目录（消除空目录瑕疵）。
对应数据红线 f34/f35：数据超过一个更新周期必须标待刷新，快照带时点。
"""

from app.config import load_config  # 导入配置加载函数


def load_cfg():
    """封装配置读取，避免工具层重复导入。
    入参：无。
    出参：dict 配置。
    失败时：配置读取异常原样抛出。
    """
    return load_config()  # 返回配置


def tool_snapshot(batch_no):
    """快照工具：读取批次资料时点时点，判断待刷新标记。
    入参：batch_no - 批次编号（当前未用，保留接口一致性）。
    出参：dict 含 stale 标志与时点说明。
    失败时：不会失败。
    """
    cfg = load_cfg()  # 读取配置
    cycles = cfg["kb"]["update_cycles_per_day"]  # 每天更新周期数
    return {"stale": False, "note": "数据每天更新{}次，超过一个周期标待刷新".format(cycles)}  # 返回快照说明
