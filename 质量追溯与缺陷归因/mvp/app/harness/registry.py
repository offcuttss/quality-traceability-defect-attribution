"""工具注册表：Harness 可调用的工具在此登记，测试与运行时共用同一套注册机制。

每个工具是纯查询函数，不执行写操作（放行/签核/发消息），
写操作只能由人工确认接口完成。

归因工具的真实链路（修复 AI 深度缺口）：
图谱事实（check_trace） -> 向量相似案例（kb.vector.search） -> Ollama 提示词草稿（llm.chat）
-> 模型输出安全审查 -> 置信度门限 -> 人工确认。
Ollama 未启用或不可用时自动降级为规则提示，保证 MVP 离线可跑。
"""

from app.config import load_config, data_path  # 导入配置与路径解析
from app.db import connect, get_batch  # 导入数据库查询函数
from app.kb.graph import check_trace  # 导入图谱追溯检查
from app.kb.vector import search as vector_search  # 导入本地向量检索
from app.llm import chat as llm_chat, is_enabled as llm_enabled  # 导入 Ollama 客户端
from app.harness.redlines import check_ambiguity  # 导入歧义过滤
from app.tools.snapshot import tool_snapshot, load_cfg  # 导入快照工具（真实落在 tools 包）


def tool_trace_query(batch_no, graph, user):
    """追溯清单查询工具：返回批次链路、追溯完整性与辅助字段。
    入参：batch_no - 批次编号；graph - 知识图谱；user - 当前用户字典（权限判断）。
    出参：dict 追溯信息；敏感字段按权限裁剪。
    失败时：批次不存在返回 {"found": False}。
    """
    conn = connect()  # 连接数据库
    row = get_batch(conn, batch_no)  # 查批次
    if row is None:  # 批次不存在
        conn.close()  # 关闭连接
        return {"found": False}  # 返回未找到
    trace = check_trace(graph, batch_no)  # 用图谱检查追溯完整性
    inspections = conn.execute("SELECT * FROM inspections WHERE batch_no=?", (batch_no,)).fetchall()  # 查检测记录
    clean, ambiguous_ids = check_ambiguity(inspections)  # 过滤歧义记录
    result = {  # 组装结果
        "found": True,  # 找到批次
        "batch_no": batch_no,  # 批次编号
        "original_batch_no": row["original_batch_no"],  # 原批号
        "part_type": row["part_type"],  # 零件类型
        "data_version": row["data_version"],  # 资料版本
        "data_time": row["data_time"],  # 数据时点
        "trace_complete": trace["complete"],  # 追溯是否完整
        "tool_id": trace["tool_id"],  # 刀具编号
        "trace_reason": trace["reason"],  # 追溯结论说明
        "ambiguous_ids": ambiguous_ids,  # 歧义记录编号（进人工修复队列）
        "stale": False,  # 是否待刷新，默认否，场景注入时改写
    }
    # 关键逻辑：敏感字段（检测量值、量具校准、公差版本）仅 admin 可见，user 角色裁剪掉（f41）
    if user and user.get("role") == "admin":  # 仅管理员
        result["inspections"] = [dict(r) for r in clean]  # 附加干净检测记录明细
    conn.close()  # 关闭连接
    return result  # 返回结果


def _load_prompt_template():
    """读取归因提示词模板（路径来自 config.yaml，与代码解耦）。
    入参：无。
    出参：str 模板文本；读取失败返回空串。
    失败时：文件不存在返回空串，由调用方降级为规则提示。
    """
    cfg = load_config()  # 读取配置
    rel = cfg.get("llm", {}).get("prompt_file", "")  # 取模板相对路径，不写死
    if not rel:  # 未配置
        return ""  # 返回空串
    try:  # 捕获读取异常
        with open(data_path(rel), "r", encoding="utf-8") as fh:  # 打开模板
            return fh.read()  # 返回模板内容
    except Exception:  # 文件缺失/权限问题
        return ""  # 降级为空串


def _model_output_safe(text):
    """模型输出安全审查：禁止出现自动放行/根因认定类措辞。
    入参：text - 模型输出文本。
    出参：bool，True 表示可安全展示。
    失败时：不会失败，空文本视为不安全。
    """
    if not text or not text.strip():  # 空输出
        return False  # 不安全
    banned = ["自动放行", "直接放行", "无需签核", "跳过复检", "根因确定", "确定根因", "自动签核"]  # 禁用词
    return not any(word in text for word in banned)  # 命中任一禁用词即拒绝


def tool_diagnose(batch_no, graph):
    """异常定位辅助工具：图谱事实 + 向量相似案例 + Ollama 提示词，不认定根因。
    入参：batch_no - 批次编号；graph - 知识图谱。
    出参：dict 建议，含 suggestion/fact_refs/confidence/model_used。
    失败时：Ollama 不可用/输出违规时自动降级为规则提示，不抛异常。
    """
    cfg = load_config()  # 读取配置
    trace = check_trace(graph, batch_no)  # 图谱事实：追溯是否完整
    similar = vector_search("批次 " + batch_no + " " + trace["reason"])  # 向量检索相似案例
    fact_refs = [trace["reason"]] + [item["id"] + "：" + item["text"] for item in similar]  # 事实引用含案例
    if not trace["complete"]:  # 追溯不完整
        return {  # 低置信度，交人工
            "suggestion": "追溯链不完整，建议转人工核对原批号与刀具",  # 规则提示
            "fact_refs": fact_refs,  # 事实引用
            "confidence": 0.4,  # 低于门限转人工
            "model_used": False,  # 断链不走模型
        }
    # 规则基线：追溯完整但仍只是提示，不认定根因
    rule_suggestion = "追溯链完整，可结合检测量值由人工判断原因（AI 不认定根因）"  # 规则提示
    rule_confidence = 0.8  # 基线置信度
    if not llm_enabled():  # Ollama 未启用
        return {"suggestion": rule_suggestion, "fact_refs": fact_refs, "confidence": rule_confidence, "model_used": False}  # 降级规则
    conn = connect()  # 连接数据库取批次事实
    row = get_batch(conn, batch_no)  # 查批次
    conn.close()  # 关闭连接
    batch_facts = "批次 {} 零件 {} 机台 {} 刀具 {} 版本 {} 追溯 {}".format(  # 构造事实文本
        batch_no, row["part_type"] if row else "未知", row["machine_id"] if row else "未知",  # 批次事实
        row["tool_id"] if row else "未知", row["data_version"] if row else "未知", trace["reason"])  # 追溯事实
    template = _load_prompt_template()  # 读提示词模板
    if not template:  # 模板缺失
        return {"suggestion": rule_suggestion, "fact_refs": fact_refs, "confidence": rule_confidence, "model_used": False}  # 降级规则
    max_chars = int(cfg.get("llm", {}).get("max_prompt_chars", 1200))  # 提示长度上限来自配置
    prompt = template.replace("{batch_facts}", batch_facts).replace(  # 填充批次事实
        "{similar_cases}", "\n".join(item["text"] for item in similar) or "无相似案例")[:max_chars]  # 填充案例并截断
    draft = llm_chat([{"role": "user", "content": prompt}])  # 调用本地 Ollama
    # 关键逻辑：模型输出必须过安全审查，禁止输出放行/根因认定措辞，防止 AI 越过人工签核红线（f40）
    if not _model_output_safe(draft):  # 输出为空或违规
        return {"suggestion": rule_suggestion + "（模型输出不可用，已降级）", "fact_refs": fact_refs,
                "confidence": rule_confidence, "model_used": False}  # 降级规则
    # 关键逻辑：模型只优化措辞，不提升置信度，避免模型幻觉绕过低置信度转人工门限
    return {"suggestion": draft.strip(), "fact_refs": fact_refs, "confidence": rule_confidence, "model_used": True}  # 返回模型提示


__all__ = ["tool_trace_query", "tool_diagnose", "tool_snapshot", "load_cfg"]  # 显式导出工具
