"""截图翻译工具核心包。

模块划分与《截图翻译工具模块设计文档（v2.0 修订版）》一致：
主链路：access -> preprocess -> recognition -> quality_gate -> orchestrator -> presentation
横切：language_config / privacy / error_policy / session_cache
"""
__version__ = "2.0.0"