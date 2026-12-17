"""示例插件骨架（复制本文件夹并改名后使用；下划线前缀文件夹不会被加载）

契约：插件 = plugins/<名>/ 文件夹，index.py 为本体；顶层只放常量与 def；
启用判断与默认值合并全部写在 register 内；
自定义业务全局变量须加 <插件名>_ 前缀（D12）。
"""

NAME = "example"
VERSION = "1.0"
DEFAULT_CONFIG = {
    "enabled": False,
    "accounts": [],      # 空 = 全部账号
}


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("false", "0", "no", "off")


def _match(plugin_ctx) -> bool:
    accounts = plugin_ctx.plugin_config.get("accounts") or []
    return not accounts or plugin_ctx.account.username in accounts


def _banner(logger) -> None:
    """插件自述：版本与启用状态（register 内打印一次；宿主不打印不追踪——D10）"""
    logger.info(f"[{NAME}] v{VERSION} 已启用")


def register(user_cfg: dict, logger) -> dict:
    """宿主调用一次：合并默认值后自行判断是否启用；不启用返回 None"""
    cfg = {**DEFAULT_CONFIG, **(user_cfg or {})}
    if not _as_bool(cfg.get("enabled", False)):
        return None
    _banner(logger)
    return {
        "name": NAME,
        "priority": 100,
        "hooks": ("before_account", "after_account"),
    }


def handle(hook, plugin_ctx):
    """唯一固定入口：按 hook 分派"""
    if not _match(plugin_ctx):
        return
    if hook == "before_account":
        plugin_ctx.logger.info(f"[{NAME}] 账号 {plugin_ctx.account.username} 开始前")
    elif hook == "after_account":
        plugin_ctx.logger.info(f"[{NAME}] 账号 {plugin_ctx.account.username} 结束: {plugin_ctx.result.error_msg or 'OK'}")
