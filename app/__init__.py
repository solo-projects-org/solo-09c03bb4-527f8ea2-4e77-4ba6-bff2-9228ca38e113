"""运单日档交接复用试算 Web 应用。

模块划分：
- ``app.csvio``：CSV 表头识别、逐行流式读取与校验；
- ``app.engine``：基准 + 变更推得状态、缺口检测、候选流水号打分与选优；
- ``app.server``：Flask 路由与页面。
"""

__all__ = ["csvio", "engine", "server"]
__version__ = "1.0.0"
