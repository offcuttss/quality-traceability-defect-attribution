"""工具层：Harness 可调用的独立工具实现目录。

- snapshot.py：快照/待刷新判断工具（从 registry 迁出，消除空目录）。
- 其余追溯/归因工具在 harness/registry.py 注册，保持编排层入口统一。
"""
