"""本地大模型客户端：封装 Ollama 的对话与嵌入接口，配置全部来自 config.yaml。

设计红线：
- 地址/模型名/超时一律从 config.yaml 读取，代码不写死（f41 之外的配置硬约束）。
- llm.enabled=false 时所有调用直接返回 None，保证无 Ollama 环境也能跑通 MVP。
- 任何网络异常/超时都降级返回 None，由上层转人工，绝不把异常抛给业务接口。
- 本机地址调用显式禁用代理，避免环境变量里的 HTTP_PROXY 把 127.0.0.1 请求劫持成 502。
"""

import json  # 导入 JSON 编解码，用于构造 Ollama 请求体
import urllib.request  # 导入标准库 HTTP 客户端，避免引入额外依赖
import urllib.error  # 导入 HTTP 异常类型，用于降级处理

from app.config import load_config  # 导入配置加载函数


def _config():
    """读取 llm 配置段。
    入参：无。
    出参：dict，llm 配置。
    失败时：配置缺段返回空字典，由调用方按禁用处理。
    """
    return load_config().get("llm", {})  # 返回配置里的 llm 段，缺失则空字典


def is_enabled():
    """判断本地大模型是否已启用。
    入参：无。
    出参：bool，True 表示配置要求调用 Ollama。
    失败时：不会失败，配置缺失即视为未启用。
    """
    return bool(_config().get("enabled", False))  # 只有显式 true 才启用


def _opener(base_url):
    """按目标地址构造 HTTP opener：本机地址禁用代理，远程地址沿用环境代理。
    入参：base_url - Ollama 服务根地址字符串。
    出参：urllib.request.OpenerDirector。
    失败时：不会失败，纯构造。
    """
    local = ("127.0.0.1" in base_url) or ("localhost" in base_url)  # 判断是不是本机地址
    if local:  # 本机地址
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 清空代理，防止 502
    return urllib.request.build_opener()  # 远程地址使用系统默认代理


def _post(path, payload):
    """向 Ollama 发送一次 POST 请求并解析 JSON。
    入参：path - 接口路径（如 /api/chat）；payload - 请求体字典。
    出参：dict 响应 JSON；失败返回 None。
    失败时：超时/连接错误/非法 JSON 一律返回 None（降级转人工），不抛异常。
    """
    cfg = _config()  # 读取配置
    if not is_enabled():  # 未启用
        return None  # 直接返回 None，不发起网络请求
    base = cfg.get("base_url", "")  # 取 Ollama 地址，来自配置不写死
    timeout = float(cfg.get("timeout_seconds", 10))  # 取超时秒数
    data = json.dumps(payload).encode("utf-8")  # 序列化请求体
    req = urllib.request.Request(  # 构造请求
        base.rstrip("/") + path,  # 拼接完整 URL
        data=data,  # 请求体
        headers={"Content-Type": "application/json"},  # 声明 JSON
        method="POST",  # 指定方法
    )
    try:  # 捕获所有网络类异常
        with _opener(base).open(req, timeout=timeout) as resp:  # 发送请求
            return json.loads(resp.read().decode("utf-8"))  # 解析响应 JSON
    except Exception:  # 超时/拒绝/JSON 错误
        return None  # 降级：上层据此转人工


def chat(messages):
    """调用 Ollama 对话接口生成归因提示草稿。
    入参：messages - OpenAI 风格消息列表 [{"role","content"}]。
    出参：str 模型回复文本；不可用返回 None。
    失败时：未启用/超时/异常均返回 None，由调用方降级为规则提示并转人工。
    """
    cfg = _config()  # 读取配置
    body = {  # 构造对话请求体
        "model": cfg.get("chat_model", "qwen2.5:7b"),  # 模型名来自配置
        "messages": messages,  # 传入消息列表
        "stream": False,  # 关闭流式，简化解析
    }
    result = _post("/api/chat", body)  # 调用对话接口
    if not result:  # 调用失败
        return None  # 返回 None 触发上层降级
    content = result.get("message", {}).get("content", "")  # 取模型回复文本
    return content.strip() if content else None  # 去空白后返回


def embed(text):
    """调用 Ollama 嵌入接口把文本转成向量。
    入参：text - 待向量化文本。
    出参：list[float] 向量；不可用返回 None。
    失败时：新接口 /api/embed 失败会回退旧接口 /api/embeddings，仍失败返回 None。
    """
    cfg = _config()  # 读取配置
    model = cfg.get("embed_model", "nomic-embed-text")  # 嵌入模型名来自配置
    result = _post("/api/embed", {"model": model, "input": text})  # 先试新接口
    if result and "embeddings" in result:  # 新接口返回成功
        vectors = result["embeddings"]  # 取向量列表
        return vectors[0] if vectors else None  # 返回第一条向量
    result = _post("/api/embeddings", {"model": model, "prompt": text})  # 回退旧接口
    if result and "embedding" in result:  # 旧接口返回成功
        return result["embedding"]  # 返回向量
    return None  # 降级：由向量模块用本地确定性向量兜底
