#!/usr/bin/env python3
"""
雨云签到工具 - 单文件整合版

功能:
1. 多账号自动签到
2. 服务器自动续费
3. Cap 人机验证处理
4. 详细日志与报告
5. 代理支持（账号级三态覆盖全局：独立代理/强制直连/跟随全局；全局固定链接或节点池轮换）

配置（仅需一个环境变量 RAINYUN_CONFIG，JSON 对象）:
    {"accounts": [["账号", "密码", "自动续费(true/false)", "API Key", "续费黑名单", "代理(可选)"], ...]}
    - 第 6 位代理字段：""=跟随全局 / "off"=强制直连 / "http://ip:port"=账号独立代理
    - 其他可选字段见 Config.DEFAULT_CONFIG

文件结构（按职责三族组织；调用纪律：流程 → 功能 → 环境/数据载体，禁止反向依赖）:
    数据载体: 字段容器（AccountResult / BrowserProfile / RuntimeContext 为 dataclass，
              Account 为普通类，仅做字段归一化；AccountResult.is_success 为单行判定）
    环境族:   日志 / 配置 / 账号 / 代理池 / 浏览器 / 运行上下文的装配
    功能族:   Cap 人机验证 / 开放 API / 续费业务 / 页面观察 / 报告通知
    流程族:   do_login / do_sign_in / _do_sign_in_once / query_points /
              execute_auto_renew / sign_in_rainyun / main
"""
import atexit
import base64
import hashlib
import importlib.util
import json
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from urllib.parse import unquote, urlsplit
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import List, Dict, Tuple, Optional, Callable
from dataclasses import dataclass

# 第三方库导入
try:
    import requests
    from selenium import webdriver
    from selenium.common import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.wait import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
except ImportError as e:
    print(f"❌ 缺少依赖库: {e}")
    print("【Python 依赖】青龙「依赖管理 → Python3」安装：")
    print("  requests selenium")
    print("【系统依赖】青龙「依赖管理 → Linux」安装：")
    print("  chromium chromium-driver xvfb")
    print("提示：chromium 与 chromium-driver 版本必须一致，可用 --version 核对")
    sys.exit(1)

# 雨云站点与页面常量（页面改版时优先检查这里）
URL_LOGIN = "https://app.rainyun.com/auth/login"
URL_EARN = "https://app.rainyun.com/account/reward/earn"
# 签到奖励档位（daily_reward 配置）：按钮文案关键词（去空格后包含匹配）与日志显示名
SIGNIN_REWARD_KEYWORDS = {
    "points": ("500积分",),              # 500 积分
    "lottery": ("抽奖券", "抽奖"),        # 抽奖券 ×1
}
SIGNIN_REWARD_LABELS = {
    "points": "500 积分",
    "lottery": "抽奖券",
}

# 签到入口 badge 文案关键词组（classify_checkin_button 消费）
DONE_KEYWORDS = ("已完成", "已签到", "已领取", "已领取奖励", "今日已领取")
BLOCKED_KEYWORDS = ("需绑定", "去绑定", "请绑定", "未绑定", "需实名", "去实名", "未实名")
CLAIM_KEYWORDS = ("去签到", "签到", "领取", "立即领取", "去领取")

# 全局日志配置
logger = logging.getLogger(__name__)


# ------------------------------
# 数据载体模块（零业务逻辑，被所有族引用）
# ------------------------------

class Account:
    """账号数据类"""

    def __init__(self, username: str, password: str, auto_renew: bool = False, api_key: str = "", renew_blacklist: set = None, proxy: str = ""):
        self.username = username
        self.password = password
        self.auto_renew = auto_renew
        self.api_key = api_key
        self.renew_blacklist = renew_blacklist or set()
        # 账号级代理（三态）：""=跟随全局 / "off"=强制直连 / 代理串=账号独立代理
        self.proxy = proxy

    def __repr__(self):
        return f"Account(username={self.username}, auto_renew={self.auto_renew}, has_api_key={bool(self.api_key)}, has_proxy={bool(self.proxy)})"


@dataclass
class AccountResult:
    """单个账号执行结果"""
    username: str
    login_success: bool = False
    sign_in_success: bool = False
    points_before: int = 0
    points_after: int = 0
    points_earned: int = 0
    auto_renew_enabled: bool = False
    renew_summary: str = ""
    withdraw_enabled: bool = False
    withdraw_summary: str = ""
    error_msg: str = ""
    # 今日在进入流程前就已处于已签到状态（或验证阶段读到「今日已签到」），
    # 用于在通知里区分「本次新领取」与「今日已签到」，避免重复计为新收益
    already_done: bool = False
    # 该账号本次实际使用的代理出口：代理串 / 直连（附原因）；供汇总报告展示
    proxy_used: str = ""
    # 账号级重跑：失败是否值得再跑一轮（需绑定/实名、服务端拒绝、IP 限制为 False）
    retryable: bool = True
    # 已重跑轮数（0 = 首轮即完成）
    retry_count: int = 0

    def is_success(self) -> bool:
        """是否成功"""
        return self.login_success and self.sign_in_success


@dataclass
class BrowserProfile:
    """浏览器装配档案（环境族产出，init_selenium 消费）

    字段为空表示该维度不启用（如 proxy 为空即直连），消费方按字段取值装配。
    """
    window_size: str              # "宽,高"
    proxy: str = ""               # 代理出口（空 = 直连）；init_selenium 与 API 客户端按此装配


@dataclass
class RuntimeContext:
    """运行时上下文（环境族装配，功能族只读消费）"""
    driver: webdriver.Chrome
    wait: WebDriverWait
    config: dict


@dataclass
class PluginContext:
    """数据载体 · 插件上下文：由 PluginManager 每次调用入口前注入当前插件配置"""
    account: Optional[Account] = None
    config: Optional[dict] = None
    plugin_config: Optional[dict] = None
    result: Optional[AccountResult] = None
    results: Optional[List[AccountResult]] = None
    logger: logging.Logger = logger


@dataclass
class PluginEntry:
    """数据载体 · 登记表中的一条：某插件在某钩子上的挂载入口"""
    name: str
    priority: int
    config: dict
    func: Callable


# ------------------------------
# 环境族（装配一次 · 失败即中断 · 随 ctx 注入）
# ------------------------------

def init_logger():
    """环境族 · 日志环境"""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)]
    )
    config_log = (
        f"{('=' * 80)}\n"
        "\n  脚本声明信息\n"
        f"{('  '+'-' * 40)}\n"
        '  本项目仅作为学习参考，禁止商业用途、代挂代练或盈利性分发。\n'
        '  使用本脚本产生的一切后果由使用者自行承担，作者不对账号封禁、数据丢失、积分或资产损失负责。\n'
        '  脚本不收集、不上传、不存储任何账号、密码与 API Key，配置仅存于本地环境变量。\n'
        '  请勿用于违反雨云服务条款或所在地法律法规的用途；\n'
        '  因站点改版、接口变更、人机验证升级导致的失效，作者不承诺维护。\n'
        '  运行本脚本即视为已阅读并同意上述条款。\n'
        f"{('  '+'-' * 40)}\n"
    )
    logger.info(config_log)


class Config:
    """环境族 · 配置环境：解析 RAINYUN_CONFIG 环境变量并归一化"""

    # 默认配置
    DEFAULT_CONFIG = {
        # 账号配置（必填）：[["账号", "密码", "自动续费", "API Key", "续费黑名单"], ...]
        # 详见 parse_accounts()
        "accounts": [],

        # 基础配置
        "timeout": 20,
        "max_delay": 5,
        "cookie_cache": True,         # Cookie 缓存免密登录（只省登录与登录 Cap；失效自动回退密码登录）

        # API配置
        "api_base_url": "https://api.v2.rainyun.com",
        "api_request_timeout": 10,
        "api_max_retries": 3,
        "api_retry_delay": 2,

        # 续费配置（全局默认值）
        "renew_days": 7,
        "renew_threshold_days": 3,
        "min_points_reserve": 5000,
        "renew_channel": "api",              # 续费通道：api=开放 API / browser=已登录页面（后者待实现）

        # 提现配置（全局默认值；默认关闭，资金操作需显式开启）
        "withdraw_enabled": False,           # 提现总开关
        "withdraw_points": 60000,            # 每次提现积分
        "withdraw_min_points": 60000,        # 当前积分达到该值才提现
        "withdraw_target": "alipay",         # 提现渠道（alipay / wechat ...）

        # 其他配置
        "points_to_cny_rate": 2000,  # 积分与RMB转换汇率
        "signin_getpoints_by_api": True,  # 签到时是否启动api获取积分余额（需配置），开启后关闭界面识别获取

        # 签到流程重试次数（不含首次），仅在「无法确认领取结果」时重试，
        # 需绑定/实名、网络受限这类确定失败不重试
        "signin_max_retries": 1,
        # 账号级重跑：全部账号跑完后，对可重试的失败账号再跑几轮（0 = 关闭）
        "account_retry_rounds": 0,
        "account_retry_wait": 60,
        # 签到奖励档位：points = 500 积分（默认），lottery = 抽奖券
        "daily_reward": "points",

        # 代理配置（全局默认值；账号可用第 6 位字段覆盖，见 parse_accounts）
        "proxy_enabled": False,              # 全局代理总开关
        "proxy_url": "",                     # 固定代理链接，非空时优先、忽略节点池
        "proxy_pool": [],                    # 节点池静态列表（JSON 数组，元素为代理串）
        "proxy_pool_api": "",                # "" / http(s)提取接口 / 本地 JSON 数组文件路径（热更新）
        "proxy_pick_strategy": "exclusive",  # 节点池取用策略：exclusive / cache / random
        "proxy_pick_max_tries": 5,           # 单次取用最多尝试节点数（防全坏池死循环）
        # 探针超时必须大于响应上限，否则慢节点会先被超时打断，
        # 响应上限永远判不到（3~5s 区间失效）
        "proxy_validate_timeout": 8,         # 代理可用性探针超时
        "proxy_max_response_time": 5,        # 探针响应上限，超过视为不可用
        "proxy_retry_per_account": 2,        # 单账号因代理失效换节点重试次数（仅连接类失败）

        # 插件配置（节名 = 插件文件名去 .py）；空对象 = 不加载任何插件
        "plugins": {},
    }

    @staticmethod
    def _as_bool(value) -> bool:
        """布尔归一化：兼容 true/false、1/0、yes/no、on/off 等写法"""
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() not in ("false", "0", "no", "off")

    @staticmethod
    def _mask_proxy(proxy) -> str:
        """代理串脱敏：隐去 user:pass，仅保留协议与 host:port"""
        text = str(proxy or "").strip()
        if not text:
            return "（空）"
        if "@" not in text:
            return text
        scheme, _, rest = text.rpartition("://")
        host = rest.rpartition("@")[2]
        return f"{scheme}://***@{host}" if scheme else f"***@{host}"

    def __init__(self):
        self.config = self._load_config()

    def _load_config(self) -> dict:
        """从环境变量加载配置（解析 + 归一化）"""
        config_str = os.getenv("RAINYUN_CONFIG", "{}")
        try:
            user_config = json.loads(config_str)
            # 合并用户配置和默认配置
            merged_config = self.DEFAULT_CONFIG.copy()
            merged_config.update(user_config)
            # 布尔归一化：下游只消费 bool，不再回调 Config 解释字段
            merged_config["signin_getpoints_by_api"] = self._as_bool(merged_config["signin_getpoints_by_api"])
            merged_config["proxy_enabled"] = self._as_bool(merged_config["proxy_enabled"])
            merged_config["cookie_cache"] = self._as_bool(merged_config.get("cookie_cache", True))
            # 签到奖励档位校验：仅认 points / lottery，其他值告警并按默认 points
            daily_reward = str(merged_config.get("daily_reward", "points") or "").strip().lower()
            if daily_reward not in SIGNIN_REWARD_KEYWORDS:
                if daily_reward:
                    logger.warning(f"⚠️  daily_reward 配置无效（{merged_config.get('daily_reward')!r}），按默认 500 积分处理")
                daily_reward = "points"
            merged_config["daily_reward"] = daily_reward
            # 提现配置归一化：开关布尔化，积分数必须为正整数，渠道去空白转小写
            merged_config["withdraw_enabled"] = self._as_bool(merged_config.get("withdraw_enabled", False))
            for key in ("withdraw_points", "withdraw_min_points"):
                try:
                    val = int(merged_config.get(key))
                    if val <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    logger.warning(f"⚠️  {key} 配置无效（{merged_config.get(key)!r}），按默认值 {self.DEFAULT_CONFIG[key]} 处理")
                    val = self.DEFAULT_CONFIG[key]
                merged_config[key] = val
            withdraw_target = str(merged_config.get("withdraw_target", "alipay") or "").strip().lower()
            merged_config["withdraw_target"] = withdraw_target or "alipay"
            # 账号级重跑：轮数、轮间等待必须为非负整数
            for key in ("account_retry_rounds", "account_retry_wait"):
                try:
                    val = int(merged_config.get(key))
                    if val < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    logger.warning(f"⚠️  {key} 配置无效（{merged_config.get(key)!r}），按默认值 {self.DEFAULT_CONFIG[key]} 处理")
                    val = self.DEFAULT_CONFIG[key]
                merged_config[key] = val

            # 代理状态行（开关与供给来源一目了然；代理串含账号密码，需脱敏）
            if merged_config["proxy_enabled"]:
                fixed_proxy = str(merged_config.get("proxy_url") or "").strip()
                if fixed_proxy:
                    proxy_desc = f"固定代理 {self._mask_proxy(fixed_proxy)}"
                else:
                    sources = f"静态池 {len(merged_config.get('proxy_pool') or [])} 节点"
                    pool_api = str(merged_config.get("proxy_pool_api") or "").strip()
                    if pool_api:
                        sources += " + " + ("提取接口" if pool_api.lower().startswith(("http://", "https://")) else "本地文件")
                    proxy_desc = f"节点池轮换（{sources}，策略 {merged_config['proxy_pick_strategy']}）"
                proxy_detail = (
                    f"       探针超时: {merged_config['proxy_validate_timeout']}秒"
                    f" / 响应上限: {merged_config['proxy_max_response_time']}秒\n"
                    f"       单次最多尝试: {merged_config['proxy_pick_max_tries']} 个节点"
                    f" / 失效重试: {merged_config['proxy_retry_per_account']} 次\n"
                )
                proxy_line = f"       总开关: ✅ {proxy_desc}\n{proxy_detail}"
            else:
                proxy_line = (
                    "       总开关: ⏭️  关闭（以下参数不生效）\n"
                    f"       探针超时: {merged_config['proxy_validate_timeout']}秒"
                    f" / 响应上限: {merged_config['proxy_max_response_time']}秒\n"
                )

            if merged_config["account_retry_rounds"] > 0:
                account_retry_desc = f"{merged_config['account_retry_rounds']} 轮（轮间等待 {merged_config['account_retry_wait']} 秒）"
            else:
                account_retry_desc = "关闭"

            config_log = (
                f"{('=' * 80)}\n"
                "\n  ✅ 配置加载成功\n"
                "  ⚙️  基础\n"
                f"       页面超时: {merged_config['timeout']}秒\n"
                f"       最大延时: {merged_config['max_delay']}分钟\n"
                f"       Cookie 缓存: {'开启（免密登录，失效自动回退）' if merged_config['cookie_cache'] else '关闭'}\n"
                "  ⚙️  积分\n"
                f"       积分检测: {'API请求' if merged_config['signin_getpoints_by_api'] else '本地识别'}\n"
                f"       积分汇率: {merged_config['points_to_cny_rate']} 积分 = 1 元\n"
                "  ⚙️  签到\n"
                f"       签到重试: {merged_config['signin_max_retries']} 次（仅结果不确定时）\n"
                f"       账号重跑: {account_retry_desc}\n"
                f"       奖励档位: {SIGNIN_REWARD_LABELS[merged_config['daily_reward']]}\n"
                "  ⚙️  续费\n"
                f"       续费通道: {merged_config['renew_channel']}\n"
                f"       续费天数: {merged_config['renew_days']}天\n"
                f"       续费阈值: 剩余{merged_config['renew_threshold_days']}天时触发\n"
                f"       保留积分: {merged_config['min_points_reserve']} 分\n"
                "  ⚙️  提现\n"
                + (
                    f"       总开关: ✅ 开启\n"
                    f"       提现积分: {merged_config['withdraw_points']} 分\n"
                    f"       触发门槛: 积分达到 {merged_config['withdraw_min_points']} 分才提现\n"
                    f"       提现渠道: {merged_config['withdraw_target']}\n"
                    if merged_config["withdraw_enabled"] else
                    "       总开关: ⏭️  关闭（以下参数不生效）\n"
                    f"       提现积分: {merged_config['withdraw_points']} 分\n"
                    f"       触发门槛: {merged_config['withdraw_min_points']} 分\n"
                    f"       提现渠道: {merged_config['withdraw_target']}\n"
                )
                + "  ⚙️  代理\n"
                f"{proxy_line}"
                "  ⚙️  API\n"
                f"       接口地址: {merged_config['api_base_url']}\n"
                f"       请求超时: {merged_config['api_request_timeout']}秒\n"
                f"       最大重试: {merged_config['api_max_retries']} 次（间隔 {merged_config['api_retry_delay']}秒）\n"
            )
            logger.info(config_log)

            return merged_config
        except json.JSONDecodeError as e:
            logger.error(f"❌ RAINYUN_CONFIG 格式错误: {e}")
            logger.warning("⚠️  使用默认配置")
            return self.DEFAULT_CONFIG.copy()


def parse_accounts(config: dict) -> List[Account]:
    """环境族 · 账号环境：解析 RAINYUN_CONFIG 的 accounts 字段

    支持格式:
    1. [["账号1", "密码1", "true", "api_key1"], ["账号2", "密码2", "false", "api_key2"]]
    2. [["账号1", "密码1", "true"], ["账号2", "密码2"]]  # 不带API Key
    3. [["账号1", "密码1"], ["账号2", "密码2"]]  # 使用全局配置
    4. [["账号1", "密码1", "true", "api_key1", "黑名单", "代理"], ...]  # 第6位代理（可选）

    第 6 位代理字段（三态）: ""=跟随全局 / "off"=强制直连 / "http://ip:port"=账号独立代理

    Returns:
        账号对象列表
    """

    accounts_raw = config.get("accounts")

    # 兼容字符串形式（直接粘贴旧格式数组）
    if isinstance(accounts_raw, str):
        accounts_raw = accounts_raw.replace("'", '"')

    if not accounts_raw:
        config_log = (
            f"{('=' * 80)}\n"
            "\n  ❌ 未配置账号（RAINYUN_CONFIG 的 accounts 字段）！\n"
            f"{('  '+'-' * 40)}\n"
            "  格式示例:\n"
            '    {"accounts": [["账号1","密码1","true","api_key1"],["账号2","密码2","false"]]}\n'
            "  说明:\n"
            "    - 第3个参数：是否启用自动续费（true/false）\n"
            "    - 第4个参数：API Key（可选，如果不续费可以不填）\n"
            "    - 第6个参数：代理（可选，空=跟随全局 / off=强制直连 / 代理串=账号独立代理）\n"
        )
        logger.info(config_log)
        sys.exit(1)

    try:
        # 字符串形式时解析为列表
        if isinstance(accounts_raw, str):
            accounts_raw = json.loads(accounts_raw)

        if not isinstance(accounts_raw, list):
            raise ValueError("配置格式错误：必须是列表类型")

        accounts = []
        for idx, item in enumerate(accounts_raw, 1):
            if not isinstance(item, list):
                raise ValueError(f"第 {idx} 个账号格式错误：必须是列表")

            if len(item) < 2:
                raise ValueError(f"第 {idx} 个账号格式错误：至少需要[账号, 密码]")

            username = item[0].strip()
            password = item[1].strip()

            if not username or not password:
                raise ValueError(f"第 {idx} 个账号的用户名或密码为空")

            # 解析自动续费开关（可选，默认false）
            auto_renew = False
            if len(item) >= 3:
                auto_renew_str = str(item[2]).strip().lower()
                auto_renew = auto_renew_str in ["true", "1", "yes", "on"]

            # 解析API Key（可选，默认空字符串）
            api_key = ""
            if len(item) >= 4:
                api_key = item[3].strip()

            # 解析续费黑名单（可选，默认空集合；格式如 "9768|5432"，用 | 分隔多个服务器ID）
            renew_blacklist = set()
            if len(item) >= 5:
                blacklist_str = str(item[4]).strip()
                if blacklist_str:
                    renew_blacklist = set(s.strip() for s in blacklist_str.split("|") if s.strip())

            # 解析代理字段（可选，默认空 = 跟随全局；"off"=强制直连；其他按代理串解释）
            proxy = ""
            if len(item) >= 6:
                proxy = str(item[5]).strip()

            accounts.append(Account(username, password, auto_renew, api_key, renew_blacklist, proxy))

        account_detail = ""  # 存储所有账号的信息块
        # 单循环遍历账号，用多行字符串拼接单个账号信息（和config_log同款写法）
        for idx, acc in enumerate(accounts, 1):
            # 单个账号的信息：多行字符串格式（好看、直观）
            if acc.proxy:
                proxy_desc = "🚫 强制直连" if acc.proxy.lower() == "off" else f"✅ {acc.proxy}"
            else:
                proxy_desc = "⚪ 跟随全局"
            single_account_log = (
                f"  账号 {idx}: {acc.username}\n"
                f"  自动续费状态: {'✅ 开启' if acc.auto_renew else '⏭️  关闭'}\n"
                f"  API Key: {'✅ 已配置' if acc.api_key else '⚪ 未配置'}\n"
                f"  续费黑名单: {'✅ ' + ' | '.join(sorted(acc.renew_blacklist)) if acc.renew_blacklist else '⚪ 无'}\n"
                f"  代理: {proxy_desc}"
            )

            # 拼接当前账号信息，每个账号前加分隔线
            account_detail += "\n" + "-" * 40 + "\n"
            account_detail += single_account_log

        # 完整账号日志：多行字符串格式（和config_log完全统一）
        account_log = (
            f"{('=' * 80)}\n"
            f"\n  ✅ 成功解析 {len(accounts)} 个账号"
            f"{account_detail}\n"
        )

        # 一次性输出（和config_log的输出方式一致）
        logger.info(account_log)
        return accounts

    except json.JSONDecodeError as e:
        logger.error(f"❌ 账号配置格式解析失败: {e}")
        logger.error("请检查 accounts 字段格式是否为合法 JSON（注意引号和逗号）")
        sys.exit(1)
    except ValueError as e:
        logger.error(f"❌ 账号配置错误: {e}")
        sys.exit(1)


# ===== 环境族 · 插件环境 =====

PLUGIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")
PLUGIN_HOOKS = ("before_all", "after_all", "before_account", "after_account")


class _InfoBuffer:
    """日志缓冲：INFO 收进列表（供宿主合并输出），warning/error 等仍即时打印"""

    def __init__(self, lines: List[str]):
        self._lines = lines

    def info(self, msg, *args, **kwargs):
        self._lines.append(str(msg) % args if args else str(msg))

    def __getattr__(self, name):
        return getattr(logger, name)


class PluginManager:
    """环境族 · 插件环境：启动时按配置节门禁加载插件并登记「钩子 → 入口」，运行时按表分发"""

    def __init__(self, config: dict):
        self.config = config
        self.registry: Dict[str, List[PluginEntry]] = {h: [] for h in PLUGIN_HOOKS}
        self.plugins: List[Tuple[str, str]] = []   # (插件名, 状态描述)，供环境摘要展示
        self._notes: List[str] = []                # 插件 register 自行打印的内容
        self._buf = _InfoBuffer(self._notes)
        self._scan()

    def _scan(self):
        # D3：仅缺失或 null 视为空对象；其他非 dict 一律 warning（含 [] / ""）
        raw_cfg = self.config.get("plugins")
        user_cfg = {} if raw_cfg is None else raw_cfg
        if not isinstance(user_cfg, dict):
            logger.warning("⚠️  plugins 配置不是对象，已忽略")
            user_cfg = {}
        if not os.path.isdir(PLUGIN_DIR):
            return

        # 插件 = plugins/<名>/ 文件夹（名 = 配置节名）；_ / . 前缀文件夹与散置 .py 文件均不扫描
        for fname in sorted(os.listdir(PLUGIN_DIR)):
            fpath = os.path.join(PLUGIN_DIR, fname)
            if not os.path.isdir(fpath) or fname.startswith(("_", ".")):
                continue
            try:
                self._mount(os.path.join(fpath, "index.py"), fname, user_cfg)
            except Exception as e:
                logger.warning(f"⚠️  插件加载失败 {fname}: {e}")
                self.plugins.append((fname, "❌ 加载失败"))
                continue

        for entries in self.registry.values():
            entries.sort(key=lambda e: e.priority)

        # D9：未知插件节提示——配置有节但目录无对应可加载文件（拼错名 / 未部署 / _ 前缀模板）
        stems = {f for f in os.listdir(PLUGIN_DIR)
                 if os.path.isdir(os.path.join(PLUGIN_DIR, f))
                 and not f.startswith(("_", "."))}
        for stem in sorted(user_cfg):
            if stem not in stems:
                self.plugins.append((stem, "⚪ 配置有节但 plugins/ 无对应文件，已忽略"))

    def summary_text(self) -> str:
        """环境摘要：插件 + 钩子（与配置块同款分节缩进）"""
        lines = ["  ⚙️  插件"]
        if self.plugins:
            width = max(len(name) for name, _ in self.plugins)
            for name, state in self.plugins:
                lines.append(f"       {name.ljust(width)} : {state}")
        else:
            lines.append("       无")
        for note in self._notes:
            lines.append(f"       {note}")
        lines.append("  ⚙️  钩子")
        width = max(len(h) for h in self.registry)
        for hook, entries in self.registry.items():
            names = ", ".join(e.name for e in entries) or "无"
            lines.append(f"       {hook.ljust(width)} : {names}")
        return "\n".join(lines) + "\n"

    def _mount(self, path: str, fname: str, user_cfg: dict):
        stem = fname   # 文件夹名即插件名（= 配置节名）

        # D2 粗门禁：配置里没有该插件节 → 不加载文件
        section = user_cfg.get(stem)
        if section is None:
            self.plugins.append((stem, "⚪ 未配置"))
            return
        if not isinstance(section, dict):
            logger.warning(f"⚠️  插件 {stem}: 配置段不是对象，跳过")
            self.plugins.append((stem, "⚠️  配置段不是对象，已跳过"))
            return

        # 加载模块（顶层只允许定义，不得有副作用）
        spec = importlib.util.spec_from_file_location(f"rainyun_plugin_{stem}", path)
        if spec is None or spec.loader is None:
            raise ImportError("无法创建模块加载规格")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # D1：交给插件自己的 register 决定是否启用、挂哪些钩子
        register = getattr(module, "register", None)
        if not callable(register):
            logger.warning(f"⚠️  插件 {stem}: 缺少 register(user_cfg, logger)，跳过")
            self.plugins.append((stem, "❌ 缺少 register，已跳过"))
            return
        try:
            manifest = register(dict(section), self._buf)
        except Exception as e:
            logger.warning(f"⚠️  插件 {stem}: register 异常，跳过: {e}", exc_info=True)
            self.plugins.append((stem, "❌ register 异常，已跳过"))
            return
        if not manifest:
            self.plugins.append((stem, "⏭️  未启用"))
            return
        if not isinstance(manifest, dict):
            logger.warning(f"⚠️  插件 {stem}: register 应返回 dict 或 None，已跳过")
            self.plugins.append((stem, "❌ register 返回值非法，已跳过"))
            return

        name = str(manifest.get("name") or stem)
        hooks = manifest.get("hooks") or ()
        if isinstance(hooks, str):
            hooks = (hooks,)
        elif not isinstance(hooks, (list, tuple)):
            logger.warning(f"⚠️  插件 {name}: hooks 应为字符串或序列，已忽略")
            self.plugins.append((stem, "⚠️  hooks 非法，已跳过"))
            return
        hooks = [h for h in hooks if isinstance(h, str) and h]
        func = manifest.get("handler") or getattr(module, "handle", None)
        if hooks and not callable(func):
            logger.warning(f"⚠️  插件 {name}: 声明了 hooks 但缺少可调用 handle，跳过")
            self.plugins.append((stem, "❌ 缺少 handle，已跳过"))
            return
        try:
            priority = int(manifest.get("priority", 100))
        except (TypeError, ValueError):
            logger.warning(f"⚠️  插件 {name}: priority 非整数，按 100 处理")
            priority = 100

        pending, mounted = [], []
        for hook in hooks:
            if hook not in self.registry:
                logger.warning(f"⚠️  插件 {name} 声明了未知钩子 {hook}，已忽略")
                continue
            pending.append((hook, PluginEntry(name, priority, dict(section), func)))
            mounted.append(hook)
        for hook, entry in pending:
            self.registry[hook].append(entry)

        # D10：版本号由插件模块自行声明（manifest.version 或模块常量 VERSION），宿主只读取展示
        version = str(manifest.get("version") or getattr(module, "VERSION", "") or "").strip()
        ver_text = f"（v{version}）" if version else ""
        self.plugins.append((name, f"✅ 已挂载{ver_text} → {', '.join(mounted) or '无'}"))

    def call_hook(self, hook: str, plugin_ctx: PluginContext):
        entries = self.registry.get(hook, [])
        if not entries:
            return
        for entry in entries:
            plugin_ctx.plugin_config = entry.config
            try:
                entry.func(hook, plugin_ctx)
            except Exception as e:
                logger.warning(f"⚠️  插件 {entry.name} 钩子 {hook} 异常: {e}", exc_info=True)


# ===== 环境族 · 代理环境 =====

PROBE_URL = "https://app.rainyun.com"   # 代理可用性探针目标（能真正连上雨云才算可用）
PROXY_PRECHECK_TIMEOUT = 1.5            # TCP 预筛超时（快速过滤废节点；TCP 通 ≠ 能用，仅初筛）
PROXY_API_FETCH_TIMEOUT = 10            # 节点提取接口请求超时


def normalize_proxy(raw) -> str:
    """归一化代理串：ip:port → http://ip:port；不支持/非法的返回空串"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    # 仅支持 http/https 代理（socks 需要额外依赖，不做隐式支持）
    if not text.lower().startswith(("http://", "https://")):
        return ""
    return text


def proxy_requests_dict(proxy: str) -> dict:
    """构造 requests 的 proxies 参数（保证 API 请求与浏览器同一代理出口）"""
    if not proxy:
        return {}
    return {"http": proxy, "https": proxy}


def precheck_proxy(proxy: str, timeout: float = PROXY_PRECHECK_TIMEOUT) -> bool:
    """TCP 预筛：快速过滤连不上端口的废节点（仅初筛，能建 CONNECT 隧道才算数）"""
    try:
        parts = urlsplit(str(proxy or "").strip())
        host, port = parts.hostname, parts.port
        if not host or not port:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def validate_proxy(proxy: str, config: dict) -> bool:
    """HTTPS 探针：经代理访问雨云站点，状态 200 且耗时达标才算真正可用"""
    timeout = config.get("proxy_validate_timeout", 3)
    max_time = config.get("proxy_max_response_time", 5)
    try:
        start = time.time()
        resp = requests.get(PROBE_URL, proxies=proxy_requests_dict(proxy), timeout=timeout)
        elapsed = time.time() - start
        if resp.status_code == 200 and elapsed <= max_time:
            return True
        logger.info(f"   - 探针 {proxy} 状态 {resp.status_code} / 耗时 {elapsed:.1f}s，未达标")
    except requests.RequestException as e:
        logger.info(f"   - 探针 {proxy} 失败: {e}")
    return False


class ProxyPoolManager:
    """环境族 · 代理池环境：节点池供给与取用策略（exclusive / cache / random）

    供给：静态列表 + 本地文件（每次取用重读，改文件即热更新）合并去重；
          池不足时按 proxy_pool_api（提取接口）动态补给，新节点预筛 + 探针通过后入池。
    取用：信任节点（静态/文件）不做预校验，仅 TCP 预筛；坏节点靠「死亡标记」淘汰。
          exclusive = 一个 IP 本轮只用一次；cache = 全局绑定第一个可用节点；
          random = 每次取用都随机换新。
    兜底：取不到节点一律返回空串（直连），不阻断签到。
    """

    _STRATEGIES = ("exclusive", "cache", "random")

    def __init__(self, config: dict):
        self.config = config
        self.strategy = str(config.get("proxy_pick_strategy", "exclusive")).strip().lower()
        if self.strategy not in self._STRATEGIES:
            logger.warning(f"⚠️  未知取用策略 {config.get('proxy_pick_strategy')}，回退 exclusive")
            self.strategy = "exclusive"
        self.dead = set()        # 本轮死亡节点（预筛/探针/使用失败）
        self.used = set()        # exclusive：本轮已消费的节点
        self.cached = ""         # cache：本次运行全局绑定的节点
        self.supplied = []       # API 补给入池的节点
        self._file_warned = False

        if not config.get("proxy_enabled"):
            self.status_desc = "⏭️  未启用（全部直连）"
            return
        fixed = normalize_proxy(config.get("proxy_url"))
        if fixed:
            self.status_desc = f"✅ 固定代理 {fixed}"
        else:
            local = self._local_pool()
            api_desc = " + 提取接口" if self._api_url() else ""
            self.status_desc = (
                f"✅ 节点池轮换（本地 {len(local)} 节点{api_desc}，策略 {self.strategy}）"
            )

    # ---- 池内容 ----

    def _api_url(self) -> str:
        """提取接口地址；本地文件路径返回空串"""
        raw = str(self.config.get("proxy_pool_api") or "").strip()
        return raw if raw.lower().startswith(("http://", "https://")) else ""

    def _file_pool(self) -> list:
        """读取本地节点文件（JSON 数组，与 proxy_pool 同构）；每次调用重读以支持热更新"""
        path = str(self.config.get("proxy_pool_api") or "").strip()
        if not path or path.lower().startswith(("http://", "https://")):
            return []
        if not os.path.exists(path):
            if not self._file_warned:
                logger.warning(f"⚠️  代理节点文件不存在: {path}")
                self._file_warned = True
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                nodes = [normalize_proxy(x) for x in data]
                return [n for n in nodes if n]
            logger.warning("⚠️  代理节点文件格式错误：应为 JSON 数组（与 proxy_pool 同构）")
        except (json.JSONDecodeError, OSError, ValueError) as e:
            logger.warning(f"⚠️  读取代理节点文件失败: {e}")
        return []

    def _local_pool(self) -> list:
        """静态列表 + 文件内容合并去重（文件在后；取用顺序由策略决定，与排列无关）"""
        pool, seen = [], set()
        for raw in list(self.config.get("proxy_pool") or []) + self._file_pool():
            node = normalize_proxy(raw)
            if node and node not in seen:
                seen.add(node)
                pool.append(node)
        return pool

    def _candidate_pool(self) -> list:
        """全部候选节点：本地池 + 已补给节点，剔除死亡与（互斥下）已用节点"""
        exclude = set(self.dead)
        if self.strategy == "exclusive":
            exclude |= self.used
        seen, pool = set(), []
        for node in self._local_pool() + self.supplied:
            if node in exclude or node in seen:
                continue
            seen.add(node)
            pool.append(node)
        return pool

    # ---- 动态补给 ----

    def _parse_api_candidates(self, text: str) -> list:
        """兼容常见提取接口返回格式：纯文本行 / JSON 数组 / {"proxy"} / {"ip","port"} 等"""
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None

        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            # 常见包裹层：data / result / list
            items = data
            for key in ("data", "result", "list"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
            else:
                items = [data]
        else:
            items = text.splitlines()

        candidates = []
        for item in items:
            if isinstance(item, dict):
                if item.get("ip") and item.get("port"):
                    candidates.append(f"{item['ip']}:{item['port']}")
                else:
                    for key in ("proxy", "ip_port", "line"):
                        if item.get(key):
                            candidates.append(str(item[key]))
                            break
            elif item:
                candidates.append(str(item))
        return [n for n in (normalize_proxy(c) for c in candidates) if n]

    def _supply_from_api(self) -> int:
        """从提取接口拉取新节点：TCP 预筛 → HTTPS 探针，通过后入池。返回新增数量"""
        api_url = self._api_url()
        if not api_url:
            return 0
        logger.info("   - 节点池不足，尝试从提取接口补给...")
        try:
            resp = requests.get(api_url, timeout=PROXY_API_FETCH_TIMEOUT)
            candidates = self._parse_api_candidates(resp.text)
        except requests.RequestException as e:
            logger.warning(f"⚠️  提取接口请求失败: {e}")
            return 0

        known = set(self._local_pool()) | set(self.supplied) | self.dead
        fresh = [c for c in candidates if c not in known]
        if not fresh:
            logger.info("   - 提取接口未返回新节点")
            return 0

        # TCP 预筛并发过滤，再对存活者做 HTTPS 探针
        with ThreadPoolExecutor(max_workers=min(8, len(fresh))) as executor:
            alive = [node for node, ok in zip(fresh, executor.map(precheck_proxy, fresh)) if ok]
        added = 0
        for node in alive:
            if validate_proxy(node, self.config):
                self.supplied.append(node)
                added += 1
        logger.info(f"   - 补给完成: 候选 {len(fresh)} → 预筛存活 {len(alive)} → 入池 {added}")
        return added

    # ---- 取用与淘汰 ----

    def _pick_from_pool(self) -> str:
        """按策略取一个节点：随机尝试候选并做 TCP 预筛，失败标记死亡，达上限放弃"""
        max_tries = max(1, int(self.config.get("proxy_pick_max_tries", 5)))
        candidates = self._candidate_pool()
        random.shuffle(candidates)
        for node in candidates[:max_tries]:
            if precheck_proxy(node):
                return node
            logger.info(f"   - 预筛失败，标记死亡: {node}")
            self.dead.add(node)
        return ""

    def acquire(self, account: Account) -> Tuple[str, str]:
        """解析账号应使用的代理出口。返回 (代理串或''，来源说明)；'' 表示直连

        优先级：账号独立代理串 > 账号 off > 全局开关 > 全局固定链接 > 节点池策略 > 直连兜底
        """
        # 1. 账号级三态（优先级最高）
        field = str(account.proxy or "").strip()
        if field.lower() == "off":
            logger.info("   - 代理: 账号配置为 off，强制直连")
            return "", "账号配置直连"
        node = normalize_proxy(field)
        if node:
            if validate_proxy(node, self.config):
                logger.info(f"🌐 使用账号独立代理: {node}")
                return node, "账号独立代理"
            logger.warning(f"⚠️  账号独立代理探针未通过，直连兜底: {node}")
            return "", "账号独立代理不可用，直连兜底"
        if field:
            logger.warning(f"⚠️  账号代理字段非法（仅支持 http/https 代理串），按跟随全局处理: {field}")

        # 2. 全局开关与固定代理
        if not self.config.get("proxy_enabled"):
            return "", "全局代理未启用"
        fixed = normalize_proxy(self.config.get("proxy_url"))
        if fixed:
            if validate_proxy(fixed, self.config):
                logger.info(f"🌐 使用全局固定代理: {fixed}")
                return fixed, "全局固定代理"
            logger.warning(f"⚠️  全局固定代理探针未通过，直连兜底: {fixed}")
            return "", "全局固定代理不可用，直连兜底"

        # 3. 节点池轮换（cache 命中直接复用，死亡时已在 mark_dead 中解除绑定）
        if self.strategy == "cache" and self.cached:
            logger.info(f"🌐 节点池缓存命中: {self.cached}")
            return self.cached, "节点池(缓存)"

        proxy = self._pick_from_pool()
        if not proxy:
            # 池取尽 → 提取接口补给一轮再试；仍无 → 直连兜底
            if self._supply_from_api():
                proxy = self._pick_from_pool()
        if not proxy:
            logger.warning("⚠️  节点池耗尽且无法补给，直连兜底")
            return "", "节点池耗尽，直连兜底"

        if self.strategy == "exclusive":
            self.used.add(proxy)
        elif self.strategy == "cache":
            self.cached = proxy
        logger.info(f"🌐 节点池取用({self.strategy}): {proxy}")
        return proxy, f"节点池({self.strategy})"

    def mark_dead(self, proxy: str):
        """标记节点死亡；缓存绑定的节点死亡时一并解除绑定"""
        if not proxy:
            return
        self.dead.add(proxy)
        if self.cached == proxy:
            self.cached = ""

    def fail_and_rotate(self, proxy: str) -> bool:
        """账号失败后的换节点裁定：重探针不通才认定节点死亡（区分代理问题与业务失败）

        Returns:
            True = 节点已死亡并标记，需要换节点重试；False = 节点仍可用，失败与代理无关
        """
        if not proxy:
            return False
        if validate_proxy(proxy, self.config):
            logger.info(f"   - 节点 {proxy} 探针仍通，本次失败与代理无关")
            return False
        logger.warning(f"⚠️  代理节点已失效: {proxy}，标记死亡")
        self.mark_dead(proxy)
        return True


def select_browser_profile(proxy: str = "") -> BrowserProfile:
    """环境族 · 浏览器档案装配：有头 + Xvfb、Chrome 原生 UA

    Cap 的 instrumentation 会检测 Selenium/CDP/stealth 篡改，因此不做任何指纹伪装。
    参数只有代理出口：其余装配项为固定值，不再由配置驱动。
    """
    logger.info("   - 浏览器档案: 有头 + Xvfb，不做指纹伪装")
    return BrowserProfile(
        # 常见 Xvfb 屏幕内的尺寸，避免触发 Cap 的 window_exceeds_screen
        window_size="1280,900",
        proxy=proxy,
    )


def _ensure_display():
    """环境族 · 显示环境：确保虚拟显示可用（有头渲染依赖 Xvfb）

    Cap 的 instrumentation 需要真实窗口与不被节流的定时器，
    渲染到虚拟屏可显著提升其执行速度；无显示时 Chrome 无法启动。
    """
    if os.environ.get("DISPLAY"):
        logger.info(f"   - 复用已有显示: {os.environ.get('DISPLAY')}")
        return

    try:
        xvfb_proc = subprocess.Popen(
            ["Xvfb", ":99", "-screen", "0", "1920x1080x24"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # 注册退出时回收，避免 Xvfb 进程残留到容器重启
        atexit.register(lambda: xvfb_proc.terminate() if xvfb_proc.poll() is None else None)
        os.environ["DISPLAY"] = ":99"
        time.sleep(1.5)
        logger.info("   - 已启动 Xvfb 虚拟显示 (:99)")
    except FileNotFoundError:
        logger.warning("   - 未找到 Xvfb，Chrome 可能无法启动（需安装 xvfb）")


class _AuthForwardProxy:
    """本地无认证转发代理：Chrome 连 127.0.0.1 上的本代理，由本代理向上游补 Proxy-Authorization

    Chrome 的 --proxy-server 不接受带账号密码的代理串（会收到 407），
    因此带认证的 http 代理先经本转发器，Chrome 侧看到的是无认证代理。
    """

    def __init__(self, upstream: str):
        parts = urlsplit(upstream)
        self.upstream_host = parts.hostname
        self.upstream_port = parts.port
        cred = f"{unquote(parts.username or '')}:{unquote(parts.password or '')}"
        self._auth_line = b"Proxy-Authorization: Basic " + base64.b64encode(cred.encode("utf-8"))
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def _accept_loop(self):
        self._sock.settimeout(1.0)
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    @staticmethod
    def _recv_headers(sock):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
            if len(data) > 65536:
                break
        head, _, rest = data.partition(b"\r\n\r\n")
        return head, rest

    @staticmethod
    def _pipe(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _handle(self, client):
        upstream = None
        try:
            client.settimeout(30)
            head, rest = self._recv_headers(client)
            if not head:
                return
            lines = head.split(b"\r\n")
            request_line = lines[0]
            # 去掉客户端可能自带的认证头，统一换成上游凭据
            headers = [
                l for l in lines[1:]
                if l and not l.lower().startswith(b"proxy-authorization:")
            ]
            headers.append(self._auth_line)
            out = request_line + b"\r\n" + b"\r\n".join(headers) + b"\r\n\r\n"

            upstream = socket.create_connection((self.upstream_host, self.upstream_port), timeout=15)
            upstream.settimeout(None)
            client.settimeout(None)
            upstream.sendall(out + rest)

            if request_line.upper().startswith(b"CONNECT"):
                up_head, up_rest = self._recv_headers(upstream)
                client.sendall(up_head + b"\r\n\r\n" + up_rest)
                if b" 200" not in up_head.split(b"\r\n")[0]:
                    return

            t = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            t.start()
            self._pipe(upstream, client)
            t.join(timeout=5)
        except OSError:
            pass
        finally:
            for s in (client, upstream):
                if s:
                    try:
                        s.close()
                    except OSError:
                        pass


_auth_forward_proxies: List[_AuthForwardProxy] = []


def _stop_auth_forward_proxies():
    while _auth_forward_proxies:
        try:
            _auth_forward_proxies.pop().stop()
        except Exception:
            pass


atexit.register(_stop_auth_forward_proxies)


def _prepare_browser_proxy(proxy: str) -> str:
    """带凭据的 http 代理 → 启动本地无认证转发，返回 Chrome 用的 --proxy-server 值

    无凭据或非 http 上游按原样返回。
    """
    parts = urlsplit(proxy)
    if parts.username is None or parts.password is None:
        return proxy
    if parts.scheme.lower() != "http" or not parts.hostname or not parts.port:
        logger.warning(f"⚠️  代理 {proxy} 不支持本地认证转发，按原样传给 Chrome（可能 407）")
        return proxy
    _stop_auth_forward_proxies()
    forwarder = _AuthForwardProxy(proxy)
    _auth_forward_proxies.append(forwarder)
    local = f"http://127.0.0.1:{forwarder.port}"
    logger.info(f"   - 代理认证: 上游 {parts.hostname}:{parts.port}，本地无认证转发 {local}")
    return local


def init_selenium(profile: BrowserProfile):
    """环境族 · 浏览器环境：按档案装配 Selenium 驱动（青龙面板专用）

    本函数只按 BrowserProfile 字段取值装配，不判断运行模式。
    """
    logger.info("🔧 开始初始化 Selenium WebDriver")

    # 有头渲染依赖虚拟显示，先确保 Xvfb 就绪
    _ensure_display()

    ops = Options()
    # 青龙面板必需配置
    ops.add_argument("--no-sandbox")
    ops.add_argument("--disable-dev-shm-usage")

    # 基础反自动化标记清理
    ops.add_argument("--disable-blink-features=AutomationControlled")
    ops.add_experimental_option("excludeSwitches", ["enable-automation"])

    if not os.environ.get("DISPLAY"):
        logger.warning("   - 需要 DISPLAY/Xvfb，Chrome 可能无法启动")

    ops.add_argument(f"--window-size={profile.window_size}")
    logger.info(f"   - 已配置窗口尺寸: {profile.window_size.replace(',', 'x')}")

    # 代理出口（档案数据决定；浏览器与 API 请求共用同一出口）
    if profile.proxy:
        proxy_server = _prepare_browser_proxy(profile.proxy)
        ops.add_argument(f"--proxy-server={proxy_server}")
        logger.info(f"   - 已配置代理: {proxy_server}")

    logger.info("   - 不做 UA 伪装（保持 Chrome 原生 UA）")

    # 禁用后台节流：Cap 人机验证的 instrumentation 脚本跑在隐藏 iframe 中，
    # 隐藏页面/iframe 的定时器默认被节流到 1 秒一次，导致脚本 20 秒内无法应答（instr_timeout）
    ops.add_argument("--disable-background-timer-throttling")
    ops.add_argument("--disable-backgrounding-occluded-windows")
    ops.add_argument("--disable-renderer-backgrounding")
    logger.info("   - 已禁用后台定时器节流（保障人机验证脚本运行）")

    # 青龙面板多路径查找（现有 /usr/bin 优先，本地候选，不联网、不读环境变量）
    driver_candidates = ("/usr/bin/chromedriver", "/usr/local/bin/chromedriver")
    driver_path = None
    for candidate in driver_candidates:
        if os.path.isfile(candidate):
            driver_path = candidate
            break
    if not driver_path:
        driver_path = shutil.which("chromedriver")
    if not driver_path:
        logger.error(f"❌ 未找到 chromedriver，已检查: {', '.join(driver_candidates)}, PATH")
        logger.error("请在青龙终端执行：apt update && apt install -y chromium chromium-driver xvfb")
        logger.error("注意：chromium 与 chromium-driver 版本必须一致，可用 --version 核对")
        raise FileNotFoundError(
            f"chromedriver not found in {', '.join(driver_candidates)} or PATH"
        )

    logger.info(f"   - ChromeDriver 路径: {driver_path}")

    try:
        service = Service(executable_path=driver_path)
        driver = webdriver.Chrome(service=service, options=ops)
        driver.delete_all_cookies()
        logger.info("✅ Selenium WebDriver 初始化成功")
        return driver
    except Exception as e:
        logger.error(f"❌ Selenium 初始化失败: {e}")
        raise


def clean_cdc_markers(driver):
    """环境族 · 反自动化标记清理：删除 ChromeDriver 注入的 cdc_ / $cdc_ 全局变量

    不注入 stealth/指纹脚本（Cap 会把这类篡改判定为自动化），
    因此本函数只做清理，不做任何伪装。
    """
    cleanup_js = """
    (function () {
      function clean() {
        try {
          Object.keys(window).forEach(function (k) {
            if (k.indexOf('cdc_') === 0 || k.indexOf('$cdc_') === 0) {
              try { delete window[k]; } catch (e) {}
            }
          });
        } catch (e) {}
        try {
          Object.keys(document).forEach(function (k) {
            if (k.indexOf('cdc_') === 0 || k.indexOf('$cdc_') === 0) {
              try { delete document[k]; } catch (e) {}
            }
          });
        } catch (e) {}
      }
      clean();
      setTimeout(clean, 0);
      setTimeout(clean, 100);
      setInterval(clean, 500);
      document.addEventListener('DOMContentLoaded', clean);
    })();
    """
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": cleanup_js})

    # 注册只对之后新建的文档生效，当前初始页仍是未清理状态，需手动执行一次；
    # 否则探测读到的是 ChromeDriver 的原始注入量，日志会自相矛盾
    try:
        driver.execute_script(cleanup_js)
    except Exception:
        pass

    # 探测当前页面实际的 cdc_ 残留数量，用于判断清理是否真的生效
    try:
        cdc_left = driver.execute_script(
            "return Object.keys(window).concat(Object.keys(document))"
            ".filter(function(k){return k.indexOf('cdc_')===0||k.indexOf('$cdc_')===0;}).length;"
        )
    except Exception as e:
        logger.warning(f"⚠️  cdc_ 残留探测失败: {e}")
        return

    if cdc_left == 0:
        logger.info("✅ 已清理 cdc_ 标记（未注入任何指纹伪装脚本），当前残留 0 个")
    else:
        logger.warning(f"⚠️  cdc_ 清理后仍有 {cdc_left} 个残留（可能为不可配置属性，删除无效）")


# ===== 环境族 · Cookie 缓存环境 =====

# 脚本同目录下 cookies/，已加入 .gitignore；文件按账号哈希命名，不落明文账号
COOKIE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies")


def _cookie_path(username: str) -> str:
    """环境族 · Cookie 缓存：按账号哈希定位文件"""
    digest = hashlib.sha256(str(username).encode("utf-8")).hexdigest()[:16]
    return os.path.join(COOKIE_DIR, f"{digest}.json")


def save_cookies(driver, username: str) -> None:
    """环境族 · Cookie 缓存：登录成功后保存当前站点 Cookie（原子写入，失败仅告警）"""
    tmp_path = ""
    try:
        cookies = driver.get_cookies()
        if not cookies:
            logger.warning("   ⚠️  未获取到 Cookie，跳过缓存保存")
            return
        os.makedirs(COOKIE_DIR, exist_ok=True)
        path = _cookie_path(username)
        # 先写临时文件再原子替换：配置中同账号重复出现时不会互相截断
        tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        logger.info(f"   💾 已保存 Cookie 缓存（{len(cookies)} 条）")
    except Exception as e:
        logger.warning(f"   ⚠️  保存 Cookie 缓存失败（忽略）: {e}")
        try:
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def clear_cookie_cache(username: str) -> None:
    """环境族 · Cookie 缓存：删除本地缓存文件（会话失效/CSRF 校验失败时丢弃旧快照）"""
    path = _cookie_path(username)
    try:
        if os.path.exists(path):
            os.remove(path)
            logger.info("   🗑️  已删除本地 Cookie 缓存")
    except Exception as e:
        logger.warning(f"   ⚠️  删除 Cookie 缓存失败（忽略）: {e}")


def load_cookies(driver, username: str) -> bool:
    """环境族 · Cookie 缓存：把本地 Cookie 写入浏览器（返回是否至少写入一条）

    仅表示 Cookie 已就位，是否仍处于登录态由流程族访问站点后判定。
    """
    path = _cookie_path(username)
    if not os.path.exists(path):
        logger.info("   未找到 Cookie 缓存，走账号密码登录")
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        if not isinstance(cookies, list) or not cookies:
            logger.warning("   ⚠️  Cookie 缓存为空或格式无效，走账号密码登录")
            return False
        # add_cookie 要求当前页面属于目标域，先访问站点首页
        driver.get("https://app.rainyun.com/")
        added = 0
        for cookie in cookies:
            if not isinstance(cookie, dict):
                continue
            item = dict(cookie)
            if "expiry" in item:
                try:
                    item["expiry"] = int(item["expiry"])
                except (TypeError, ValueError):
                    item.pop("expiry", None)
            try:
                driver.add_cookie(item)
                added += 1
            except Exception:
                pass
        if added == 0:
            logger.warning("   ⚠️  本地 Cookie 全部写入失败，走账号密码登录")
            return False
        logger.info(f"   已加载本地 Cookie 缓存（{added}/{len(cookies)} 条）")
        return True
    except Exception as e:
        logger.warning(f"   ⚠️  读取 Cookie 缓存失败，走账号密码登录: {e}")
        return False


def build_runtime_context(config: dict, driver: webdriver.Chrome) -> RuntimeContext:
    """环境族 · 运行上下文装配：显式等待 + RuntimeContext"""
    return RuntimeContext(
        driver=driver,
        wait=WebDriverWait(driver, config["timeout"]),
        config=config,
    )


# ------------------------------
# 功能族（可反复调用 · 不含流程顺序知识）
# ------------------------------

# ===== 功能族 · Cap 人机验证 =====

def solve_cap_captcha(ctx: RuntimeContext) -> bool:
    """处理新版 Cap PoW 人机验证（shadow DOM 组件）

    要点（参考同类项目实践）：
    1. 可点击的是 shadowRoot 内的 .captcha-trigger（role=button），
       外层 .captcha 只是容器；且就绪前带 disabled，需等其解除再点。
    2. 不依赖组件内部实现判断成功，改为由调用方观察业务状态
       （登录流程看 URL 跳转，签到流程由 wait_sign_in_result 负责），
       此处只负责把验证触发出去。
    """
    try:
        logger.info("   等待 Cap 人机验证组件加载...")
        ctx.wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "cap-widget")))
        logger.info("   检测到 Cap 人机验证组件，准备点击触发")

        # 提升 solver worker 数；但不宜占满全部核心，需给 instrumentation 脚本留出 CPU
        worker_info = ctx.driver.execute_script(
            "const w=document.querySelector('cap-widget');"
            "if(w) w.setAttribute('data-cap-worker-count','2');"
            "return {cores:(navigator.hardwareConcurrency||0)};"
        ) or {}
        logger.info(
            f"   求解器配置: CPU核心={worker_info.get('cores')}, "
            f"worker数={min(worker_info.get('cores') or 8, 2)}"
        )

        def _move_pointer(driver, x, y):
            """用 CDP 把真实鼠标指针移到视口坐标 (x, y)；只移动不点击，异常静默跳过"""
            try:
                driver.execute_cdp_cmd(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": int(x), "y": int(y), "button": "none", "buttons": 0},
                )
                time.sleep(0.12)
            except Exception as e:
                logger.warning(f"   鼠标移动跳过: {e}")

        def _warmup_mouse(driver):
            """点击前在页面中下部做少量真实鼠标移动（参考 chizw 做法）

            Cap 会采集行为特征，零鼠标位移的 JS 点击容易被判定为脚本触发。
            落点取视口中下部，避开顶部导航栏（hover 导航项可能弹出下拉遮挡组件）。
            只做移动、不做点击，任何异常都不影响后续 JS 点击。
            """
            try:
                vp = driver.execute_script(
                    "return {w: window.innerWidth||0, h: window.innerHeight||0};"
                ) or {}
                width = int(vp.get("w") or 1280)
                height = int(vp.get("h") or 900)
                for _ in range(random.randint(2, 3)):
                    x = random.randint(int(width * 0.25), max(int(width * 0.25) + 1, int(width * 0.70)))
                    y = random.randint(int(height * 0.45), max(int(height * 0.45) + 1, int(height * 0.75)))
                    _move_pointer(driver, x, y)
            except Exception as e:
                logger.warning(f"   鼠标预热移动跳过: {e}")

        def trigger_state(driver):
            """探测触发按钮状态；就绪时返回视口中心坐标（getBoundingClientRect 已是视口坐标，不加 scrollY）"""
            return driver.execute_script(
                "const w=document.querySelector('cap-widget');"
                "if(!w||!w.shadowRoot) return {state:'no-widget'};"
                "const t=w.shadowRoot.querySelector('.captcha-trigger');"
                "if(!t) return {state:'no-trigger'};"
                "if(t.hasAttribute('disabled')) return {state:'disabled'};"
                "const r=t.getBoundingClientRect();"
                "if(r.width<=0||r.height<=0) return {state:'invisible'};"
                "return {state:'ready', x:Math.round(r.x+r.width/2), y:Math.round(r.y+r.height/2)};"
            ) or {"state": "no-widget"}

        def click_trigger(driver):
            """点击 .captcha-trigger；未就绪返回 disabled"""
            return driver.execute_script(
                "const w=document.querySelector('cap-widget');"
                "if(!w||!w.shadowRoot) return 'no-widget';"
                "const t=w.shadowRoot.querySelector('.captcha-trigger');"
                "if(!t) return 'no-trigger';"
                "if(t.hasAttribute('disabled')) return 'disabled';"
                "t.click();"
                "return 'clicked';"
            )

        # 点击前先晃动鼠标，避免零位移 JS 点击被判定为脚本触发
        _warmup_mouse(ctx.driver)

        # 轮询等待触发按钮就绪（最多 10 秒），就绪后先把鼠标移到按钮上，再走 JS 点击
        clicked = False
        last_state = None
        deadline = time.time() + 10
        while time.time() < deadline:
            info = trigger_state(ctx.driver)
            last_state = info.get("state")
            if last_state == "no-widget":
                logger.warning("   验证组件已消失，跳过点击")
                return True
            if last_state == "ready":
                _move_pointer(ctx.driver, info.get("x", 0), info.get("y", 0))
                if click_trigger(ctx.driver) == "clicked":
                    clicked = True
                    break
            time.sleep(0.4)

        if not clicked:
            logger.error(f"   无法点击验证按钮（状态: {last_state}）")
            return False

        logger.info("   已点击验证按钮，等待求解完成...")

        # 等组件进入完成态；gone 只代表组件已销毁，不能作为成功依据
        def _cap_finished(driver):
            # data-state 设在 .captcha 容器上，取值仅有 verifying / done / error
            return driver.execute_script(
                "const w=document.querySelector('cap-widget');"
                "if(!w) return 'gone';"
                "if(!w.shadowRoot) return 'pending';"
                "const c=w.shadowRoot.querySelector('.captcha');"
                "if(!c) return 'gone';"
                "const st=c.getAttribute('data-state');"
                "if(st==='done') return 'done';"
                "if(st==='error') return 'error';"
                "return 'pending';"
            )

        def _wait_finished(driver):
            st = _cap_finished(driver)
            return st if st in ("done", "error", "gone") else False

        try:
            state = WebDriverWait(ctx.driver, 60).until(_wait_finished)
            if state == "error":
                logger.error("   人机验证组件返回 error 状态")
                return False
            if state == "gone":
                # 组件销毁可能是成功也可能是失败，交由 token 与业务状态判定
                logger.warning("   人机验证组件已销毁，无法从组件状态判断结果")
            else:
                logger.info("   ✓ 人机验证组件已完成")
        except TimeoutException:
            logger.warning("   人机验证组件未报告完成，交由业务状态判定")

        return True
    except Exception as e:
        logger.error(f"   人机验证异常: {e}")
        return False


def _log_cap_events(driver) -> None:
    """输出 Cap 组件状态与事件，区分「PoW 已完成但兑换被拒」与「PoW 未完成」

    事件来自 _inject_reward_hook 注入的采集器（window.__capEvents），
    只记录 data-state 迁移、token 长度与组件挂载/销毁，不记录 token 内容。
    读不到事件时明确标注，而不是静默跳过。
    """
    try:
        info = driver.execute_script(
            "const out={state:null,token:null,events:null};"
            "const w=document.querySelector('cap-widget');"
            "if(w&&w.shadowRoot){"
            "const c=w.shadowRoot.querySelector('.captcha');"
            "if(c) out.state=c.getAttribute('data-state');"
            "const i=w.shadowRoot.querySelector('input[name=\"cap-token\"]');"
            "if(i) out.token=i.value?('长度'+i.value.length):'空';}"
            "try{out.events=(window.__capEvents||[]).slice(-6);}catch(e){}"
            "return out;"
        ) or {}
    except Exception as e:
        logger.warning(f"   Cap 状态读取失败: {e}")
        return

    logger.error(
        f"   Cap 状态: data-state={info.get('state') or '无组件'}, "
        f"token={info.get('token') or '未找到'}"
    )
    events = info.get("events")
    if events:
        logger.error(f"   Cap 事件: {json.dumps(events, ensure_ascii=False)}")
    else:
        logger.error("   Cap 事件: 未捕获")


# ===== 功能族 · 雨云开放 API =====

class RainyunAPIError(Exception):
    """雨云 API 异常"""
    pass


class RainyunAPI:
    """雨云 API 客户端"""

    def __init__(self, api_key: str, config: dict, proxy: str = ""):
        if not api_key:
            raise ValueError("API Key 不能为空")

        self.api_key = api_key
        self.base_url = config.get("api_base_url", "https://api.v2.rainyun.com")
        self.timeout = config.get("api_request_timeout", 10)
        self.max_retries = config.get("api_max_retries", 3)
        self.retry_delay = config.get("api_retry_delay", 2)
        # 与浏览器共用同一代理出口，保证 API 请求和页面操作 IP 一致
        self.proxies = proxy_requests_dict(proxy)

        self.headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "Rainyun-QingLong-Script/2.0"
        }

        if proxy:
            logger.info(f"🔑 API 客户端初始化成功（经代理 {proxy}）")
        else:
            logger.info("🔑 API 客户端初始化成功")

    def _request(self, method: str, endpoint: str, data: dict = None) -> dict:
        """发送 API 请求（带重试机制）"""
        url = f"{self.base_url}{endpoint}"
        last_error = None

        logger.info(f"📡 API 请求: {method} {endpoint}")

        for attempt in range(1, self.max_retries + 1):
            try:
                if method.upper() == "GET":
                    response = requests.get(url, headers=self.headers, timeout=self.timeout, proxies=self.proxies)
                else:
                    response = requests.post(url, headers=self.headers, json=data, timeout=self.timeout, proxies=self.proxies)

                # 解析 JSON
                try:
                    result = response.json()
                except ValueError:
                    response.raise_for_status()
                    raise RainyunAPIError(f"响应不是有效 JSON: {response.text[:200]}")

                # 检查业务状态码
                api_code = result.get("code")
                api_message = result.get("message", "未知错误")

                if api_code != 200:
                    logger.error(f"   API 返回错误 [{api_code}]: {api_message}")
                    raise RainyunAPIError(f"API 错误 [{api_code}]: {api_message}")

                logger.info("   ✓ API 请求成功")
                return result.get("data", {})

            except requests.RequestException as e:
                last_error = e
                if attempt < self.max_retries:
                    logger.warning(f"   请求失败 (第 {attempt} 次): {e}，{self.retry_delay}秒后重试...")
                    time.sleep(self.retry_delay)
                continue

        logger.error(f"   网络请求失败 (已重试 {self.max_retries} 次): {last_error}")
        raise RainyunAPIError(f"网络请求失败: {last_error}")

    def get_user_points(self) -> int:
        """获取用户积分余额"""
        data = self._request("GET", "/user/")
        points = data.get("Points", 0)
        logger.info(f"   当前积分: {points}")
        return points

    def get_server_list(self, product_type: str = "rgs") -> list:
        """获取服务器 ID 列表"""
        data = self._request("GET", f"/product/id_list?product_type={product_type}")
        server_ids = data.get(product_type, [])
        logger.info(f"   找到 {len(server_ids)} 台{product_type}服务器")
        return server_ids

    def get_server_detail(self, server_id: int) -> dict:
        """获取服务器详细信息"""
        logger.info(f"   查询服务器 {server_id} 详情...")
        return self._request("GET", f"/product/rgs/{server_id}/")

    def renew_server(self, server_id: int, days: int = 7) -> dict:
        """使用积分续费服务器"""
        data = {
            "duration_day": days,
            "product_id": server_id,
            "product_type": "rgs"
        }
        logger.info(f"   正在续费服务器 {server_id}（{days} 天）...")
        return self._request("POST", "/product/point_renew", data)


# ===== 功能族 · 续费业务 =====

class ServerManager:
    """服务器自动续费管理（阈值 / 黑名单 / 积分校验）"""

    def __init__(self, api: RainyunAPI, config: dict, renew_blacklist: set = None):
        self.api = api
        self.renew_days = config.get("renew_days", 7)
        self.threshold_days = config.get("renew_threshold_days", 3)
        self.min_reserve = config.get("min_points_reserve", 5000)
        self.renew_blacklist = renew_blacklist or set()

        logger.info("🔧 服务器管理器初始化成功")
        logger.info(f"   续费天数: {self.renew_days} 天")
        logger.info(f"   续费阈值: 剩余 {self.threshold_days} 天时触发")
        logger.info(f"   保留积分: {self.min_reserve} 分")
        if self.renew_blacklist:
            logger.info(f"   续费黑名单: {', '.join(sorted(self.renew_blacklist))}")

    def check_and_renew(self) -> Dict:
        """检查所有服务器并自动续费"""
        result = {
            "total": 0,
            "renewed": 0,
            "skipped": 0,
            "failed": 0,
            "details": [],
            "msg": "",
        }

        try:
            # 获取当前积分
            current_points = self.api.get_user_points()
            logger.info(f"💰 当前积分: {current_points}")

            # 获取服务器列表
            server_ids = self.api.get_server_list("rgs")
            result["total"] = len(server_ids)
            logger.info(f"🖥️  找到 {len(server_ids)} 台服务器")

            if not server_ids:
                logger.info("   暂无服务器需要检查")
                return result

            # 逐个处理服务器
            msg_blocks = []
            for idx, server_id in enumerate(server_ids, 1):
                logger.info(f"\n   [{idx}/{len(server_ids)}] 检查服务器 {server_id}")
                detail = self._process_server(server_id, current_points)
                result["details"].append(detail)

                if detail["action"] == "renewed":
                    result["renewed"] += 1
                    current_points = detail["points_after"]
                elif detail["action"] == "skipped":
                    result["skipped"] += 1
                else:
                    result["failed"] += 1

                msg_blocks.append("\n".join(self._format_detail_lines(detail)))

            result["msg"] = "\n".join(msg_blocks)
            return result

        except RainyunAPIError as e:
            logger.error(f"❌ 服务器检查失败: {e}")
            result["failed"] = result["total"]
            return result

    def _process_server(self, server_id: int, available_points: int) -> Dict:
        """处理单个服务器"""
        detail = {
            "server_id": server_id,
            "action": "skipped",
            "reason": "",
            "points_cost": 0,
            "points_after": available_points,
            "exp_date": "",
            "days_left": 0
        }

        try:
            # 获取服务器详情
            info = self.api.get_server_detail(server_id)
            server_data = info.get("Data", {})
            renew_prices = info.get("RenewPointPrice", {})

            # 解析到期时间（支持多种格式）
            exp_date_raw = server_data.get("ExpDate", "")
            if not exp_date_raw:
                detail["action"] = "failed"
                detail["reason"] = "无法获取到期时间"
                logger.error(f"   ❌ {detail['reason']}")
                return detail

            # 判断是时间戳还是字符串
            if isinstance(exp_date_raw, int):
                # 时间戳格式（秒或毫秒）
                if exp_date_raw > 10000000000:  # 毫秒级时间戳
                    exp_date = datetime.fromtimestamp(exp_date_raw / 1000)
                else:  # 秒级时间戳
                    exp_date = datetime.fromtimestamp(exp_date_raw)
                exp_date_str = exp_date.strftime("%Y-%m-%d %H:%M:%S")
            else:
                # 字符串格式
                exp_date_str = str(exp_date_raw)
                try:
                    exp_date = datetime.strptime(exp_date_str, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    # 尝试其他常见格式
                    try:
                        exp_date = datetime.strptime(exp_date_str, "%Y-%m-%d")
                    except ValueError:
                        detail["action"] = "failed"
                        detail["reason"] = f"无法解析到期时间格式: {exp_date_str}"
                        logger.error(f"   ❌ {detail['reason']}")
                        return detail

            days_left = (exp_date - datetime.now()).days

            detail["exp_date"] = exp_date_str
            detail["days_left"] = days_left

            logger.info(f"   到期时间: {exp_date_str}")
            logger.info(f"   剩余天数: {days_left} 天")

            # 判断是否需要续费
            if days_left > self.threshold_days:
                detail["reason"] = f"剩余 {days_left} 天，暂不续费"
                logger.info(f"   ⏭️  {detail['reason']}")
                return detail

            # 续费黑名单检查：已检查到期时间，但对黑名单中的服务器跳过实际续费
            if str(server_id) in self.renew_blacklist:
                detail["reason"] = f"剩余 {days_left} 天，服务器在续费黑名单中，跳过续费"
                logger.info(f"   ⏭️  {detail['reason']}")
                return detail

            # 获取续费价格
            renew_cost = renew_prices.get(str(self.renew_days))
            if not renew_cost:
                detail["action"] = "failed"
                detail["reason"] = f"无 {self.renew_days} 天续费价格"
                logger.error(f"   ❌ {detail['reason']}")
                return detail

            logger.info(f"   续费价格: {renew_cost} 积分")

            # 检查积分是否足够
            if available_points - renew_cost < self.min_reserve:
                detail["reason"] = (
                    f"积分不足（需 {renew_cost}，剩 {available_points}，"
                    f"需保留 {self.min_reserve}）"
                )
                logger.warning(f"   ⚠️  {detail['reason']}")
                return detail

            # 执行续费
            logger.info("   🔄 开始续费...")
            self.api.renew_server(server_id, self.renew_days)

            detail["action"] = "renewed"
            detail["points_cost"] = renew_cost
            detail["points_after"] = available_points - renew_cost
            detail["reason"] = f"成功续费 {self.renew_days} 天"

            logger.info("   ✅ 续费成功！")
            logger.info(f"   消耗积分: {renew_cost}")
            logger.info(f"   剩余积分: {detail['points_after']}")
            return detail

        except RainyunAPIError as e:
            detail["action"] = "failed"
            detail["reason"] = str(e)
            logger.error(f"   ❌ 续费失败: {e}")
            return detail
        except Exception as e:
            detail["action"] = "failed"
            detail["reason"] = f"未知错误: {str(e)}"
            logger.error(f"   ❌ 处理服务器 {server_id} 时发生异常: {e}")
            logger.error(traceback.format_exc())
            return detail

    @staticmethod
    def _format_detail_lines(detail: Dict) -> List[str]:
        """单个服务器结果的文本行（check_and_renew 摘要与 generate_report 共用）"""
        exp_date = detail.get("exp_date", "")
        days_left = detail.get("days_left", 0)

        lines = [f"服务器 {detail['server_id']}: {detail['reason']}"]
        if detail["action"] == "renewed":
            lines.append(f"到期时间: {exp_date}")
            lines.append(f"消耗积分: {detail['points_cost']}，剩余: {detail['points_after']}")
        elif detail["action"] == "failed":
            if exp_date:
                lines.append(f"到期时间: {exp_date}")
            if days_left > 0:
                lines.append(f"剩余天数: {days_left} 天")
        elif exp_date:
            lines.append(f"到期时间: {exp_date}")
        return lines

    def generate_report(self, result: Dict) -> str:
        """生成续费报告"""
        lines = [
            "  ━━━━━━ 服务器续费报告 ━━━━━━",
            f"  总计: {result['total']} 台",
            f"  ✅ 已续费: {result['renewed']} 台",
            f"  ⏭️  跳过: {result['skipped']} 台",
            f"  ❌ 失败: {result['failed']} 台",
            ""
        ]

        if not result["details"]:
            lines.append("暂无服务器")
            return "\n".join(lines)

        for detail in result["details"]:
            icon = {"renewed": "🟢", "failed": "🔴"}.get(detail["action"], "⚪")
            body = self._format_detail_lines(detail)
            lines.append(f"{icon} {body[0]}")
            for extra in body[1:]:
                lines.append(f"   {extra}")

        return "\n".join(lines)


class BrowserServerManager:
    """服务器自动续费管理（浏览器通道，待实现）

    接口与 ServerManager 保持一致，流程层无需区分通道。
    复用已登录的页面会话，不依赖 API Key。
    """

    def __init__(self, ctx: RuntimeContext, config: dict, renew_blacklist: set = None):
        self.ctx = ctx
        self.renew_days = config.get("renew_days", 7)
        self.threshold_days = config.get("renew_threshold_days", 3)
        self.min_reserve = config.get("min_points_reserve", 5000)
        self.renew_blacklist = renew_blacklist or set()

        logger.info("🔧 服务器管理器初始化成功（浏览器通道）")
        logger.info(f"   续费天数: {self.renew_days} 天")
        logger.info(f"   续费阈值: 剩余 {self.threshold_days} 天时触发")
        logger.info(f"   保留积分: {self.min_reserve} 分")

    def check_and_renew(self) -> Dict:
        """检查所有服务器并自动续费（待实现）"""
        raise NotImplementedError("浏览器续费通道尚未实现")

    def generate_report(self, result: Dict) -> str:
        """生成续费报告（待实现）"""
        raise NotImplementedError("浏览器续费通道尚未实现")


# ===== 功能族 · 雨云页面观察 =====

def _inject_login_hook(driver) -> None:
    """注入网络钩子，记录登录相关接口的响应体，便于定位登录失败原因"""
    try:
        driver.execute_script(
            "if(window.__rainyunResp) return;"
            "window.__rainyunResp=[];"
            "function rec(url,status,body){"
            "try{if(!/login|auth|passport/i.test(url||''))return;"
            "if(window.__rainyunResp.length>=10)return;"
            "window.__rainyunResp.push({url:String(url).slice(0,120),status:status,"
            "body:String(body||'').slice(0,300)});"
            "}catch(e){}}"
            "var f=window.fetch;"
            "if(f){window.fetch=function(){"
            "var a=arguments;"
            "var u=(typeof a[0]==='string')?a[0]:(a[0]&&a[0].url)||'';"
            "return f.apply(this,a).then(function(r){"
            "try{r.clone().text().then(function(t){rec(u,r.status,t);}).catch(function(){});}catch(e){}"
            "return r;});};}"
            "var op=XMLHttpRequest.prototype.open;"
            "var sd=XMLHttpRequest.prototype.send;"
            "XMLHttpRequest.prototype.open=function(m,u){this.__u=u;return op.apply(this,arguments);};"
            "XMLHttpRequest.prototype.send=function(){"
            "var x=this;"
            "x.addEventListener('load',function(){rec(x.__u,x.status,x.responseText);});"
            "return sd.apply(this,arguments);};"
        )
    except Exception as e:
        logger.warning(f"   登录网络钩子注入失败: {e}")


def _login_server_hint(driver) -> str:
    """读取登录接口响应中的错误信息（依赖 _inject_login_hook 注入的钩子）"""
    try:
        items = driver.execute_script("return window.__rainyunResp || [];") or []
    except Exception:
        return ""

    hints = []
    for item in items:
        body = str(item.get("body") or "").strip()
        try:
            data = json.loads(body)
        except Exception:
            data = None

        if isinstance(data, dict):
            parts = []
            for key in ("code", "msg", "message", "error", "errmsg"):
                if data.get(key) not in (None, ""):
                    parts.append(f"{key}={data[key]}")
            inner = data.get("data")
            if isinstance(inner, dict):
                for key in ("msg", "message", "error"):
                    if inner.get(key):
                        parts.append(f"data.{key}={inner[key]}")
            text = ", ".join(parts) if parts else body[:200]
        else:
            text = body[:200]

        if text:
            hints.append(f"[{item.get('status')}] {text}")

    # 去重且保持顺序
    return " | ".join(dict.fromkeys(hints))


def _inject_reward_hook(driver) -> None:
    """注入网络钩子，抓取签到奖励领取接口的请求与响应，并采集 Cap 组件事件，
    便于定位签到失败原因（window.__rainyunReward / window.__capEvents）"""
    try:
        driver.execute_script(
            "if(window.__rainyunReward) return;"
            "window.__rainyunReward=[];"
            "function keep(url,m){"
            "if(/cap\\.|captcha|captcha-|__cf|sentry|analytics/i.test(url||''))return false;"
            "if(/reward|check-?in|sign-?in|earn|point/i.test(url||''))return true;"
            "return /POST|PUT|PATCH/i.test(m||'');}"
            "function rec(item){"
            "try{if(window.__rainyunReward.length>=30)return;"
            "window.__rainyunReward.push(item);}catch(e){}}"
            "var f=window.fetch;"
            "if(f){window.fetch=function(){"
            "var a=arguments;"
            "var u=(typeof a[0]==='string')?a[0]:(a[0]&&a[0].url)||'';"
            "var m=(a[1]&&a[1].method)||(a[0]&&a[0].method)||'GET';"
            "if(!keep(u,m))return f.apply(this,a);"
            "var q=(a[1]&&a[1].body)||'';"
            "var row={method:m,url:String(u).slice(0,160),"
            "req:String(q||'').slice(0,400),status:null,resp:null};"
            "rec(row);"
            "return f.apply(this,a).then(function(r){"
            "try{r.clone().text().then(function(t){row.status=r.status;"
            "row.resp=String(t||'').slice(0,600);}).catch(function(){});}catch(e){}"
            "return r;});};}"
            "var op=XMLHttpRequest.prototype.open;"
            "var sd=XMLHttpRequest.prototype.send;"
            "XMLHttpRequest.prototype.open=function(m,u){this.__rm=m;this.__ru=u;"
            "return op.apply(this,arguments);};"
            "XMLHttpRequest.prototype.send=function(b){"
            "var x=this;"
            "if(!keep(x.__ru,x.__rm))return sd.apply(this,arguments);"
            "var row={method:x.__rm||'GET',url:String(x.__ru||'').slice(0,160),"
            "req:String(b||'').slice(0,400),status:null,resp:null};"
            "rec(row);"
            "x.addEventListener('load',function(){"
            "row.status=x.status;"
            "row.resp=String(x.responseText||'').slice(0,600);});"
            "return sd.apply(this,arguments);};"
            # Cap 组件事件采集：data-state 迁移与 token 出现，供失败取证区分
            # 「PoW 已完成但兑换被拒」与「PoW 未完成」
            "if(window.__capEvents) return;"
            "window.__capEvents=[];"
            "function capRec(type,val){"
            "try{if(window.__capEvents.length>=20)return;"
            "window.__capEvents.push({t:Math.round(performance.now()),type:type,value:val});}"
            "catch(e){}}"
            "var lastState=null,lastTok=-1,seenWidget=false;"
            "setInterval(function(){"
            "try{"
            "var w=document.querySelector('cap-widget');"
            "if(!w){if(seenWidget){seenWidget=false;lastState=null;lastTok=-1;"
            "capRec('widget','removed');}return;}"
            "if(!seenWidget){seenWidget=true;capRec('widget','attached');}"
            "if(!w.shadowRoot)return;"
            "var c=w.shadowRoot.querySelector('.captcha');"
            "var st=c?(c.getAttribute('data-state')||'none'):'no-captcha';"
            "if(st!==lastState){lastState=st;capRec('state',st);}"
            "var i=w.shadowRoot.querySelector('input[name=\"cap-token\"]');"
            "var len=i&&i.value?i.value.length:0;"
            "if(len!==lastTok){lastTok=len;capRec('token',len?('长度'+len):'空');}"
            "}catch(e){}},250);"
        )
    except Exception as e:
        logger.warning(f"   签到网络钩子注入失败: {e}")


def _log_reward_requests(driver) -> None:
    """输出签到接口抓取结果（依赖 _inject_reward_hook 注入的钩子）"""
    try:
        items = driver.execute_script("return window.__rainyunReward || [];") or []
    except Exception as e:
        logger.warning(f"   签到接口抓取读取失败: {e}")
        return

    if not items:
        logger.error("   未捕获到签到相关接口请求")
        return

    logger.error(f"   捕获签到相关接口 {len(items)} 条:")
    for idx, item in enumerate(items, 1):
        logger.error(
            f"     [{idx}] {item.get('method')} {item.get('url')} -> {item.get('status')}"
        )
        if item.get("req"):
            logger.error(f"         请求体: {item.get('req')}")
        if item.get("resp"):
            logger.error(f"         响应体: {item.get('resp')}")


def classify_checkin_button(text: str) -> str:
    """把签到入口按钮文案归类，用于判定是否可点击、是否已完成。

    返回：
      claim   —— 尚未签到，需要点击
      done    —— 已完成，不再点击
      blocked —— 需绑定/实名等前置条件，不可签到
      empty   —— 文案为空，无法判断（不得判为成功）
      unknown —— 无法识别的文案（不得判为成功）
    """
    normalized = (text or "").strip()
    if not normalized:
        return "empty"
    if any(k in normalized for k in DONE_KEYWORDS):
        return "done"
    # 必须早于 claim：这类文案含「签到」，否则会被误判为可点击
    if any(k in normalized for k in BLOCKED_KEYWORDS):
        return "blocked"
    if any(k in normalized for k in CLAIM_KEYWORDS):
        return "claim"
    return "unknown"


# 积分节点定位：既含「分」又含数字，避免命中「积分」这类无数字的纯标题
POINTS_TEXT_JS = (
    "const hs=Array.from(document.querySelectorAll('h3'));"
    "for(const h of hs){const t=h.innerText||'';"
    "if(/分/.test(t)&&/\\d/.test(t))return t;}"
    "return '';"
)


def _read_points_text(driver) -> str:
    """读取页面积分节点文本（形如 "43,284 分  提现¥"），读不到返回空串"""
    try:
        return driver.execute_script(POINTS_TEXT_JS) or ""
    except Exception:
        return ""


def read_points_page(ctx: RuntimeContext, *, navigate: bool = False) -> int:
    """功能族 · 页面读积分：navigate=True 先跳转赚取积分页并等渲染，False 直接读当前页

    两种模式共用同一套取文本与解析口径。读取失败统一返回 -1，
    以便与「真的读到 0 分」区分（下游以 > 0 判定有效性）。

    navigate=False 时不打日志：签到结果轮询会高频调用，避免刷屏。
    """
    if navigate:
        logger.info("=" * 60)
        logger.info(f"🌐 访问赚取积分页: {URL_EARN}")
        ctx.driver.get(URL_EARN)
        ctx.driver.implicitly_wait(5)
        logger.info(f"   当前页面URL: {ctx.driver.current_url}")
        logger.info(f"   当前页面标题: {ctx.driver.title}")

        # 积分数字由接口返回后渲染，元素出现时文本可能仍是空串，等文本真正含数字再取值
        try:
            ctx.wait.until(lambda d: re.findall(r'\d+', _read_points_text(d)))
        except TimeoutException:
            logger.warning("⚠️  积分数字未在超时内渲染")
            return -1

    raw = _read_points_text(ctx.driver)
    digits = re.findall(r'\d+', raw)
    if not digits:
        return -1

    current_points = int("".join(digits))
    if navigate:
        rate = ctx.config.get("points_to_cny_rate") or 2000
        logger.info(f"💰 当前积分: {current_points} （约 {current_points / rate:.2f} 元）")
    return current_points


def _pick_message(resp: str) -> str:
    """从接口响应里取出 message 字段，取不到返回空串"""
    try:
        data = json.loads(resp)
        if isinstance(data, dict):
            return str(data.get("message") or data.get("msg") or "")
    except Exception:
        pass
    m = re.search(r'"(?:message|msg)"\s*:\s*"([^"]*)"', resp)
    return m.group(1) if m else ""


def _check_reward_api(driver):
    """从抓取到的领取接口响应里读结论，返回 (state, reason) 或 None

    服务端响应比 DOM 与 toast 都可靠：前端在领取失败时不会刷新状态，
    若只等 DOM 变化，会一直空等到超时。
    """
    try:
        items = driver.execute_script("return window.__rainyunReward || [];") or []
    except Exception:
        return None
    for item in reversed(items):
        url = str(item.get("url") or "")
        if "reward/tasks" not in url or str(item.get("method") or "").upper() != "POST":
            continue
        status = item.get("status")
        resp = str(item.get("resp") or "")
        # 优先按业务码判断，业务码缺失时退回 HTTP 状态码
        if "30107" in resp:
            return "rejected", f"接口返回 30107（{_pick_message(resp) or '今日奖励已被领取'}）"
        # CSRF Token 与会话不匹配（常见于复用旧 Cookie 缓存快照），单独成档以便清缓存回退密码登录
        if "10012" in resp or "csrf" in resp.lower():
            return "csrf", f"接口返回 {status}（{_pick_message(resp) or 'CSRFToken 验证失败'}）"
        if status == 200 and '"code":200' in resp.replace(" ", ""):
            return "success", "接口返回 200（领取成功）"
        if status and int(status) >= 400:
            return "rejected", f"接口返回 {status}（{_pick_message(resp) or '领取被拒绝'}）"
    return None


def wait_sign_in_result(ctx: RuntimeContext, points_before: int = -1) -> dict:
    """等待签到结果（页面状态观察，不做重试决策），并在轮询过程中持续采集页面提示

    判定信号（按优先级，结果不限于成功，也含拒绝 / 受限 / 前置条件）：
    1. 领取接口响应（_check_reward_api，最可靠）
    2. 页面 toast 提示（已签到 / 领取成功 / 已领取过 / 网络受限）
    3. 弹窗标题（今日已签到 / 绑定实名前置条件）
    4. 签到卡片 badge 变为完成态
    5. 积分较签到前实际增加（硬证据）

    页面提示（toast）只存活数秒，必须在每轮轮询里采集并累积去重；
    若只在最终判失败时读取一次，提示早已消失，无法判断服务端拒绝原因。

    返回 dict：
      state     —— success / already / rejected / blocked / ip_limited / failed
                   rejected 表示服务端明确拒绝发放（如「今天的签到奖励已经领取过了」），
                   但无法区分是该账号自身已领还是当前网络/环境已被占用，故单独成一档，
                   结论不可再变，无需重试
      reason    —— 判定依据
      toasts    —— 轮询期间采集到的全部提示文本
      snapshot  —— 结束时的页面状态快照
    """
    seen_toasts = []
    state = {"state": "failed", "reason": ""}
    # 积分读取需要执行 JS，按轮次节流，避免每 0.5 秒一次拖慢轮询
    poll_count = {"n": 0}
    # 迟到验证码：网络较慢时组件可能在初次求解窗口之后才出现，
    # 若不持续检测，整个确认窗口都会在「等待一个永远不会完成的请求」中空耗
    late_cap = {"clicks": 0}

    # 提示文案里能直接读出结论的关键字
    ALREADY_TOAST = ("今日已签到", "今天已签到", "已签到过")
    SUCCESS_TOAST = ("签到成功", "领取成功", "已领取")
    # 服务端明确拒绝发放：今日奖励已被领走，但归属（本账号 / 当前网络）不确定
    REJECTED_TOAST = ("已经领取过了", "已领取过", "领取过了", "明天再来", "已被领取")
    # 用组合词而非单字匹配，避免「操作频繁」之类提示被误判成网络受限
    LIMIT_TOAST = ("同一IP", "同一网络", "同一设备", "IP地址", "当前网络",
                   "网络环境", "请求频繁", "操作频繁", "频率限制", "访问受限")

    def _snapshot(driver):
        return driver.execute_script(
            "const out={};"
            "const b=document.querySelector('button.daily-check-in-task .badge');"
            "out.badge=b?b.innerText.trim():null;"
            "const t=document.querySelector('.daily-check-in__title');"
            "out.title=t?t.innerText.trim():null;"
            "const s=document.querySelector('.daily-check-in__status');"
            "out.status=s?s.innerText.trim():null;"
            "const ts=[];"
            "document.querySelectorAll('.toast-body,.toast,.alert,.b-toast,.notification,"
            ".el-message,[role=\"alert\"],.swal2-html-container')"
            ".forEach(function(n){const x=(n.innerText||'').trim();if(x)ts.push(x);});"
            "out.toast=ts.length?ts.join(' | '):null;"
            "return out;"
        ) or {}

    def _collect_toasts(snap):
        """累积本轮可见提示，返回本轮新出现的提示列表"""
        fresh = []
        raw = snap.get("toast")
        if not raw:
            return fresh
        for piece in raw.split(" | "):
            piece = piece.strip()
            if piece and piece not in seen_toasts:
                seen_toasts.append(piece)
                fresh.append(piece)
                logger.info(f"   页面提示: {piece}")
        return fresh

    def _try_late_captcha(driver):
        """检测并处理迟到的验证码组件

        只在组件处于「尚未开始求解」（无 data-state 或 error）时才补点击：
        已在 verifying/done 的组件重复点击会打断求解甚至重复提交。
        """
        if late_cap["clicks"] >= 2:
            return None
        try:
            st = driver.execute_script(
                "const w=document.querySelector('cap-widget');"
                "if(!w) return 'none';"
                "if(!w.shadowRoot) return 'pending';"
                "const c=w.shadowRoot.querySelector('.captcha');"
                "if(!c) return 'none';"
                "const s=c.getAttribute('data-state')||'';"
                "if(s==='verifying'||s==='done') return s;"
                "const t=w.shadowRoot.querySelector('.captcha-trigger');"
                "if(!t) return s||'pending';"
                "if(t.hasAttribute('disabled')) return 'disabled';"
                "t.click();"
                "return 'clicked';"
            )
        except Exception:
            return None

        if st == "clicked":
            late_cap["clicks"] += 1
            logger.info(f"   检测到迟到的验证码组件，已补点击（第 {late_cap['clicks']} 次）")
        return st

    def _poll(driver):
        snap = _snapshot(driver)
        fresh = _collect_toasts(snap)
        badge = (snap.get("badge") or "").strip()
        title = (snap.get("title") or "").strip()
        status = (snap.get("status") or "").strip()

        # 接口响应最可靠：服务端已明确答复时不必再等 DOM 刷新
        api_result = _check_reward_api(driver)
        if api_result:
            state.update(state=api_result[0], reason=api_result[1])
            return True

        # 提示优先：服务端的明确结论比 DOM 更可靠
        for text in fresh:
            if any(k in text for k in ALREADY_TOAST):
                state.update(state="already", reason=f"页面提示 [{text}]")
                return True
        for text in fresh:
            if any(k in text for k in REJECTED_TOAST):
                state.update(state="rejected", reason=f"页面提示 [{text}]")
                return True
        for text in fresh:
            if any(k in text for k in SUCCESS_TOAST):
                state.update(state="success", reason=f"页面提示 [{text}]")
                return True
        for text in fresh:
            if any(k in text for k in LIMIT_TOAST):
                state.update(state="ip_limited", reason=f"页面提示 [{text}]")
                return True

        # 绑定/实名等前置条件只体现在弹窗标题，此时 Cap 组件根本不会加载，
        # 继续空等只会白耗整个确认窗口，需立即结束
        if any(k in title for k in ("绑定", "实名")):
            state.update(state="blocked", reason=f"弹窗标题 [{title}]")
            return True

        if classify_checkin_button(badge) == "done":
            state.update(state="success", reason=f"入口文案 [{badge}]")
            return True
        if "今日已签到" in title:
            state.update(state="already", reason=f"弹窗标题 [{title}]")
            return True
        if "已领取" in status:
            state.update(state="success", reason=f"弹窗状态 [{status}]")
            return True

        # 积分实际增加是服务端确实发放的硬证据，可覆盖前端未刷新的情况
        # 此处不跳转、不打日志，直接读当前页（navigate=False）
        poll_count["n"] += 1
        if points_before > 0 and poll_count["n"] % 4 == 0:
            current = read_points_page(ctx, navigate=False)
            if current > points_before:
                state.update(state="success", reason=f"积分 {points_before} -> {current}")
                return True

        # 每 6 轮（约 3 秒）检查一次是否有迟到的验证码需要补点
        if poll_count["n"] % 6 == 0:
            _try_late_captcha(driver)
        return False

    try:
        # Cap 求解本身可能耗时较久，此处独立放宽到 60 秒，避免过早判失败
        WebDriverWait(ctx.driver, 60).until(_poll)
    except TimeoutException:
        pass

    # 超时后再采集一次，避免最后几秒弹出的提示被漏掉
    snap = {}
    try:
        snap = _snapshot(ctx.driver)
        _collect_toasts(snap)
    except Exception:
        pass

    result = {
        "state": state["state"],
        "reason": state["reason"],
        "toasts": list(seen_toasts),
        "snapshot": snap,
    }
    if result["state"] == "failed":
        logger.error(f"   签到状态快照: {snap}")
        if seen_toasts:
            logger.error(f"   轮询期间页面提示: {' | '.join(seen_toasts)}")
    return result


def pick_reward_button(ctx: RuntimeContext, timeout: int = 15):
    """定位签到弹窗里的奖励按钮，返回 (元素, 是否命中配置档位)

    按配置 daily_reward 对应的关键词（去空格后包含匹配）：
    points → 500积分；lottery → 抽奖券/抽奖。匹配不到时回退弹窗内
    首个可用奖励按钮，使站点调整文案或档位时不至于直接失败。
    按钮文字可能晚于按钮出现，故持续轮询到截止时间，只有始终匹配不到才回退。
    """
    deadline = time.time() + timeout
    fallback = None
    seen_texts = []
    reward_choice = ctx.config.get("daily_reward", "points")
    if reward_choice not in SIGNIN_REWARD_KEYWORDS:
        reward_choice = "points"
    keywords = SIGNIN_REWARD_KEYWORDS[reward_choice]
    reward_label = SIGNIN_REWARD_LABELS[reward_choice]
    while time.time() < deadline:
        try:
            buttons = ctx.driver.find_elements(
                By.CSS_SELECTOR, "button.daily-check-in__reward")
        except Exception:
            buttons = []
        current_texts = []
        for btn in buttons:
            try:
                if not btn.is_displayed() or not btn.is_enabled():
                    continue
                raw = btn.text or ""
                text = raw.replace(" ", "")
                current_texts.append(raw.strip())
                if any(k in text for k in keywords):
                    return btn, True
                if fallback is None:
                    fallback = btn
            except Exception:
                continue
        if current_texts:
            seen_texts = current_texts
        time.sleep(0.5)
    if fallback is not None:
        logger.info(
            f"   未匹配到「{reward_label}」，弹窗按钮文字: "
            f"{' | '.join(seen_texts) if seen_texts else '（文字为空）'}"
        )
        return fallback, False
    return None, False


# ===== 功能族 · 报告与通知 =====

def generate_summary_report(results: List[AccountResult], config: dict) -> str:
    """生成汇总报告

    Args:
        results: 所有账号的执行结果
        config: 配置字典

    Returns:
        汇总报告文本
    """
    lines = []
    lines.append("=" * 60)
    lines.append("📊 雨云签到任务执行报告")
    lines.append("=" * 60)

    # 统计信息
    total = len(results)
    success = sum(1 for r in results if r.is_success())
    failed = total - success
    # 今日已签到的账号本次没有新发放，单独统计以免与「本次新领取」混淆
    already_done = sum(1 for r in results if r.is_success() and r.already_done)
    newly_signed = success - already_done

    lines.append(f"\n📈 总体统计:")
    lines.append(f"  总账号数: {total}")
    lines.append(f"  ✅ 成功: {success}")
    if already_done:
        lines.append(f"    ├ 本次新领取: {newly_signed}")
        lines.append(f"    └ 今日已签到: {already_done}")
    lines.append(f"  ❌ 失败: {failed}")

    # 积分统计：读取失败的账号该字段为 0，若直接求和会把总数严重拉低，
    # 因此签到前 / 签到后各自独立过滤样本，互不牵连（签到后读失败不应丢掉签到前的值）
    before_vals = [r.points_before for r in results if r.points_before > 0]
    after_vals = [r.points_after for r in results if r.points_after > 0]
    total_points_before = sum(before_vals)
    total_points_after = sum(after_vals)
    total_earned = sum(r.points_earned for r in results if r.points_earned > 0)

    if before_vals or after_vals:
        lines.append(
            f"\n💰 积分统计（签到前 {len(before_vals)} 个 / 签到后 {len(after_vals)} 个账号有数据）:"
        )
        lines.append(f"  签到前总积分: {total_points_before}")
        lines.append(f"  签到后总积分: {total_points_after}")
        lines.append(f"  本次获得: {total_earned} 分")
        lines.append(f"  约合人民币: {total_points_after / (config.get('points_to_cny_rate') or 2000):.2f} 元")

    # 各账号详情
    lines.append(f"\n📋 各账号详情:")
    lines.append("-" * 60)

    for idx, result in enumerate(results, 1):
        lines.append(f"\n【账号 {idx}】 {result.username}")
        lines.append(f"  代理: {result.proxy_used or '直连'}")

        retry_tag = f"（重跑 {result.retry_count} 轮后成功）" if result.retry_count > 0 else ""
        if result.is_success():
            if result.already_done:
                lines.append(f"  状态: ✅ 今日已签到（本次无新增）{retry_tag}")
            else:
                lines.append(f"  状态: ✅ 成功{retry_tag}")
            if result.points_after > 0:
                # 读取失败一侧为 -1 或 0，直接拼接会显示成 "-1 → 43284" 这类无效数据
                if result.points_before > 0:
                    lines.append(f"  积分: {result.points_before} → {result.points_after} (+{result.points_earned})")
                else:
                    lines.append(f"  积分: 签到前未读到 → {result.points_after}")
        else:
            retry_tag = f"（已重跑 {result.retry_count} 轮）" if result.retry_count > 0 else ""
            lines.append(f"  状态: ❌ 失败{retry_tag}")
            lines.append(f"  原因: {result.error_msg}")

        # 续费独立于签到结果，失败账号同样可能已完成续费，需一并展示
        if result.auto_renew_enabled:
            lines.append("  自动续费: ✅ 已启用")
            if result.renew_summary:
                for line in result.renew_summary.splitlines():
                    lines.append(f"    {line}")
        else:
            lines.append("  自动续费: ⏭️  未启用")

        # 提现同样独立于签到结果
        if result.withdraw_enabled:
            lines.append("  自动提现: ✅ 已启用")
            if result.withdraw_summary:
                for line in result.withdraw_summary.splitlines():
                    lines.append(f"    {line}")
        else:
            lines.append("  自动提现: ⏭️  未启用")

    lines.append("\n" + "=" * 20)
    lines.append(f"📅 执行时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("=" * 20)

    return "\n".join(lines)


def send_notification(title: str, content: str):
    """发送通知（优先青龙 QLAPI，非青龙环境本地输出兜底）

    Args:
        title: 通知标题
        content: 通知内容
    """
    try:
        # QLAPI 由青龙面板运行环境注入，无需在本文件中定义或导入；
        # 非青龙环境（如本地直接运行）下 QLAPI 未定义会抛 NameError，进入下方本地输出兜底。
        try:
            print(QLAPI.notify(title, content))
            logger.info("✅ 通知已发送（青龙面板notify）")
            return
        except (ImportError, NameError):
            pass

        # 非青龙环境：本地输出日志
        logger.info("=" * 60)
        logger.info("📬 执行结果通知:")
        logger.info("-" * 60)
        logger.info(content)
        logger.info("=" * 60)
        logger.info("💡 提示: 如需推送通知，请在青龙面板配置通知渠道")

    except Exception as e:
        logger.warning(f"⚠️  发送通知失败: {e}")


# ------------------------------
# 流程族（拥有顺序与失败策略）
# ------------------------------

def do_login(ctx: RuntimeContext, username: str, password: str) -> bool:
    """流程族 · 登录流程：填表 → 提交 → 验证码处理（Cap）→ 确认跳转

    失败策略：返回 False，由账号流程决定是否重试。
    """
    try:
        logger.info("=" * 60)
        logger.info("⏳ 发起登录请求")
        logger.info(f"🌐 访问雨云登录页: {URL_LOGIN}")

        ctx.driver.get(URL_LOGIN)
        logger.info(f"   当前页面标题: {ctx.driver.title}")
        logger.info(f"   当前页面URL: {ctx.driver.current_url}")

        # 已是登录态时（如 Cookie 判定回退后实际仍有效），登录页会自动跳到控制台，
        # 此时登录表单永远不会出现，直接按登录成功处理，避免等表单超时误报失败
        redirect_deadline = time.time() + 3
        while time.time() < redirect_deadline:
            if "/auth/login" not in ctx.driver.current_url:
                break
            if ctx.driver.find_elements(By.NAME, "login-field"):
                break
            time.sleep(0.3)
        if "/auth/login" not in ctx.driver.current_url and "dashboard" in ctx.driver.current_url:
            logger.info("✅ 已处于登录态（自动跳转控制台），无需重复登录")
            return True

        logger.info("⏳ 等待登录表单元素加载...")
        username_elem = ctx.wait.until(EC.visibility_of_element_located((By.NAME, "login-field")))
        password_elem = ctx.wait.until(EC.visibility_of_element_located((By.NAME, "login-password")))
        login_btn = ctx.wait.until(EC.element_to_be_clickable((By.XPATH, "//button[@type='submit' and contains(., '登')]")))

        # 在提交登录前注入网络钩子，捕获登录接口的响应体
        _inject_login_hook(ctx.driver)

        logger.info("✅ 登录表单元素加载完成")
        logger.info("📝 输入账号密码")
        username_elem.send_keys(username)
        password_elem.send_keys(password)

        logger.info("🖱️  点击登录按钮")
        login_btn.click()
        logger.info("⏳ 正在登录中，耗时较长请稍等……")

        # 同时观察 Cap 验证码是否出现，以及 URL 是否已离开登录页
        logger.info("🔍 检查是否触发登录验证码...")
        cap_shown = False
        deadline = time.time() + ctx.config["timeout"]
        while time.time() < deadline:
            if ctx.driver.find_elements(By.CSS_SELECTOR, "cap-widget"):
                cap_shown = True
                break
            if "/auth/login" not in ctx.driver.current_url:
                break
            time.sleep(0.5)

        if cap_shown:
            logger.warning("⚠️  触发 Cap 人机验证！")
            if not solve_cap_captcha(ctx):
                logger.error("❌ Cap 人机验证处理失败")
                return False
            logger.info("✅ Cap 人机验证处理成功")
            # 部分场景验证通过后仍需点弹窗确认，找不到则交给后续重新提交
            ok_clicked = ctx.driver.execute_script(
                "const btns=Array.from(document.querySelectorAll('button'));"
                "const t=btns.find(function(b){"
                "const x=(b.innerText||'').trim();"
                "const r=b.getBoundingClientRect();"
                "return (x==='OK'||x==='确定'||x==='确认')&&!b.disabled&&r.width>0&&r.height>0;});"
                "if(t){t.click();return true;} return false;"
            )
            if ok_clicked:
                logger.info("   已点击人机验证弹窗确认按钮")
        else:
            logger.info("✅ 未触发登录验证码")

        # 等待跳转完成，URL 离开登录页即视为已提交
        logger.info("⏳ 等待页面跳转...")
        jump_deadline = time.time() + 10
        while time.time() < jump_deadline and "/auth/login" in ctx.driver.current_url:
            time.sleep(0.5)

        # 仍停留在登录页时重新提交一次，兼容前端未接收点击的情况
        if "/auth/login" in ctx.driver.current_url:
            logger.warning("⚠️  仍在登录页，尝试重新点击登录按钮...")
            try:
                ctx.driver.find_element(
                    By.XPATH, "//button[@type='submit' and contains(., '登')]"
                ).click()
                re_deadline = time.time() + 10
                while time.time() < re_deadline and "/auth/login" in ctx.driver.current_url:
                    time.sleep(0.5)
            except Exception as e:
                logger.warning(f"   重新点击登录按钮失败: {e}")

        # 验证登录状态
        current_url = ctx.driver.current_url
        logger.info(f"   跳转后URL: {current_url}")
        logger.info(f"   当前页面标题: {ctx.driver.title}")

        if "dashboard" not in current_url:
            logger.error("❌ 登录失败！未跳转到控制台页面")
            logger.error(f"   当前URL: {current_url}")
            logger.error(f"   服务端响应: {_login_server_hint(ctx.driver) or '（未捕获到登录接口响应）'}")
            return False

        # 获取用户名
        try:
            user_elem = ctx.driver.find_element(By.XPATH, '//*[@id="app"]/div[1]/nav/div[1]/ul/div[6]/li/a/div/div/p')
            user_name = user_elem.text.strip()
            logger.info(f"✅ 账号登录成功: {user_name}")
        except Exception:
            logger.info("✅ 登录成功！")

        return True

    except TimeoutException:
        logger.error("❌ 页面加载超时！")
        logger.error("   可能原因：")
        logger.error("   1. 网络连接问题")
        logger.error("   2. 页面加载时间过长，请尝试增加 timeout 配置")
        logger.error("   3. 雨云服务器响应慢")
        return False
    except Exception as e:
        logger.error(f"❌ 登录异常: {e}", exc_info=True)
        return False


def do_sign_in(ctx: RuntimeContext, points_before: int = -1, max_retries: int = 0) -> dict:
    """流程族 · 签到流程：进入赚取积分页 → 选奖励 → Cap 人机验证 → 确认结果

    失败策略：只重试「结果无法确认」这类可通过重跑解决的失败；
    需绑定/实名、网络受限属于确定性失败，重试只会重复消耗时间。
    返回 dict：success / already_done / retryable / msg
    """
    outcome = {"success": False, "already_done": False, "retryable": True, "msg": ""}
    attempt = 0
    while True:
        outcome = _do_sign_in_once(ctx, points_before)
        if outcome["success"]:
            return outcome
        if not outcome.get("retryable", False):
            return outcome
        if attempt >= max_retries:
            return outcome
        attempt += 1
        logger.warning(f"🔁 签到未确认成功，开始第 {attempt}/{max_retries} 次重试")
        time.sleep(3)


def _do_sign_in_once(ctx: RuntimeContext, points_before: int = -1) -> dict:
    """执行一次签到（适配新版：选择今日奖励 + Cap 人机验证）

    返回 dict：success / already_done / retryable / msg
    """
    outcome = {"success": False, "already_done": False, "retryable": True, "msg": ""}
    try:
        logger.info("=" * 60)
        logger.info(f"🌐 访问赚取积分页: {URL_EARN}")
        # 页面加载超时单独捕获，避免与下方「签到元素定位超时」混为一谈
        try:
            ctx.driver.get(URL_EARN)
        except TimeoutException:
            logger.error("❌ 签到页加载超时（页面未在超时内加载完成）")
            logger.error(f"   当前页面URL: {ctx.driver.current_url}")
            logger.error(f"   当前页面标题: {ctx.driver.title}")
            outcome["msg"] = "签到页加载超时"
            return outcome
        ctx.driver.implicitly_wait(5)

        logger.info(f"   当前页面URL: {ctx.driver.current_url}")
        logger.info(f"   当前页面标题: {ctx.driver.title}")

        # 注入签到接口抓取钩子（页面加载后注入，避免刷新丢失）
        _inject_reward_hook(ctx.driver)

        # 查找每日签到卡片按钮
        logger.info("🔍 查找每日签到按钮...")
        try:
            sign_btn = ctx.wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button.daily-check-in-task"))
            )
            badge = sign_btn.find_element(By.CSS_SELECTOR, ".badge")
            status_text = badge.text.strip()
            kind = classify_checkin_button(status_text)

            logger.info(f"📌 签到状态: [{status_text}] -> 判定: {kind}")

            # 文案为空/无法识别时不得当作已签到：否则未领取会被永久掩盖且不再重试
            if kind in ("empty", "unknown"):
                logger.error(f"❌ 签到入口文案无法识别（{kind}），不判定为成功")
                outcome["msg"] = "签到按钮文本为空" if kind == "empty" else "签到按钮文案无法识别"
                return outcome

            # 需绑定/实名等账号侧条件未满足：点击只会弹提示，无法通过签到解决
            if kind == "blocked":
                logger.error(f"❌ 签到入口显示「{status_text}」，需先完成绑定或实名认证")
                outcome["msg"] = f"账号状态为「{status_text}」，需先完成绑定或实名认证"
                outcome["retryable"] = False
                return outcome

            if kind == "done":
                logger.info(f"📌 {status_text}，今日已签到")
                outcome.update(success=True, already_done=True, msg="今日已签到")
                return outcome

            logger.info("🎯 点击每日签到，打开奖励选择弹窗")
            ctx.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", sign_btn)
            sign_btn.click()

            # 选择今日奖励：按 daily_reward 配置匹配，匹配不到则回退首个可用奖励，
            # 避免站点调整文案或档位后直接超时失败
            logger.info("⏳ 等待奖励选择弹窗...")
            reward_btn, reward_matched = pick_reward_button(ctx)
            if reward_btn is None:
                logger.error("❌ 签到弹窗里没有可用的奖励按钮")
                outcome["msg"] = "签到弹窗里没有可用的奖励按钮"
                return outcome
            reward_label = SIGNIN_REWARD_LABELS.get(ctx.config.get("daily_reward", "points"), SIGNIN_REWARD_LABELS["points"])
            logger.info(f"🎁 选择奖励: {reward_label if reward_matched else '回退首个可用档位'}")
            reward_btn.click()

            # 处理 Cap 人机验证
            logger.info("⚠️  触发人机验证")
            if not solve_cap_captcha(ctx):
                logger.error("❌ 人机验证失败")
                outcome["msg"] = "人机验证失败"
                # 人机验证失败多为求解/渲染抖动，属于结果不确定类失败，纳入内层重试与账号级重跑
                outcome["retryable"] = True
                return outcome

            # 等待签到结果
            logger.info("⏳ 等待签到结果...")
            result = wait_sign_in_result(ctx, points_before)
            if result["state"] in ("success", "already"):
                if result["state"] == "already":
                    outcome["already_done"] = True
                    logger.info(f"✅ 今日已签到（{result['reason']}）")
                else:
                    logger.info(f"✅ 签到奖励领取成功（{result['reason']}）")
                outcome["success"] = True
                outcome["msg"] = result["reason"]
                return outcome

            # 以下为失败分支，输出取证信息便于定位
            logger.error(f"❌ 签到结果确认失败（{result['reason'] or '状态未变更'}）")
            if result["state"] == "blocked":
                outcome["msg"] = f"签到前需完成前置条件: {result['reason']}"
                outcome["retryable"] = False
            elif result["state"] == "rejected":
                # 服务端明确拒绝发放（今日奖励已被领取），结论不会再变，重试无意义
                outcome["msg"] = f"服务端拒绝发放: {result['reason']}"
                outcome["retryable"] = False
            elif result["state"] == "csrf":
                # 会话 CSRF Token 不匹配（多为旧 Cookie 缓存快照）：原会话内重试无意义，
                # 交由账号流程清缓存并回退账号密码登录后重签一次
                outcome["msg"] = f"CSRFToken 验证失败: {result['reason']}"
                outcome["retryable"] = False
                outcome["csrf"] = True
            elif result["state"] == "ip_limited":
                # 服务端按出口 IP 限制，同一网络重试不会成功
                outcome["msg"] = f"当前网络受限: {result['reason']}"
                outcome["retryable"] = False
            else:
                outcome["msg"] = f"签到未确认生效（{result['reason'] or '状态未变更'}）"

            # 输出签到接口请求/响应，定位领取是否真正发出及服务端返回
            _log_reward_requests(ctx.driver)
            _log_cap_events(ctx.driver)
            return outcome

        except TimeoutException:
            logger.error("❌ 签到元素定位超时（页面结构可能再次变化）")
            outcome["msg"] = "签到元素定位超时"
            return outcome

    except Exception as e:
        logger.error(f"❌ 签到异常: {e}", exc_info=True)
        outcome["msg"] = f"签到异常: {str(e)[:50]}"
        return outcome


def query_points(ctx: RuntimeContext, api: Optional[RainyunAPI], *, after: bool = False, previous: int = 0, already_done: bool = False) -> int:
    """流程族 · 积分查询路由：signin_getpoints_by_api 决定走 API 或页面识别

    API / 本地的选择属于流程决策；after=True 表示签到后查询，
    API 模式先延时 60 秒等待后台缓存刷新（今日已签到则无新发放，跳过延时）；
    previous 为签到前积分，用于计算本次获得。
    """
    config = ctx.config
    rate = config.get("points_to_cny_rate") or 2000

    if config["signin_getpoints_by_api"]:
        if api is None:
            logger.warning("⚠️  已开启 API 查积分但未配置 API Key，积分将显示为 0")
            return 0
        try:
            if after and not already_done:
                logger.info("⏳ 签到完成后延时 1 分钟 等待后台服务器缓存更新！")
                time.sleep(60)
            logger.info("🔍 正在获取当前积分...")
            points = api.get_user_points()
            if after:
                logger.info(f"💰 当前积分: {points} (本次获得 {points - previous} 分)")
                logger.info(f"💵 约合人民币: {points / rate:.2f} 元")
            else:
                logger.info(f"💰 当前积分: {points} （约 {points / rate:.2f} 元）")
            return points
        except Exception as e:
            logger.warning(f"⚠️  获取当前积分失败: {e}")
            return 0

    logger.info("🔍 正在获取当前积分...")
    return read_points_page(ctx, navigate=True)


def execute_auto_renew(account: Account, config: dict,
                       api: RainyunAPI = None, ctx: RuntimeContext = None) -> str:
    """流程族 · 续费流程：按配置选定通道路由，委托对应管理器检查并续费

    通道由 renew_channel 显式指定（api / browser），不做静默择优；
    api 通道缺 API Key 时回退浏览器通道，并明确提示该通道暂未实现。

    Returns:
        续费结果摘要
    """
    logger.info("=" * 60)
    logger.info("🔄 开始执行自动续费检查")

    channel = str(config.get("renew_channel", "api")).strip().lower()
    if channel not in ("api", "browser"):
        logger.warning(f"⚠️  未知续费通道 {channel}，按 api 处理")
        channel = "api"

    try:
        if channel == "api" and api is not None:
            manager = ServerManager(api, config, account.renew_blacklist)
        else:
            if channel == "api":
                logger.warning("⚠️  续费通道为 api 但未配置 API Key，回退到浏览器续费通道")
            manager = BrowserServerManager(ctx, config, account.renew_blacklist)

        result = manager.check_and_renew()
        report = manager.generate_report(result)

        logger.info("\n" + report)

        # 生成简短摘要
        summary_lines = [
            f"续费: {result['renewed']} 台成功, {result['skipped']} 台跳过, {result['failed']} 台失败"
        ]
        if result["msg"]:
            summary_lines.extend(result["msg"].splitlines())
        return "\n".join(summary_lines)

    except NotImplementedError as e:
        # 浏览器通道为预留实现，属预期未完成状态，无需打印堆栈
        logger.warning(f"⚠️  {e}")
        return f"跳过续费: {e}"

    except Exception as e:
        logger.error(f"❌ 自动续费失败: {e}", exc_info=True)
        return f"续费失败: {str(e)}"


def _browser_api_post(ctx: RuntimeContext, path: str, payload: dict) -> dict:
    """功能族 · 浏览器会话内 POST 接口（带 Cookie 与 X-CSRF-Token，不依赖 API Key）

    请求脚本照参考项目 Adamcssy19 的 api_post 实现；Selenium 没有 DrissionPage 的
    run_js 可直接等待 promise，故外层用 execute_async_script 包装。

    Returns:
        {"status": HTTP 状态码（-1 表示请求异常）, "body": 解析后的 JSON 或文本}
    """
    base_url = str(ctx.config.get("api_base_url") or "https://api.v2.rainyun.com").rstrip("/")
    url = f"{base_url}{path}"
    if "app.rainyun.com" not in (ctx.driver.current_url or ""):
        ctx.driver.get(URL_EARN)
        time.sleep(1)

    script = """
        var done = arguments[arguments.length - 1];
        var url = arguments[0];
        var payload = arguments[1];
        (async () => {
            try {
                const csrf = (document.cookie.match(/X-CSRF-Token=([^;]+)/)||[])[1] || '';
                const r = await fetch(url, {
                    method:'POST', credentials:'include',
                    headers: {'content-type':'application/json','X-CSRF-Token':csrf},
                    body: JSON.stringify(payload)
                });
                const t = await r.text();
                try { done({status: r.status, body: JSON.parse(t)}); }
                catch(e) { done({status: r.status, body: t}); }
            } catch(e) { done({status: -1, body: String(e)}); }
        })();
    """
    try:
        return ctx.driver.execute_async_script(script, url, payload or {}) or {
            "status": -1, "body": "空响应"
        }
    except Exception as e:
        return {"status": -1, "body": str(e)}


def execute_withdraw(ctx: RuntimeContext, api: RainyunAPI = None) -> str:
    """流程族 · 自动提现：续费之后用剩余积分提交提现申请

    提现请求照参考项目 Adamcssy19：浏览器会话内 fetch（Cookie + X-CSRF-Token），
    不走开放 API；积分读取复用本项目 query_points（按 signin_getpoints_by_api 路由）。
    失败只记日志不影响主流程。
    保护：当前积分需达到 withdraw_min_points，且提现后余额不得低于 min_points_reserve。
    """
    logger.info("=" * 60)
    logger.info("💸 开始执行自动提现检查")

    config = ctx.config
    points = int(config.get("withdraw_points", 60000))
    min_points = int(config.get("withdraw_min_points", 60000))
    reserve = int(config.get("min_points_reserve", 5000))
    target = config.get("withdraw_target", "alipay")

    try:
        # 当前积分（续费后的最新余额）
        current = query_points(ctx, api)
        if current <= 0:
            msg = f"积分读取失败或为 0（{current}），跳过提现"
            logger.warning(f"⚠️  {msg}")
            return f"提现跳过: {msg}"

        if current < min_points:
            msg = f"积分不足（当前 {current} < 门槛 {min_points}），跳过提现"
            logger.info(f"⏭️  {msg}")
            return f"提现跳过: {msg}"
        if current - points < reserve:
            msg = f"提现后余额将低于保留积分（{current} - {points} < {reserve}），跳过提现"
            logger.info(f"⏭️  {msg}")
            return f"提现跳过: {msg}"

        # 提交提现（每个账号每次运行只提交一次）
        resp = _browser_api_post(ctx, "/user/reward/withdraw", {"points": points, "target": target})
        body = resp.get("body")
        if isinstance(body, dict) and body.get("code") == 200:
            msg = f"提现申请已提交（{points} 积分 → {target}）"
            logger.info(f"✅ {msg}")
            return msg
        msg = body.get("message") if isinstance(body, dict) else body
        logger.warning(f"⚠️  提现失败: {msg}")
        return f"提现失败: {msg}"

    except Exception as e:
        logger.error(f"❌ 自动提现异常: {e}", exc_info=True)
        return f"提现失败: {str(e)}"


def sign_in_rainyun(account: Account, config: dict,
                    proxy_manager: Optional[ProxyPoolManager] = None,
                    plugin_manager: Optional[PluginManager] = None,
                    is_retry: bool = False) -> AccountResult:
    """流程族 · 账号流程：解析代理 → 装配环境 → 登录 → 积分 → 签到 → 积分 → 续费 → 清理

    失败策略：登录失败重试 1 次，仍失败则记录并跳过该账号；
    使用代理时，失败后经重探针裁定节点死亡才换节点重试（最多 proxy_retry_per_account 次），
    业务失败（密码错、验证码不过）不换节点；资源回收在每次尝试的 finally 中完成。
    is_retry=True 表示账号级重跑，跳过开头随机延时（轮间已等待）。

    Returns:
        账号执行结果
    """
    result = AccountResult(username=account.username)
    max_attempts = 1 + max(0, int(config.get("proxy_retry_per_account", 2)))

    # 随机延时（流程策略：错峰执行，仅首轮；换节点重试、账号级重跑不重复延时）
    if not is_retry:
        delay_min = random.randint(0, config["max_delay"])
        delay_sec = random.randint(0, 60)
        logger.info(f"⏳ 随机延时 {delay_min} 分钟 {delay_sec} 秒")
        time.sleep(delay_min * 60 + delay_sec)

    # 插件钩子：账号开始前（延时之后，避免隧道在延时期间空转）
    # 必须命名 plugin_ctx：函数内 ctx 已被 RuntimeContext 占用并在循环中重赋值
    plugin_ctx = PluginContext(account=account, config=config, logger=logger, result=result)
    if plugin_manager:
        plugin_manager.call_hook("before_account", plugin_ctx)

    try:
        for attempt in range(1, max_attempts + 1):
            driver = None
            ctx = None
            proxy = ""
            login_failed = False

            try:
                attempt_tag = f"（第 {attempt}/{max_attempts} 次尝试）" if attempt > 1 else ""
                logger.info(f"开始处理账号: {account.username}{attempt_tag}")
                logger.info("=" * 80)

                # 续费意向在流程开头即记录，避免中途异常导致报告误显示「未启用」
                result.auto_renew_enabled = account.auto_renew
                result.withdraw_enabled = bool(config.get("withdraw_enabled"))

                # 代理解析（环境族）：账号级三态 → 全局开关 → 固定链接 / 节点池策略
                if proxy_manager:
                    proxy, proxy_desc = proxy_manager.acquire(account)
                    result.proxy_used = proxy or (f"直连（{proxy_desc}）" if proxy_desc else "直连")
                else:
                    result.proxy_used = "直连"

                # 环境装配：浏览器档案 → driver → 清理 cdc_ → 运行上下文
                profile = select_browser_profile(proxy)
                driver = init_selenium(profile)
                clean_cdc_markers(driver)
                ctx = build_runtime_context(config, driver)

                # 登录：优先尝试本地 Cookie 免密（只省登录与登录 Cap，签到 Cap 照常）；
                # Cookie 缺失/损坏/失效（停在登录页）时静默回退账号密码登录
                cookie_login = False
                if config.get("cookie_cache", True) and load_cookies(driver, account.username):
                    driver.get(URL_EARN)
                    # 页面可能先落到 /auth/login 再由前端跳回，需等待离开登录页再判定，
                    # 否则会把有效 Cookie 误判为失效（日志实测出现过）
                    verify_deadline = time.time() + 5
                    while time.time() < verify_deadline and "/auth/login" in driver.current_url:
                        time.sleep(0.5)
                    if "/auth/login" not in driver.current_url:
                        logger.info("✅ Cookie 有效，免密登录成功")
                        cookie_login = True
                    else:
                        logger.warning("⚠️  Cookie 已失效，回退账号密码登录")
                if cookie_login:
                    result.login_success = True
                    # 免密登录成功后回写缓存，刷新站点在后续访问中轮换的 Cookie / CSRF Token
                    save_cookies(driver, account.username)
                else:
                    # 执行登录（失败重试一次，规避偶发的渲染/网络抖动）
                    result.login_success = do_login(ctx, account.username, account.password)
                    if not result.login_success:
                        logger.warning("⚠️  登录失败，准备重试一次...")
                        time.sleep(3)
                        result.login_success = do_login(ctx, account.username, account.password)
                    if result.login_success:
                        save_cookies(driver, account.username)
                if not result.login_success:
                    result.error_msg = "登录失败"
                    login_failed = True
                    result.retryable = True
                else:
                    # 账号级环境：API 客户端（积分查询 / 自动续费共用，仅按需创建，与浏览器同代理出口）
                    api = None
                    if account.api_key and (config["signin_getpoints_by_api"] or account.auto_renew):
                        api = RainyunAPI(account.api_key, config, proxy)

                    # 签到前积分（API / 页面识别路由属流程决策）
                    result.points_before = query_points(ctx, api)

                    # 执行签到（失败重试由 signin_max_retries 控制，只重试结果不确定的情况）
                    sign_outcome = do_sign_in(ctx, result.points_before, config.get("signin_max_retries", 1))
                    if not sign_outcome["success"] and sign_outcome.get("csrf"):
                        # CSRF Token 与会话不匹配：清缓存 → 关掉浏览器重开干净会话 → 账号密码登录后重签一次
                        logger.warning("⚠️  CSRFToken 验证失败（Cookie 缓存快照可能过期），清除缓存并重开浏览器走账号密码登录重试")
                        clear_cookie_cache(account.username)
                        try:
                            driver.quit()
                            logger.info("🔒 浏览器已关闭")
                        except Exception as e:
                            logger.warning(f"⚠️  关闭浏览器失败: {e}")
                        driver = None
                        ctx = None
                        try:
                            profile = select_browser_profile(proxy)
                            driver = init_selenium(profile)
                            clean_cdc_markers(driver)
                            ctx = build_runtime_context(config, driver)
                        except Exception as e:
                            logger.error(f"❌ 重开浏览器失败，无法重建会话: {e}")
                        if driver and do_login(ctx, account.username, account.password):
                            save_cookies(driver, account.username)
                            result.points_before = query_points(ctx, api)
                            sign_outcome = do_sign_in(ctx, result.points_before, config.get("signin_max_retries", 1))
                        else:
                            logger.error("❌ 回退账号密码登录失败，无法重建会话")
                    result.sign_in_success = sign_outcome["success"]
                    result.already_done = sign_outcome["already_done"]
                    if result.sign_in_success:
                        # 签到后积分（API 模式先延时等待缓存刷新；今日已签到则无新发放，跳过延时）
                        result.points_after = query_points(
                            ctx, api, after=True, previous=result.points_before, already_done=result.already_done
                        )
                        # 积分读取失败时对应字段为 0，直接相减会得到巨额负数，故两侧都有效才计算
                        result.points_earned = (
                            result.points_after - result.points_before
                            if result.points_after > 0 and result.points_before > 0 else 0
                        )
                    else:
                        # 签到失败不中断账号流程：续费只依赖 API 与积分余额，与签到结果无关，
                        # 服务器到期照样停机，此时更需要续费保命
                        result.error_msg = sign_outcome["msg"] or "签到失败"
                        # 仅结果不确定类失败值得账号级重跑；需绑定/实名、服务端拒绝、IP 限制不重跑
                        result.retryable = bool(sign_outcome.get("retryable", True))
                        logger.error(f"❌ 签到失败: {result.error_msg}")

                    # 执行自动续费（如果启用；不受签到结果影响，通道路由交由功能族决定）
                    if account.auto_renew:
                        result.renew_summary = execute_auto_renew(account, config, api=api, ctx=ctx)

                    # 执行自动提现（如果启用；续费之后只用剩余积分，不受签到结果影响）
                    if config.get("withdraw_enabled"):
                        result.withdraw_enabled = True
                        result.withdraw_summary = execute_withdraw(ctx, api=api)

                    logger.info(f"✅ 账号 {account.username} 处理完成")
                    return result

            except Exception as e:
                result.error_msg = f"异常: {str(e)}"
                logger.error(f"❌ 账号处理异常: {e}", exc_info=True)

            finally:
                # 环境回收（异常路径同样执行，每次尝试独立回收）
                if driver:
                    try:
                        driver.quit()
                        logger.info("🔒 浏览器已关闭")
                    except Exception as e:
                        logger.warning(f"⚠️  关闭浏览器失败: {e}")
                _stop_auth_forward_proxies()

                logger.info("=" * 80)

            # 换节点裁定：仅当使用了代理且失败（登录失败/异常），重探针确认节点死亡才换；
            # 签到等业务失败走确定路径提前返回，不会到达此处
            if proxy and proxy_manager and attempt < max_attempts and proxy_manager.fail_and_rotate(proxy):
                logger.warning(f"🔁 代理失效，换节点重试（{attempt}/{max_attempts}）")
                continue

            if login_failed:
                logger.error("❌ 登录失败，跳过该账号")
            return result
    finally:
        # 插件钩子：账号结束（正常 return / 异常路径同样执行一次）
        if plugin_manager:
            plugin_manager.call_hook("after_account", plugin_ctx)


def main():
    """流程族 · 总流程：准备环境 → 循环账号 → 汇总通知"""
    # 记录开始时间
    start_time = time.time()

    init_logger()

    # 加载配置（环境族）
    config = Config().config

    # 代理环境（环境族）：节点池供给与取用策略，跨账号共享同一池状态
    proxy_manager = ProxyPoolManager(config)

    # 插件环境（环境族）：启动时按配置门禁加载并建表
    plugin_manager = PluginManager(config)

    # 环境摘要（代理 + 插件/钩子）一次性合并输出，位于账号块之前
    env_log = (
        f"{('=' * 80)}\n"
        "\n  ✅ 环境加载成功\n"
        "  ⚙️  代理\n"
        f"       状态: {proxy_manager.status_desc}\n"
        + plugin_manager.summary_text()
    )
    logger.info(env_log)

    # 解析账号（环境族）
    accounts = parse_accounts(config)

    plugin_manager.call_hook("before_all", PluginContext(config=config, logger=logger))

    # 存储所有账号的执行结果（按账号位置固定，重跑结果覆盖原位置）
    all_results: List[AccountResult] = [AccountResult(username=a.username) for a in accounts]

    def run_account(idx: int, account: Account, is_retry: bool) -> AccountResult:
        """执行单个账号并返回结果（异常同样记录为失败结果）"""
        logger.info("#" * 80)
        logger.info(f"第 {idx}/{len(accounts)} 个账号" + ("（重跑）" if is_retry else ""))
        logger.info("#" * 80)
        try:
            return sign_in_rainyun(account, config, proxy_manager, plugin_manager, is_retry=is_retry)
        except Exception as e:
            logger.error(f"账号 {account.username} 处理失败: {e}")
            return AccountResult(username=account.username, error_msg=f"未知异常: {str(e)}")

    # 第一轮：依次处理每个账号
    for idx, account in enumerate(accounts, 1):
        all_results[idx - 1] = run_account(idx, account, is_retry=False)

        # 账号间间隔
        if idx < len(accounts):
            interval = random.uniform(3, 6)
            logger.info(f"⏳ 等待 {interval:.1f} 秒后处理下一个账号...")
            time.sleep(interval)
        logger.info("\n\n")

    # 账号级重跑：只重跑可重试的失败账号，结果覆盖原位置，最多 account_retry_rounds 轮
    retry_rounds = max(0, int(config.get("account_retry_rounds", 0)))
    retry_wait = max(0, int(config.get("account_retry_wait", 60)))
    for round_no in range(1, retry_rounds + 1):
        retry_indices = [
            i for i, r in enumerate(all_results)
            if not r.is_success() and r.retryable
        ]
        if not retry_indices:
            break
        logger.info("=" * 80)
        logger.info(f"🔁 第 {round_no}/{retry_rounds} 轮账号重跑：{len(retry_indices)} 个失败账号，等待 {retry_wait} 秒")
        logger.info("=" * 80)
        if retry_wait > 0:
            time.sleep(retry_wait)
        for pos, i in enumerate(retry_indices, 1):
            account = accounts[i]
            all_results[i] = run_account(i + 1, account, is_retry=True)
            all_results[i].retry_count = round_no
            if pos < len(retry_indices):
                interval = random.uniform(3, 6)
                logger.info(f"⏳ 等待 {interval:.1f} 秒后处理下一个账号...")
                time.sleep(interval)
            logger.info("\n\n")

    # 插件钩子：账号循环结束（耗时统计/汇总/通知之前）
    plugin_manager.call_hook(
        "after_all",
        PluginContext(config=config, logger=logger, results=all_results),
    )

    # 计算总耗时
    elapsed_time = time.time() - start_time
    minutes = int(elapsed_time // 60)
    seconds = int(elapsed_time % 60)

    # 生成汇总报告
    logger.info("\n" + "=" * 80)
    logger.info("🎉 所有账号处理完成！")
    logger.info(f"⏱️  总耗时: {minutes} 分钟 {seconds} 秒")
    logger.info("=" * 80)

    # 生成并发送通知
    summary_report = generate_summary_report(all_results, config)
    logger.info("\n" + summary_report)

    # 发送通知
    send_notification("雨云签到任务完成", summary_report)


if __name__ == "__main__":
    main()
