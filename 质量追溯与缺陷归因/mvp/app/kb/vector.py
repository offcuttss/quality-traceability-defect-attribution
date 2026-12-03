"""本地向量检索：从业务数据构建案例语料，Ollama embedding 不可用时用本地确定性向量兜底。

设计红线：
- 案例只来自授权业务数据，歧义记录（f33）不进样本。
- embedding 模型地址/名称来自 config.yaml，代码不写死。
- Ollama 不可用时自动降级为字符 bigram 哈希向量，检索能力始终可用，不因模型故障中断归因。
- 向量作为「相似案例事实引用」注入提示，只提示不认定根因（f40）。
"""

import math  # 导入数学库，用于向量归一化与余弦相似度
import re  # 导入正则库，用于中文文本切分

from app.config import load_config  # 导入配置加载函数
from app.db import connect  # 导入数据库连接函数
from app.llm import embed  # 导入 Ollama 嵌入客户端

# 模块级向量库缓存：语料不变时避免重复向量化
_STORE = None  # 缓存的向量条目列表


def _config():
    """读取向量检索配置段。
    入参：无。
    出参：dict，vector 配置（缺段时返回默认值）。
    失败时：不会失败，配置缺失用内置默认值。
    """
    return load_config().get("vector", {})  # 返回配置里的 vector 段


def _local_vector(text, dim):
    """本地确定性向量：字符 bigram 哈希分桶 + L2 归一化（Ollama 不可用时的兜底）。
    入参：text - 文本；dim - 向量维度。
    出参：list[float] 归一化向量。
    失败时：不会失败，空文本返回零向量。
    """
    vec = [0.0] * dim  # 初始化向量
    grams = re.findall(r"[\u4e00-\u9fa5]{2}|[a-z0-9]{2}", text.lower())  # 提取中文/字母数字二元组
    if not grams:  # 文本过短
        grams = [text.lower()]  # 整段作为一个 token
    for gram in grams:  # 遍历二元组
        h = 0  # 哈希累加器
        for ch in gram:  # 逐字符计算哈希
            h = (h * 131 + ord(ch)) % 1000003  # 多项式哈希取模
        vec[h % dim] += 1.0  # 落入对应维度桶
    norm = math.sqrt(sum(x * x for x in vec))  # 计算 L2 范数
    if norm == 0:  # 零向量
        return vec  # 直接返回
    return [x / norm for x in vec]  # 归一化后返回


def _cosine(a, b):
    """计算两个向量的余弦相似度。
    入参：a、b - 等长 float 列表。
    出参：float 相似度，范围 [-1,1]；维度不一致返回 0.0。
    失败时：不会失败，维度不匹配或零向量返回 0.0。
    """
    if len(a) != len(b) or not a:  # 维度不一致或空向量
        return 0.0  # 返回无相似度
    dot = sum(x * y for x, y in zip(a, b))  # 点积
    na = math.sqrt(sum(x * x for x in a))  # a 的范数
    nb = math.sqrt(sum(y * y for y in b))  # b 的范数
    if na == 0 or nb == 0:  # 零向量
        return 0.0  # 返回无相似度
    return dot / (na * nb)  # 返回余弦相似度


def build_corpus():
    """从授权业务数据构建案例语料（歧义记录不进样本）。
    入参：无，数据来自 config.yaml 指定的 SQLite。
    出参：list[dict]，每项含 id/text。
    失败时：数据库读取异常原样抛出，由调用方降级为空语料。
    """
    conn = connect()  # 连接数据库
    cases = []  # 案例列表
    # 案例 1：返工换批号后的追溯断链，来自 reworks 与 batches 的真实关联
    for row in conn.execute("SELECT * FROM reworks").fetchall():  # 遍历返工单
        cases.append({  # 构造断链案例文本
            "id": "rework:" + row["id"],  # 案例编号
            "text": "返工换批号 {} 由 {} 换号而来，原因：{}，涉及刀具 {}".format(
                row["new_batch_no"], row["original_batch_no"], row["reason"], row["tool_id"]),  # 业务事实文本
        })
    # 案例 2：检测量值与量具状态，只取非歧义记录（f33）
    for row in conn.execute("SELECT * FROM inspections WHERE ambiguous=0").fetchall():  # 只取干净记录
        cases.append({  # 构造检测案例文本
            "id": "inspection:" + row["id"],  # 案例编号
            "text": "检测记录 {} 批次 {} 量具 {} 结果 {} 单位 {} 公差版本 {} 校准状态 {}".format(
                row["id"], row["batch_no"], row["gauge_id"], row["value_text"],
                row["unit"], row["tolerance_version"], "有效" if row["gauge_calibrated"] else "过期"),  # 业务事实文本
        })
    conn.close()  # 关闭连接
    return cases  # 返回语料


def build_store():
    """构建（或重建）向量库：优先 Ollama embedding，失败用本地向量。
    入参：无。
    出参：list[dict]，每项含 id/text/vector。
    失败时：语料为空返回空列表；embedding 失败自动本地兜底，不抛异常。
    """
    global _STORE  # 使用模块级缓存
    if _STORE is not None:  # 已构建
        return _STORE  # 直接返回缓存
    dim = int(_config().get("dim", 64))  # 向量维度来自配置
    store = []  # 向量库
    for case in build_corpus():  # 遍历语料
        vec = embed(case["text"])  # 尝试 Ollama 嵌入
        if not vec:  # 模型不可用
            vec = _local_vector(case["text"], dim)  # 本地确定性向量兜底
        store.append({"id": case["id"], "text": case["text"], "vector": vec})  # 加入向量库
    _STORE = store  # 写入缓存
    return store  # 返回向量库


def search(query_text, top_k=None):
    """按语义相似度检索相似案例，作为归因提示的事实引用。
    入参：query_text - 查询文本；top_k - 返回条数，None 时取配置值。
    出参：list[dict]，每项含 id/text/score，按相似度降序。
    失败时：语料为空返回空列表，不抛异常。
    """
    store = build_store()  # 获取向量库
    if not store:  # 空库
        return []  # 返回空结果
    if top_k is None:  # 未指定条数
        top_k = int(_config().get("top_k", 3))  # 从配置读取
    dim = int(_config().get("dim", 64))  # 向量维度
    qvec = embed(query_text)  # 查询文本尝试 Ollama 嵌入
    if not qvec:  # 模型不可用
        qvec = _local_vector(query_text, dim)  # 本地向量兜底
    scored = []  # 打分结果
    for item in store:  # 遍历向量库
        scored.append({  # 计算相似度
            "id": item["id"],  # 案例编号
            "text": item["text"],  # 案例文本
            "score": round(_cosine(qvec, item["vector"]), 4),  # 余弦相似度
        })
    scored.sort(key=lambda x: x["score"], reverse=True)  # 按相似度降序
    return scored[:top_k]  # 返回前 top_k 条


def reset_store():
    """清空向量库缓存，用于测试数据变更后重建。
    入参：无。
    出参：None。
    失败时：不会失败。
    """
    global _STORE  # 使用模块级缓存
    _STORE = None  # 置空触发下次重建
