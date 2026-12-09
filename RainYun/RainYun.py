#!/usr/bin/env python3
"""
雨云签到工具 - 单文件整合版

功能:
1. 多账号自动签到
2. 服务器自动续费
3. 智能验证码处理
4. 详细日志与报告

配置（仅需一个环境变量 RAINYUN_CONFIG，JSON 对象）:
    {"accounts": [["账号", "密码", "自动续费(true/false)", "API Key", "续费黑名单"], ...]}
    - 其他可选字段见 Config.DEFAULT_CONFIG
"""
import atexit
import json
import logging
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import shutil
from datetime import datetime
from typing import List, Dict, Tuple
from dataclasses import dataclass

# 第三方库导入
try:
    import cv2
    import ddddocr
    import requests
    from selenium import webdriver
    from selenium.common import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.wait import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.action_chains import ActionChains
except ImportError as e:
    print(f"❌ 缺少依赖库: {e}")
    print("【Python 依赖】青龙「依赖管理 → Python3」安装：")
    print("  opencv-python ddddocr requests selenium")
    print("【系统依赖】青龙「依赖管理 → Linux」安装：")
    print("  chromium chromium-driver xvfb")
    print("提示：chromium 与 chromium-driver 版本必须一致，可用 --version 核对")
    sys.exit(1)

# 配置常量
__AUTHOR__ = "扣子"

# 全局日志配置
logger = logging.getLogger(__name__)


# ------------------------------
# 配置管理模块
# ------------------------------

class Config:
    """统一配置管理类"""

    # 默认配置
    DEFAULT_CONFIG = {
        # 账号配置（必填）：[["账号", "密码", "自动续费", "API Key", "续费黑名单"], ...]
        # 详见 parse_accounts()
        "accounts": [],

        # 基础配置
        "timeout": 20,
        "max_delay": 5,
        "similarity_threshold": 0.4,

        # 验证码配置
        "captcha_retry_limit": 10,  # -1表示无限重试
        "captcha_retry_timeout": 60 , # 验证码最大退避时长

        # 下载配置
        "download_max_retries": 3,
        "download_retry_delay": 2,
        "download_timeout": 10,

        # API配置
        "api_base_url": "https://api.v2.rainyun.com",
        "api_request_timeout": 10,
        "api_max_retries": 3,
        "api_retry_delay": 2,

        # 续费配置（全局默认值）
        "renew_days": 7,
        "renew_threshold_days": 3,
        "min_points_reserve": 5000,

        # 其他配置
        "points_to_cny_rate": 2000, # 积分与RMB转换汇率
        "signin_getpoints_by_api":True, # 签到时是否启动api获取积分余额（需配置），开启后关闭界面识别获取

        # 浏览器模式：true=干净模式（有头+Xvfb，可过 Cap）；false=旧模式（无头+stealth）
        "clean_browser": True,

        # 路径配置（相对于主脚本的路径，仅 clean_browser=false 时生效）
        "stealth_js_path": "../tools/stealth.min.js"  # 默认在项目 tools 目录
    }

    @staticmethod
    def is_clean_browser(config: dict) -> bool:
        """读取 clean_browser 配置，兼容字符串写法"""
        v = config.get("clean_browser", True)
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() not in ("false", "0", "no", "off")

    def __init__(self):
        self.config = self._load_config()

    def _load_config(self) -> dict:
        """从环境变量加载配置"""
        config_str = os.getenv("RAINYUN_CONFIG", "{}")
        try:
            user_config = json.loads(config_str)
            # 合并用户配置和默认配置
            merged_config = self.DEFAULT_CONFIG.copy()
            merged_config.update(user_config)
            config_log = (
                f"{('=' * 80)}\n"
                "\n  ✅ 配置加载成功\n"
                f"  ⚙️  页面超时: {merged_config['timeout']}秒\n"
                f"  ⚙️  最大延时: {merged_config['max_delay']}分钟\n"
                f"  ⚙️  积分检测: {'API请求' if merged_config['signin_getpoints_by_api'] == True else '本地识别'}\n"
                f"  ⚙️  验证码重试: {merged_config['captcha_retry_limit']} {'(无限重试)' if merged_config['captcha_retry_limit'] == -1 else '次'}\n"
                f"  ⚙️  验证码超时: {merged_config['captcha_retry_timeout']}\n"
                f"  ⚙️  相似度阈值: {merged_config['similarity_threshold']}\n"
                f"  ⚙️  续费天数: {merged_config['renew_days']}天\n"
                f"  ⚙️  续费阈值: 剩余{merged_config['renew_threshold_days']}天时触发\n"
                f"  ⚙️  保留积分: {merged_config['min_points_reserve']} 分\n"
                f"  ⚙️  浏览器模式: {'干净模式（有头+Xvfb）' if self.is_clean_browser(merged_config) else '旧模式（无头+stealth）'}\n"
                f"  ⚙️  反检测脚本路径: {merged_config['stealth_js_path']}\n"
            )
            logger.info(config_log)

            return merged_config
        except json.JSONDecodeError as e:
            logger.error(f"❌ RAINYUN_CONFIG 格式错误: {e}")
            logger.warning("⚠️  使用默认配置")
            return self.DEFAULT_CONFIG.copy()

    def get(self, key: str, default=None):
        """获取配置项"""
        return self.config.get(key, default)

    def __getitem__(self, key):
        """支持字典式访问"""
        return self.config[key]


# ------------------------------
# 账号数据模块
# ------------------------------

class Account:
    """账号数据类"""

    def __init__(self, username: str, password: str, auto_renew: bool = False, api_key: str = "", renew_blacklist: set = None):
        self.username = username
        self.password = password
        self.auto_renew = auto_renew
        self.api_key = api_key
        self.renew_blacklist = renew_blacklist or set()

    def __repr__(self):
        return f"Account(username={self.username}, auto_renew={self.auto_renew}, has_api_key={bool(self.api_key)})"


def parse_accounts(config: dict) -> List[Account]:
    """
    解析账号配置（RAINYUN_CONFIG 的 accounts 字段）

    支持格式:
    1. [["账号1", "密码1", "true", "api_key1"], ["账号2", "密码2", "false", "api_key2"]]
    2. [["账号1", "密码1", "true"], ["账号2", "密码2"]]  # 不带API Key
    3. [["账号1", "密码1"], ["账号2", "密码2"]]  # 使用全局配置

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

            accounts.append(Account(username, password, auto_renew, api_key, renew_blacklist))

        account_detail = ""  # 存储所有账号的信息块
        # 单循环遍历账号，用多行字符串拼接单个账号信息（和config_log同款写法）
        for idx, acc in enumerate(accounts, 1):
            # 单个账号的信息：多行字符串格式（好看、直观）
            single_account_log = (
                f"  账号 {idx}: {acc.username}\n"
                f"  自动续费状态: {'✅ 开启' if acc.auto_renew else '⏭️  关闭'}\n"
                f"  API Key: {'✅ 已配置' if acc.api_key else '⚪ 未配置'}\n"
                f"  续费黑名单: {'✅ ' + ' | '.join(sorted(acc.renew_blacklist)) if acc.renew_blacklist else '⚪ 无'}"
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
        # ===============================================================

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


# ------------------------------
# API客户端模块
# ------------------------------

class RainyunAPIError(Exception):
    """雨云 API 异常"""
    pass


class RainyunAPI:
    """雨云 API 客户端"""

    def __init__(self, api_key: str, config: dict):
        if not api_key:
            raise ValueError("API Key 不能为空")

        self.api_key = api_key
        self.config = config
        self.base_url = config.get("api_base_url", "https://api.v2.rainyun.com")
        self.timeout = config.get("api_request_timeout", 10)
        self.max_retries = config.get("api_max_retries", 3)
        self.retry_delay = config.get("api_retry_delay", 2)

        self.headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "Rainyun-QingLong-Script/2.0"
        }

        logger.info("🔑 API 客户端初始化成功")

    def _request(self, method: str, endpoint: str, data: dict = None) -> dict:
        """发送 API 请求（带重试机制）"""
        url = f"{self.base_url}{endpoint}"
        last_error = None

        logger.info(f"📡 API 请求: {method} {endpoint}")

        for attempt in range(1, self.max_retries + 1):
            try:
                if method.upper() == "GET":
                    response = requests.get(url, headers=self.headers, timeout=self.timeout)
                else:
                    response = requests.post(url, headers=self.headers, json=data, timeout=self.timeout)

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


# ------------------------------
# 服务器管理模块
# ------------------------------

class ServerManager:
    """服务器自动续费管理"""

    def __init__(self, api: RainyunAPI, config: dict, renew_blacklist: set = None):
        self.api = api
        self.config = config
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
            "msg":"",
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

                server_id = detail["server_id"]
                action = detail["action"]
                reason = detail["reason"]
                days_left = detail.get("days_left", 0)
                exp_date = detail.get("exp_date", "")

                if action == "renewed":
                    result["renewed"] += 1
                    current_points = detail["points_after"]
                elif action == "skipped":
                    result["skipped"] += 1
                elif action == "failed":
                    result["failed"] += 1

                lines = [f"服务器 {server_id}: {reason}"]
                if action == "renewed":
                    lines.append(f"到期时间: {exp_date}")
                    lines.append(f"消耗积分: {detail['points_cost']}，剩余: {detail['points_after']}")
                elif action == "failed":
                    if exp_date:
                        lines.append(f"到期时间: {exp_date}")
                    if days_left > 0:
                        lines.append(f"剩余天数: {days_left} 天")
                else:
                    if exp_date:
                        lines.append(f"到期时间: {exp_date}")
                msg_blocks.append("\n".join(lines))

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
            logger.info(f"   🔄 开始续费...")
            self.api.renew_server(server_id, self.renew_days)

            detail["action"] = "renewed"
            detail["points_cost"] = renew_cost
            detail["points_after"] = available_points - renew_cost
            detail["reason"] = f"成功续费 {self.renew_days} 天"

            logger.info(f"   ✅ 续费成功！")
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
            import traceback
            logger.error(traceback.format_exc())
            return detail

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
            server_id = detail["server_id"]
            action = detail["action"]
            reason = detail["reason"]
            days_left = detail.get("days_left", 0)
            exp_date = detail.get("exp_date", "")

            if action == "renewed":
                lines.append(f"🟢 服务器 {server_id}: {reason}")
                lines.append(f"   到期时间: {exp_date}")
                lines.append(f"   消耗积分: {detail['points_cost']}，剩余: {detail['points_after']}")
            elif action == "failed":
                lines.append(f"🔴 服务器 {server_id}: {reason}")
                if exp_date:
                    lines.append(f"   到期时间: {exp_date}")
                if days_left > 0:
                    lines.append(f"   剩余天数: {days_left} 天")
            else:
                lines.append(f"⚪ 服务器 {server_id}: {reason}")
                if exp_date:
                    lines.append(f"   到期时间: {exp_date}")

        return "\n".join(lines)


# ------------------------------
# 验证码处理模块
# ------------------------------

class CaptchaRetryableError(Exception):
    """可重试的验证码错误"""
    pass


def process_captcha(ctx, config: dict) -> bool:
    """处理验证码（循环模式）"""
    retry_limit = config["captcha_retry_limit"]
    retry_timeout = config["captcha_retry_timeout"]
    is_unlimited = (retry_limit == -1)

    if is_unlimited:
        logger.info("⚠️  验证码无限重试模式已启用")

    retry_count = 0

    while True:
        # 检查重试次数
        if not is_unlimited and retry_count >= retry_limit:
            logger.error(f"❌ 验证码重试 {retry_limit} 次仍失败，放弃")
            return False

        retry_count += 1

        if is_unlimited:
            logger.info(f"🔄 验证码处理第 {retry_count} 次尝试（无限重试模式）")
        else:
            logger.info(f"🔄 验证码处理第 {retry_count}/{retry_limit} 次尝试")

        try:
            # 下载验证码图片
            logger.info("📥 开始下载验证码图片...")
            if not download_captcha_img(ctx, config):
                raise CaptchaRetryableError("验证码图片下载失败")
            logger.info("✅ 验证码图片下载成功")

            # 校验验证码有效性
            logger.info("🔍 校验验证码碎片有效性...")
            if not check_captcha(ctx):
                raise CaptchaRetryableError("验证码碎片无效")
            logger.info("✅ 验证码碎片有效")

            # 识别验证码
            logger.info("🤖 开始识别验证码...")
            captcha = cv2.imread(ctx.temp_path("captcha.jpg"))
            if captcha is None:
                raise CaptchaRetryableError("验证码背景图读取失败")

            with open(ctx.temp_path("captcha.jpg"), "rb") as f:
                bboxes = ctx.det.detection(f.read())

            if not bboxes:
                raise CaptchaRetryableError("未检测到验证码图案")

            logger.info(f"   检测到 {len(bboxes)} 个图案区域")

            # 匹配碎片与背景图
            result = {}
            for i, (x1, y1, x2, y2) in enumerate(bboxes):
                cv2.imwrite(ctx.temp_path(f"spec_{i+1}.jpg"), captcha[y1:y2, x1:x2])

                for j in range(3):
                    sim, matched = compute_similarity(
                        ctx.temp_path(f"sprite_{j+1}.jpg"),
                        ctx.temp_path(f"spec_{i+1}.jpg")
                    )
                    key_sim = f"sprite_{j+1}.similarity"
                    key_pos = f"sprite_{j+1}.position"

                    if sim > float(result.get(key_sim, 0)):
                        result[key_sim] = sim
                        result[key_pos] = f"{int((x1+x2)/2)},{int((y1+y2)/2)}"

            # 校验答案
            if not check_answer(result, config["similarity_threshold"]):
                # 输出匹配率信息
                for i in range(3):
                    sim = result.get(f"sprite_{i+1}.similarity", 0)
                    pos = result.get(f"sprite_{i+1}.position", "N/A")
                    logger.warning(f"   图案 {i+1}: 位置={pos}, 匹配率={sim:.4f}")
                raise CaptchaRetryableError("验证码答案无效")

            logger.info("✅ 验证码识别成功")

            # 点击验证码
            click_captcha(ctx, result, captcha)

            # 提交验证码
            logger.info("📤 提交验证码")
            confirm = ctx.wait.until(
                EC.element_to_be_clickable((By.XPATH, "//div[@id='tcStatus']/div[2]/div[2]/div/div"))
            )
            confirm.click()
            logger.info("⏳ 等待验证结果...")
            time.sleep(5)

            # 校验结果
            result_el = ctx.wait.until(
                EC.visibility_of_element_located((By.ID, "tcOperation"))
            )
            if "show-success" in result_el.get_attribute("class"):
                logger.info("✅ 验证码验证通过")
                return True
            else:
                logger.error("❌ 验证码验证失败")
                raise CaptchaRetryableError("验证码验证失败")

        except (TimeoutException, ValueError, CaptchaRetryableError) as e:
            logger.error(f"❌ 验证码处理失败: {e}")

            # 刷新验证码
            logger.info("🔄 刷新验证码中，稍后重试...")
            if not refresh_captcha(ctx):
                return False

            # 指数退避
            delay = min(3 * (2 ** (retry_count - 1)), retry_timeout)
            logger.info(f"⏳ 等待 {delay} 秒后重试...")
            time.sleep(delay)


def download_captcha_img(ctx, config: dict) -> bool:
    """下载验证码图片"""
    try:
        # 清空旧文件
        clear_temp_dir(ctx.temp_dir)

        # 下载背景图
        slide_bg = ctx.wait.until(
            EC.visibility_of_element_located((By.ID, "slideBg"))
        )
        img1_style = slide_bg.get_attribute("style")
        img1_url = get_url_from_style(img1_style)

        logger.info(f"   验证码背景图URL: {img1_url}")
        if not download_image(img1_url, ctx.temp_path("captcha.jpg"), config):
            logger.error("   背景图下载失败")
            return False
        logger.info("   ✓ 背景图下载成功")

        # 下载碎片图
        sprite = ctx.wait.until(
            EC.visibility_of_element_located((By.XPATH, "//div[@id='instruction']//img"))
        )
        img2_url = sprite.get_attribute("src")

        logger.info(f"   验证码碎片图URL: {img2_url}")
        if not download_image(img2_url, ctx.temp_path("sprite.jpg"), config):
            logger.error("   碎片图下载失败")
            return False
        logger.info("   ✓ 碎片图下载成功")

        return True

    except TimeoutException:
        logger.error("❌ 验证码图片加载超时")
        return False
    except Exception as e:
        logger.error(f"❌ 验证码图片下载失败: {e}")
        return False


def download_image(url: str, output_path: str, config: dict) -> bool:
    """下载图片（带重试）"""
    max_retries = config.get("download_max_retries", 3)
    retry_delay = config.get("download_retry_delay", 2)
    timeout = config.get("download_timeout", 10)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Referer": "https://app.rainyun.com/"
    }

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
            response.raise_for_status()

            with open(output_path, "wb") as f:
                f.write(response.content)
            return True

        except Exception as e:
            if attempt < max_retries:
                logger.warning(f"   下载失败 (第 {attempt} 次): {e}，{retry_delay}秒后重试...")
                time.sleep(retry_delay)
            else:
                logger.error(f"   下载失败 (已重试 {max_retries} 次): {e}")
                return False


def check_captcha(ctx) -> bool:
    """校验验证码碎片有效性"""
    try:
        raw = cv2.imread(ctx.temp_path("sprite.jpg"))
        if raw is None:
            logger.error("   验证码碎片图读取失败")
            return False

        # 分割碎片
        w = raw.shape[1]
        for i in range(3):
            temp = raw[:, w // 3 * i: w // 3 * (i + 1)]
            cv2.imwrite(ctx.temp_path(f"sprite_{i+1}.jpg"), temp)

            # 检查是否为无效图片
            with open(ctx.temp_path(f"sprite_{i+1}.jpg"), "rb") as f:
                ocr_result = ctx.ocr.classification(f.read())
                if ocr_result in ["0", "1"]:
                    logger.warning(f"   碎片 {i+1} 无效（OCR结果: {ocr_result}）")
                    return False

        logger.info("   ✓ 所有碎片有效")
        return True

    except Exception as e:
        logger.error(f"   验证码碎片校验失败: {e}")
        return False


def check_answer(result: dict, threshold: float) -> bool:
    """检查验证码答案有效性"""
    if not result or len(result) < 6:
        logger.warning(f"   验证码识别结果不完整（仅有 {len(result) if result else 0} 个键，预期 6 个）")
        return False

    # 检查相似度
    for i in range(3):
        sim = float(result.get(f"sprite_{i+1}.similarity", 0))
        if sim < threshold:
            logger.error(f"   图案 {i+1} 识别率 {sim:.4f} 低于阈值 {threshold}")
            return False

    # 检查坐标唯一性
    positions = [result.get(f"sprite_{i+1}.position") for i in range(3)]
    if len(set(positions)) != 3:
        logger.error(f"   验证码坐标重复: {positions}")
        return False

    logger.info("   ✓ 验证码答案有效")
    return True


def click_captcha(ctx, result: dict, captcha_img):
    """点击验证码图案"""
    slide_bg = ctx.wait.until(
        EC.visibility_of_element_located((By.ID, "slideBg"))
    )
    style = slide_bg.get_attribute("style")

    # 获取显示尺寸
    try:
        width = get_width_from_style(style)
        height = get_height_from_style(style)
        logger.info(f"   验证码显示尺寸: {width}x{height} px")
    except ValueError:
        size = slide_bg.size
        width = float(size.get("width", 300))
        height = float(size.get("height", 150))
        logger.info(f"   验证码显示尺寸（元素获取）: {width}x{height} px")

    # 原始图片尺寸
    width_raw, height_raw = captcha_img.shape[1], captcha_img.shape[0]
    logger.info(f"   验证码原始尺寸: {width_raw}x{height_raw} px")

    # 依次点击三个图案
    for i in range(3):
        pos = result[f"sprite_{i+1}.position"]
        sim = result[f"sprite_{i+1}.similarity"]
        x, y = map(int, pos.split(","))

        logger.info(f"🎯 图案 {i+1} 坐标({x},{y})，匹配率：{sim:.4f}")

        # 计算实际点击坐标（适配缩放）
        x_offset = -width / 2
        y_offset = -height / 2
        final_x = int(x_offset + x / width_raw * width) + random.randint(-1, 1)
        final_y = int(y_offset + y / height_raw * height) + random.randint(-1, 1)

        logger.info(f"   实际点击坐标: ({final_x}, {final_y})")

        # 点击
        ActionChains(ctx.driver).move_to_element_with_offset(
            slide_bg, final_x, final_y
        ).click().perform()

        time.sleep(random.uniform(0.5, 1))


def compute_similarity(img1_path: str, img2_path: str) -> Tuple[float, int]:
    """计算两张图片的相似度"""
    try:
        img1 = cv2.imread(img1_path, cv2.IMREAD_GRAYSCALE)
        img2 = cv2.imread(img2_path, cv2.IMREAD_GRAYSCALE)

        if img1 is None or img2 is None:
            return 0.0, 0

        # 优先使用 SIFT，降级 ORB
        try:
            detector = cv2.SIFT_create()
            norm = cv2.NORM_L2
        except AttributeError:
            detector = cv2.ORB_create()
            norm = cv2.NORM_HAMMING

        kp1, des1 = detector.detectAndCompute(img1, None)
        kp2, des2 = detector.detectAndCompute(img2, None)

        if des1 is None or des2 is None:
            return 0.0, 0

        bf = cv2.BFMatcher(norm, crossCheck=False)
        matches = bf.knnMatch(des1, des2, k=2)

        good = []
        for match in matches:
            if len(match) == 2:
                m, n = match
                if m.distance < 0.8 * n.distance:
                    good.append(m)

        if not matches:
            return 0.0, 0

        similarity = len(good) / len(matches)
        return similarity, len(good)

    except Exception as e:
        logger.error(f"相似度计算失败: {e}")
        return 0.0, 0


def refresh_captcha(ctx) -> bool:
    """刷新验证码"""
    try:
        # 用显式等待替代 find_element，避免元素尚未渲染时直接判定失败
        reload_btn = ctx.wait.until(EC.element_to_be_clickable((By.ID, "reload")))
        time.sleep(2)
        reload_btn.click()
        time.sleep(2)
        logger.info("✅ 验证码已刷新")
        return True
    except TimeoutException:
        logger.error("❌ 验证码刷新按钮未找到")
        return False
    except Exception as e:
        logger.error(f"❌ 刷新验证码失败: {e}")
        return False


def clear_temp_dir(temp_dir: str):
    """清空临时目录"""
    if not os.path.exists(temp_dir):
        os.makedirs(temp_dir, exist_ok=True)
        return

    for filename in os.listdir(temp_dir):
        file_path = os.path.join(temp_dir, filename)
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
        except Exception:
            pass


def get_url_from_style(style: str) -> str:
    """从 style 属性提取 URL"""
    if not style:
        raise ValueError("style 属性为空")

    match = re.search(r'url\(["\']?(.*?)["\']?\)', style)
    if not match:
        raise ValueError(f"无法从 style 中解析 URL: {style}")

    return match.group(1)


def get_width_from_style(style: str) -> float:
    """从 style 属性提取宽度"""
    if not style:
        raise ValueError("style 属性为空")

    match = re.search(r'width:\s*([\d.]+)px', style)
    if not match:
        raise ValueError(f"无法从 style 中解析宽度: {style}")

    return float(match.group(1))


def get_height_from_style(style: str) -> float:
    """从 style 属性提取高度"""
    if not style:
        raise ValueError("style 属性为空")

    match = re.search(r'height:\s*([\d.]+)px', style)
    if not match:
        raise ValueError(f"无法从 style 中解析高度: {style}")

    return float(match.group(1))


# ------------------------------
# 主流程模块
# ------------------------------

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
    error_msg: str = ""

    def is_success(self) -> bool:
        """是否成功"""
        return self.login_success and self.sign_in_success


@dataclass
class RuntimeContext:
    """运行时上下文"""
    driver: webdriver.Chrome
    wait: WebDriverWait
    ocr: ddddocr.DdddOcr
    det: ddddocr.DdddOcr
    temp_dir: str
    config: dict

    def temp_path(self, filename: str) -> str:
        """获取临时文件路径"""
        return os.path.join(self.temp_dir, filename)


def init_logger():

    """初始化日志"""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)]
    )
    config_log = (
        f"{('=' * 80)}\n"
        "\n  脚本声明信息\n"
        f"{('  '+'-' * 40)}\n"
        "  雨云签到工具容器版 by fatekey ~\n"
        "  Github发布页: https://github.com/fatekey/Rainyun-Qiandao\n"
        f"{('  '+'-' * 40)}\n"
        '  本项目为二次开发青龙脚本化运行\n'
        '  本项目基于上述项目开发\n'
        '  本项目仅作为学习参考，请勿用于其他用途\n'
    )
    logger.info(config_log)

def get_random_user_agent(account_id: str) -> str:
    """按当前时间推算 Chrome 版本，基于账号确定性选择 UA

    同一账号每次得到相同 UA，不同账号不同，避免写死版本号暴露自动化特征。
    """
    import hashlib
    # Chrome 100 发布于 2022-03-29，约每 32 天一个大版本
    base_date = datetime(2022, 3, 29).date()
    current_ver = 100 + (datetime.now().date() - base_date).days // 32
    user_agents = [
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver}.0.0.0 Safari/537.36",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver - 1}.0.0.0 Safari/537.36",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver - 2}.0.0.0 Safari/537.36",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{current_ver - 10}.0) Gecko/20100101 Firefox/{current_ver - 10}.0",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{current_ver}.0.0.0 Safari/537.36 Edg/{current_ver}.0.0.0",
    ]
    seed = int(hashlib.md5(account_id.encode()).hexdigest()[:8], 16)
    return random.Random(seed).choice(user_agents)


def init_selenium(config: dict, account_id: str = ""):
    """初始化 Selenium 驱动（青龙面板专用）"""
    logger.info("🔧 开始初始化 Selenium WebDriver")

    clean_browser = Config.is_clean_browser(config)

    # 仅干净模式启动 Xvfb 虚拟显示：Cap 的 instrumentation 在无头模式下容易超时，
    # 改用有头模式渲染到虚拟屏可显著提升其执行速度。
    # 旧模式走 headless，不需要也不应该启动 Xvfb。
    if clean_browser:
        if not os.environ.get("DISPLAY"):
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
                logger.warning("   - 未找到 Xvfb，回退到无头模式")
        else:
            logger.info(f"   - 复用已有显示: {os.environ.get('DISPLAY')}")

    has_display = bool(os.environ.get("DISPLAY"))

    ops = Options()
    # 青龙面板必需配置
    ops.add_argument("--no-sandbox")
    ops.add_argument("--disable-dev-shm-usage")

    # 干净浏览器模式：Cap 的 instrumentation 会检测 Selenium/CDP/stealth 篡改，
    # 该模式下尽量不做任何指纹伪装，保留真实浏览器特征。
    if clean_browser:
        ops.add_argument("--disable-blink-features=AutomationControlled")
        ops.add_experimental_option("excludeSwitches", ["enable-automation"])
        ops.add_experimental_option("useAutomationExtension", False)
        logger.info("   - 已启用干净浏览器模式（不做指纹伪装）")
    else:
        ops.add_argument("--disable-blink-features=AutomationControlled")
        ops.add_experimental_option("excludeSwitches", ["enable-automation"])
        ops.add_experimental_option('useAutomationExtension', False)
        logger.info("   - 已启用反自动化检测配置（旧模式）")

    # 旧模式强制无头（参考项目行为）；干净模式靠 Xvfb 有头
    if not clean_browser:
        ops.add_argument("--headless")
        ops.add_argument("--disable-gpu")
        logger.info("   - 已配置无头模式（旧模式）")
    elif not has_display:
        logger.warning("   - 干净模式需要 DISPLAY/Xvfb，Chrome 可能无法启动")
    # 干净模式使用常见 Xvfb 屏幕内的尺寸，避免触发 Cap 的 window_exceeds_screen
    window_size = "1280,900" if clean_browser else "1920,1080"
    ops.add_argument(f"--window-size={window_size}")
    logger.info(f"   - 已配置窗口尺寸: {window_size.replace(',', 'x')}")

    # 干净模式使用 Chrome 原生 User-Agent；旧模式使用按账号确定性生成的 UA
    if clean_browser:
        logger.info("   - 使用 Chrome 原生 User-Agent")
    else:
        user_agent = get_random_user_agent(account_id)
        ops.add_argument(f"--user-agent={user_agent}")
        logger.info(f"   - 已设置 User-Agent: {user_agent[:60]}...")

    # 禁用后台节流：Cap 人机验证的 instrumentation 脚本跑在隐藏 iframe 中，
    # 无头模式下隐藏页面/iframe 的定时器会被节流，导致脚本 20 秒内无法应答（instr_timeout）
    ops.add_argument("--disable-background-timer-throttling")
    ops.add_argument("--disable-backgrounding-occluded-windows")
    ops.add_argument("--disable-renderer-backgrounding")
    ops.add_argument("--disable-features=CalculateNativeWinOcclusion")
    logger.info("   - 已禁用后台定时器节流（保障人机验证脚本运行）")

    # 青龙面板固定路径
    driver_path = "/usr/bin/chromedriver"
    if not os.path.exists(driver_path):
        logger.error(f"❌ 未找到 chromedriver: {driver_path}")
        logger.error("请在青龙终端执行：apt update && apt install -y chromium chromium-driver xvfb")
        logger.error("注意：chromium 与 chromium-driver 版本必须一致，可用 --version 核对")
        raise FileNotFoundError(f"chromedriver not found at {driver_path}")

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


def inject_stealth_js(driver, config: dict):
    """注入反检测脚本（支持相对路径）

    干净浏览器模式（clean_browser 默认开启）下不注入 stealth/指纹脚本，
    因为 Cap 会把这类篡改判定为自动化；只清理 ChromeDriver 注入的
    cdc_ / $cdc_ 标记（Cap 会扫描这些全局变量）。
    """
    clean_browser = Config.is_clean_browser(config)

    if clean_browser:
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
        logger.info("✅ 干净浏览器模式：跳过 stealth，仅清理 cdc_ 标记")
        return

    # 获取主脚本所在目录
    script_dir = os.path.dirname(os.path.abspath(__file__))

    # 从配置读取相对路径
    relative_path = config.get("stealth_js_path", "../tools/stealth.min.js")

    # 拼接完整路径
    script_path = os.path.join(script_dir, relative_path)
    script_path = os.path.abspath(script_path)  # 转为绝对路径

    logger.info(f"🔧 检查反检测脚本: {script_path}")


    if not os.path.exists(script_path):
        logger.warning(f"⚠️  未找到 stealth.min.js: {script_path}")
        logger.warning("   旧模式将跳过反检测脚本注入，继续运行（建议改用 clean_browser=true）")
        logger.warning("   下载地址: https://raw.githubusercontent.com/berstend/puppeteer-extra/master/packages/puppeteer-extra-plugin-stealth/evasions/stealth.min.js")
        return

    with open(script_path, "r", encoding="utf-8") as f:
        js = f.read()

    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": js})
    logger.info("✅ 已注入 stealth.min.js 反检测脚本")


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


def do_login(ctx: RuntimeContext, username: str, password: str) -> bool:
    """执行登录"""
    try:
        logger.info("=" * 60)
        logger.info("⏳ 发起登录请求")
        logger.info("🌐 访问雨云登录页: https://app.rainyun.com/auth/login")

        ctx.driver.get("https://app.rainyun.com/auth/login")
        logger.info(f"   当前页面标题: {ctx.driver.title}")
        logger.info(f"   当前页面URL: {ctx.driver.current_url}")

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

        # 同时观察腾讯滑块、Cap 验证码是否出现，以及 URL 是否已离开登录页
        logger.info("🔍 检查是否触发登录验证码...")
        captcha_kind = None
        deadline = time.time() + ctx.config["timeout"]
        while time.time() < deadline:
            if ctx.driver.find_elements(By.ID, "tcaptcha_iframe_dy"):
                captcha_kind = "tcaptcha"
                break
            if ctx.driver.find_elements(By.CSS_SELECTOR, "cap-widget"):
                captcha_kind = "cap"
                break
            if "/auth/login" not in ctx.driver.current_url:
                break
            time.sleep(0.5)

        if captcha_kind == "tcaptcha":
            logger.warning("⚠️  触发腾讯滑块验证码！")
            ctx.driver.switch_to.frame("tcaptcha_iframe_dy")
            if not process_captcha(ctx, ctx.config):
                logger.error("❌ 登录验证码处理失败")
                return False
            logger.info("✅ 登录验证码处理成功")
            ctx.driver.switch_to.default_content()
        elif captcha_kind == "cap":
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
            logger.error(f"❌ 登录失败！未跳转到控制台页面")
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


def solve_cap_captcha(ctx: RuntimeContext) -> bool:
    """处理新版 Cap PoW 人机验证（shadow DOM 组件）

    要点（参考同类项目实践）：
    1. 可点击的是 shadowRoot 内的 .captcha-trigger（role=button），
       外层 .captcha 只是容器；且就绪前带 disabled，需等其解除再点。
    2. 不依赖组件内部实现判断成功，改为观察业务状态（由 wait_sign_in_result 负责），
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

        # 轮询等待触发按钮就绪（最多 10 秒），就绪后点击
        clicked = False
        last_state = None
        deadline = time.time() + 10
        while time.time() < deadline:
            last_state = click_trigger(ctx.driver)
            if last_state == "clicked":
                clicked = True
                break
            if last_state == "no-widget":
                logger.warning("   验证组件已消失，跳过点击")
                return True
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


def wait_sign_in_result(ctx: RuntimeContext) -> bool:
    """等待签到结果

    成功信号（任一即可）：
    1. 签到卡片 badge 不再是「去签到」（父组件 refresh 后变为「已完成」）
    2. 签到弹窗标题变为「今日已签到」
    3. 签到弹窗状态文案出现「已领取」
    """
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
            "document.querySelectorAll('.toast-body,.toast,.alert,.b-toast,.notification,.el-message,.swal2-html-container')"
            ".forEach(function(n){const x=(n.innerText||'').trim();if(x)ts.push(x);});"
            "out.toast=ts.length?ts.join(' | '):null;"
            "return out;"
        ) or {}

    def _done(driver):
        snap = _snapshot(driver)
        badge = snap.get("badge")
        title = snap.get("title") or ""
        status = snap.get("status") or ""
        if badge and badge != "去签到":
            return True
        if "今日已签到" in title:
            return True
        if "已领取" in status:
            return True
        return False

    try:
        # Cap 求解本身可能耗时较久，此处独立放宽到 60 秒，避免过早判失败
        WebDriverWait(ctx.driver, 60).until(_done)
        return True
    except TimeoutException:
        try:
            logger.error(f"   签到状态快照: {_snapshot(ctx.driver)}")
        except Exception:
            pass
        return False


def do_sign_in(ctx: RuntimeContext) -> bool:
    """执行签到（适配新版：选择今日奖励 + Cap 人机验证）"""
    try:
        logger.info("=" * 60)
        logger.info("🌐 访问赚取积分页: https://app.rainyun.com/account/reward/earn")
        ctx.driver.get("https://app.rainyun.com/account/reward/earn")
        ctx.driver.implicitly_wait(5)

        logger.info(f"   当前页面URL: {ctx.driver.current_url}")
        logger.info(f"   当前页面标题: {ctx.driver.title}")

        # 查找每日签到卡片按钮
        logger.info("🔍 查找每日签到按钮...")
        try:
            sign_btn = ctx.wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button.daily-check-in-task"))
            )
            badge = sign_btn.find_element(By.CSS_SELECTOR, ".badge")
            status_text = badge.text.strip()

            logger.info(f"📌 签到状态: {status_text}")

            if status_text != "去签到":
                logger.info(f"📌 {status_text}，无需重复签到")
                return True

            logger.info("🎯 点击每日签到，打开奖励选择弹窗")
            ctx.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", sign_btn)
            sign_btn.click()

            # 选择今日奖励：500 积分
            logger.info("⏳ 等待奖励选择弹窗...")
            reward_btn = ctx.wait.until(EC.element_to_be_clickable(
                (By.XPATH, "//button[contains(@class,'daily-check-in__reward')][contains(., '500 积分')]")
            ))
            logger.info("🎁 选择奖励: 500 积分")
            reward_btn.click()

            # 处理 Cap 人机验证
            logger.info("⚠️  触发人机验证")
            if not solve_cap_captcha(ctx):
                logger.error("❌ 人机验证失败")
                return False

            # 等待签到结果
            logger.info("⏳ 等待签到结果...")
            if not wait_sign_in_result(ctx):
                logger.error("❌ 签到结果确认失败（状态未变更）")
                return False

            logger.info("✅ 签到奖励领取成功")
            return True

        except TimeoutException:
            logger.error("❌ 签到元素定位超时（页面结构可能再次变化）")
            return False

    except Exception as e:
        logger.error(f"❌ 签到异常: {e}", exc_info=True)
        return False

def get_user_points_by_local(ctx: RuntimeContext) -> int:
    # 获取当前积分
    try:

        logger.info("=" * 60)
        logger.info("🌐 访问赚取积分页: https://app.rainyun.com/account/reward/earn")
        ctx.driver.get("https://app.rainyun.com/account/reward/earn")
        ctx.driver.implicitly_wait(5)

        logger.info(f"   当前页面URL: {ctx.driver.current_url}")
        logger.info(f"   当前页面标题: {ctx.driver.title}")

        # 新页面结构：积分 h3 文本形如 "43,284 分  提现¥"
        # 仅按 contains(., '分') 会命中「积分」等纯标题（无数字）；
        # translate 将数字统一映射为 0，再判断是否含 0，即可筛出含数字的积分节点
        import re
        points_elem = ctx.wait.until(EC.presence_of_element_located(
            (By.XPATH, "//h3[contains(., '分') and contains(translate(., '0123456789', '0000000000'), '0')]")
        ))
        # 积分数字由接口返回后渲染，元素出现时文本可能仍是空串，等文本真正含数字再取值
        ctx.wait.until(lambda d: re.findall(r'\d+', points_elem.text))
        current_points = int(''.join(re.findall(r'\d+', points_elem.text)))
        logger.info(f"💰 当前积分: {current_points} （约 {current_points/ctx.config['points_to_cny_rate']:.2f} 元）")
        return current_points
    except Exception as e:
        logger.warning(f"⚠️  积分获取失败: {e}")
        return 0



def execute_auto_renew(account: Account, config: dict) -> str:
    """
    执行自动续费

    Returns:
        续费结果摘要
    """
    logger.info("=" * 60)
    logger.info("🔄 开始执行自动续费检查")
    try:
        api = RainyunAPI(account.api_key, config)
        manager = ServerManager(api, config, account.renew_blacklist)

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

    except Exception as e:
        logger.error(f"❌ 自动续费失败: {e}", exc_info=True)
        return f"续费失败: {str(e)}"


def sign_in_rainyun(account: Account, config: dict) -> AccountResult:
    """
    单账号签到流程

    Returns:
        账号执行结果
    """
    result = AccountResult(username=account.username)
    driver = None
    temp_dir = None

    try:
        logger.info(f"开始处理账号: {account.username}")
        logger.info("=" * 80)

        # 随机延时
        delay_min = random.randint(0, config["max_delay"])
        delay_sec = random.randint(0, 60)
        logger.info(f"⏳ 随机延时 {delay_min} 分钟 {delay_sec} 秒")
        time.sleep(delay_min * 60 + delay_sec)

        # 初始化组件
        logger.info("🔧 初始化 ddddocr 验证码识别库")
        ocr = ddddocr.DdddOcr(ocr=True, show_ad=False)
        det = ddddocr.DdddOcr(det=True, show_ad=False)
        logger.info("✅ ddddocr 初始化成功")

        driver = init_selenium(config, account.username)
        inject_stealth_js(driver, config)
        wait = WebDriverWait(driver, config["timeout"])

        # 创建临时目录
        temp_dir = tempfile.mkdtemp(prefix="rainyun-")
        logger.info(f"📁 临时目录: {temp_dir}")

        # 构建上下文
        ctx = RuntimeContext(
            driver=driver,
            wait=wait,
            ocr=ocr,
            det=det,
            temp_dir=temp_dir,
            config=config
        )


        # 执行登录（失败重试一次，规避偶发的渲染/网络抖动）
        result.login_success = do_login(ctx, account.username, account.password)
        if not result.login_success:
            logger.warning("⚠️  登录失败，准备重试一次...")
            time.sleep(3)
            result.login_success = do_login(ctx, account.username, account.password)
        if not result.login_success:
            result.error_msg = "登录失败"
            logger.error("❌ 登录失败，跳过该账号")
            return result

        
        if config['signin_getpoints_by_api']:
            if account.api_key:
                try:
                    logger.info("🔍 正在获取签到前积分...")
                    api = RainyunAPI(account.api_key, config)
                    result.points_before = api.get_user_points()
                    logger.info(f"💰 签到前积分: {result.points_before} （约 {result.points_before / config['points_to_cny_rate']:.2f} 元）")
                except Exception as e:
                    logger.warning(f"⚠️  获取初始积分失败: {e}")
            else:
                logger.warning("⚠️  已开启 API 查积分但未配置 API Key，积分将显示为 0")
        else:
            logger.info("🔍 正在获取签到前积分...")
            result.points_before = get_user_points_by_local(ctx)

        # 执行签到
        result.sign_in_success = do_sign_in(ctx)
        if not result.sign_in_success:
            result.error_msg = "签到失败"
            logger.error("❌ 签到失败")
            return result

        if config['signin_getpoints_by_api']:
            if account.api_key:
                try:
                    logger.info(f"⏳ 签到完成后延时 1 分钟 等待后台服务器缓存更新！")
                    time.sleep(60)
                    logger.info("🔍 正在获取签到后积分...")
                    api = RainyunAPI(account.api_key, config)
                    result.points_after = api.get_user_points()
                    result.points_earned = result.points_after - result.points_before
                    logger.info(f"💰 当前积分: {result.points_after} (本次获得 {result.points_earned} 分)")
                    logger.info(f"💵 约合人民币: {result.points_after / config['points_to_cny_rate']:.2f} 元")
                except Exception as e:
                    logger.warning(f"⚠️  获取最终积分失败: {e}")
        else:
            logger.info("🔍 正在获取签到后积分...")
            result.points_after = get_user_points_by_local(ctx)
            result.points_earned = result.points_after - result.points_before

        # 执行自动续费（如果启用）
        result.auto_renew_enabled = account.auto_renew
        if account.auto_renew and account.api_key:
            result.renew_summary = execute_auto_renew(account, config)
        elif account.auto_renew and not account.api_key:
            result.renew_summary = "未配置API Key，跳过续费"
            logger.warning("⚠️  该账号已启用自动续费但未配置 API Key，跳过续费")

        logger.info(f"✅ 账号 {account.username} 处理完成")
        return result

    except Exception as e:
        result.error_msg = f"异常: {str(e)}"
        logger.error(f"❌ 账号处理异常: {e}", exc_info=True)
        return result

    finally:
        # 清理资源
        if driver:
            try:
                driver.quit()
                logger.info(f"🔒 浏览器已关闭")
            except Exception as e:
                logger.warning(f"⚠️  关闭浏览器失败: {e}")

        if temp_dir:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
                logger.info(f"🗑️  临时文件已清理")
            except Exception as e:
                logger.warning(f"⚠️  清理临时文件失败: {e}")

        logger.info("=" * 80)


def generate_summary_report(results: List[AccountResult], config: dict) -> str:
    """
    生成汇总报告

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

    lines.append(f"\n📈 总体统计:")
    lines.append(f"  总账号数: {total}")
    lines.append(f"  ✅ 成功: {success}")
    lines.append(f"  ❌ 失败: {failed}")

    # 积分统计
    total_points_before = sum(r.points_before for r in results)
    total_points_after = sum(r.points_after for r in results)
    total_earned = sum(r.points_earned for r in results)

    if total_points_after > 0:
        lines.append(f"\n💰 积分统计:")
        lines.append(f"  签到前总积分: {total_points_before}")
        lines.append(f"  签到后总积分: {total_points_after}")
        lines.append(f"  本次获得: {total_earned} 分")
        lines.append(f"  约合人民币: {total_points_after / config['points_to_cny_rate']:.2f} 元")

    # 各账号详情
    lines.append(f"\n📋 各账号详情:")
    lines.append("-" * 60)

    for idx, result in enumerate(results, 1):
        lines.append(f"\n【账号 {idx}】 {result.username}")

        if result.is_success():
            lines.append(f"  状态: ✅ 成功")
            if result.points_after > 0:
                lines.append(f"  积分: {result.points_before} → {result.points_after} (+{result.points_earned})")
            if result.auto_renew_enabled:
                lines.append(f"  自动续费: ✅ 已启用")
                if result.renew_summary:
                    for line in result.renew_summary.splitlines():
                        lines.append(f"    {line}")
            else:
                lines.append(f"  自动续费: ⏭️  未启用")
        else:
            lines.append(f"  状态: ❌ 失败")
            lines.append(f"  原因: {result.error_msg}")

    lines.append("\n" + "=" * 20)
    lines.append(f"📅 执行时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("=" * 20)

    return "\n".join(lines)


def send_notification(title: str, content: str):
    """
    发送通知（可扩展对接青龙面板通知）

    Args:
        title: 通知标题
        content: 通知内容
    """
    try:
        # QLAPI 由青龙面板运行环境注入，无需在本文件中定义或导入；
        # 非青龙环境（如本地直接运行）下会抛 NameError，由外层 except 兜底为仅打印日志。
        try:
            print(QLAPI.notify(title, content))
            logger.info("✅ 通知已发送（青龙面板notify）")
            return
        except ImportError:
            pass

        # 导入青龙面板的notify模块失败，本地输出日志
        logger.info("=" * 60)
        logger.info("📬 执行结果通知:")
        logger.info("-" * 60)
        logger.info(content)
        logger.info("=" * 60)
        logger.info("💡 提示: 如需推送通知，请在青龙面板配置通知渠道")

    except Exception as e:
        logger.warning(f"⚠️  发送通知失败: {e}")


def main():
    """主函数"""
    # 记录开始时间
    start_time = time.time()

    init_logger()

    # 加载配置
    config = Config().config

    # 解析账号
    accounts = parse_accounts(config)

    # 存储所有账号的执行结果
    all_results: List[AccountResult] = []

    # 依次处理每个账号
    for idx, account in enumerate(accounts, 1):
        logger.info(f"{'#'*80}")
        logger.info(f"第 {idx}/{len(accounts)} 个账号")
        logger.info(f"{'#'*80}")

        try:
            result = sign_in_rainyun(account, config)
            all_results.append(result)
        except Exception as e:
            logger.error(f"账号 {account.username} 处理失败: {e}")
            # 即使失败也要记录结果
            failed_result = AccountResult(
                username=account.username,
                error_msg=f"未知异常: {str(e)}"
            )
            all_results.append(failed_result)

        # 账号间间隔
        if idx < len(accounts):
            interval = random.uniform(3, 6)
            logger.info(f"⏳ 等待 {interval:.1f} 秒后处理下一个账号...")
            time.sleep(interval)
        logger.info("\n\n")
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