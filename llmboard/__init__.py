"""LLM 棋盘 —— 让任意 LLM 通过命令行 / HTTP API 读写围棋棋盘的本地工具。

模块:
- sgf      : SGF (Smart Game Format) 解析与序列化 (纯标准库)
- game     : 围棋规则引擎 + 棋局树 (分支/导航/现状)
- report   : 文本渲染 (矩阵 / 现状快照 / 棋谱树)
- server   : 本地 HTTP 服务: 多盘 Hub + 对局会话 + 研究沙盒 + JSON API
- cli      : 面向 LLM/agent 的命令行接口 (--game 指定多盘之一)

设计要点:
- SGF 文件是唯一事实源, 每次修改后自动落盘; 多盘 = 多文件, 互不干扰
- 节点结构参考 SabakiHQ/sgf: id / props / parent / children
- 纯标准库实现, 零依赖 (GUI 为单文件页面, 研究窗是内存沙盒)
"""

__version__ = "1.1.0"
__all__ = ["__version__"]
