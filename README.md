# 🌧️ 雨云自动签到（青龙面板版）

基于 Selenium 的雨云（RainYun）多账号自动签到脚本，适配青龙面板运行，支持新版 Cap 人机验证、登录滑块识别与服务器自动续费。

> 本项目为二次开发，思路参考 [fatekey/Rainyun-Qiandao](https://github.com/fatekey/Rainyun-Qiandao)。仅作为学习参考，请勿用于其他用途。

---

## ✨ 功能特性

### 🎯 核心功能

- ✅ **多账号签到**：按配置顺序逐个执行，账号之间自动随机间隔
- ✅ **新版 Cap 人机验证**：干净浏览器模式（Xvfb 有头渲染）通过 PoW 验证
- ✅ **登录验证码识别**：腾讯滑块使用 `ddddocr` + OpenCV 特征匹配自动完成
- ✅ **服务器自动续费**：基于 API Key 检查到期时间，剩余天数不足时自动续费

### 🛡️ 安全保障

- ✅ **积分余额保护**：续费后积分不得低于设定值，避免积分耗尽
- ✅ **续费黑名单**：可按服务器 ID 排除不想续费的机器
- ✅ **积分统计**：支持 API 查询或页面识别，输出签到前后积分与折合人民币
- ✅ **汇总报告与通知**：执行结束生成报告，青龙配置了通知渠道时自动推送

---

## 📁 目录结构

```
.
├── RainYun/
│   └── RainYun.py          # 主脚本（单文件）
├── tools/
│   └── stealth.min.js      # 旧模式使用的反检测脚本（干净模式不需要）
├── config-generator.html   # 配置生成器（浏览器打开即可用）
├── LICENSE
└── README.md
```

---

## 🚀 依赖安装

### 🐍 Python 依赖

青龙面板「依赖管理 → Python3」中安装：

```
opencv-python ddddocr requests selenium
```

或手动安装：

```bash
pip install opencv-python ddddocr requests selenium
```

### 🐧 系统依赖

青龙面板「依赖管理 → Linux」中安装，或终端执行：

```bash
apt update && apt install -y chromium chromium-driver xvfb
```

> ⚠️ `chromium` 与 `chromium-driver` 版本必须一致，可用 `chromium --version` 与 `chromedriver --version` 核对。
> 脚本固定使用 `/usr/bin/chromedriver`，若安装在其他路径需要自行调整。

---

## 📦 部署方式

### 方式 A：订阅模式（推荐）

<details>
<summary>点击展开配置步骤</summary>

1. 进入青龙面板 → **订阅管理** → **创建订阅**

2. 填写订阅配置：

| 字段 | 填写内容 |
| --- | --- |
| 名称 | `雨云签到` |
| 链接 | `https://github.com/LMTXQ/Rainyun-QingLong.git` |
| 白名单 | `RainYun`（旧模式需改用 `RainYun\|tools`） |
| 分支 | `main` |
| 定时规则 | `0 2 * * *`（每天凌晨 2 点拉取更新） |

3. 保存后点击 **运行** 拉取脚本

4. 拉取后脚本位于 `/ql/scripts/RainYun/`，仓库自带 `ql_cron.json`，青龙会**自动创建定时任务**，无需手动添加

</details>

### 方式 B：手动上传

<details>
<summary>点击展开上传步骤</summary>

1. 下载仓库全部文件到本地

2. 上传到青龙面板脚本目录：

```
/ql/scripts/
└── RainYun/
    ├── RainYun.py          # 主脚本
    ├── tools/
    │   └── stealth.min.js  # 仅旧模式需要
    └── ...
```

3. **手动创建定时任务**（见「使用方法」）

</details>

---

## ⚙️ 配置

脚本只读取一个环境变量 **`RAINYUN_CONFIG`**，值为 JSON 对象。在青龙面板「环境变量」中新建该变量即可。

### 👤 账号格式

`accounts` 中每个账号是一个数组，后三项可选：

```json
[["账号1", "密码1", "true", "API_Key_1", "9768|5432"],
 ["账号2", "密码2", "false"]]
```

| 位置 | 含义 | 是否必填 |
| --- | --- | --- |
| 1 | 登录账号（手机号/邮箱） | 是 |
| 2 | 登录密码 | 是 |
| 3 | 是否自动续费（`true`/`false`） | 否，默认 `false` |
| 4 | API Key（用于积分查询与自动续费） | 否 |
| 5 | 续费黑名单，多个服务器 ID 用 `\|` 分隔 | 否 |

> 💡 自动续费依赖 API Key，未配置 API Key 时会跳过续费并在日志中提示。
> API Key 在雨云控制台「个人中心 → API 密钥」中创建。

### 🔧 完整配置项

除 `accounts` 外，以下字段均为可选，未填写时使用默认值。

<details>
<summary>点击展开全部参数</summary>

**基础配置**

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `timeout` | `20` | 页面元素等待超时（秒） |
| `max_delay` | `5` | 每个账号签到前的随机延时上限（分钟），另叠加 0–60 秒随机秒数 |
| `clean_browser` | `true` | 浏览器模式，见「浏览器模式说明」 |

**登录验证码**

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `similarity_threshold` | `0.4` | 滑块验证码相似度阈值，低于该值判定识别失败并重试 |
| `captcha_retry_limit` | `10` | 验证码重试次数，`-1` 表示无限重试 |
| `captcha_retry_timeout` | `60` | 验证码重试的最大退避时长（秒） |
| `download_max_retries` | `3` | 验证码图片下载重试次数 |
| `download_retry_delay` | `2` | 下载重试间隔（秒） |
| `download_timeout` | `10` | 图片下载超时（秒） |

**API 与续费**

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `api_base_url` | `https://api.v2.rainyun.com` | 雨云 API 地址 |
| `api_request_timeout` | `10` | API 请求超时（秒） |
| `api_max_retries` | `3` | API 请求重试次数 |
| `api_retry_delay` | `2` | API 重试间隔（秒） |
| `renew_days` | `7` | 每次续费天数 |
| `renew_threshold_days` | `3` | 剩余天数 ≤ 该值时触发续费 |
| `min_points_reserve` | `5000` | 续费后积分不得低于该值 |

**其他**

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `points_to_cny_rate` | `2000` | 多少积分折合 1 元，仅用于日志显示 |
| `signin_getpoints_by_api` | `true` | `true` 走 API 查积分（需 API Key），`false` 走页面识别 |
| `stealth_js_path` | `../tools/stealth.min.js` | 反检测脚本路径（相对主脚本目录），**仅 `clean_browser=false` 时生效** |

</details>

### 📝 配置示例

<details>
<summary>点击展开示例</summary>

**单账号 + 自动续费**

```json
{
  "accounts": [["13800000000", "password", "true", "your_api_key"]]
}
```

**多账号 + 部分续费 + 自定义延时**

```json
{
  "accounts": [
    ["user1@qq.com", "pwd1", "true", "key1", "9768|5432"],
    ["user2@qq.com", "pwd2", "false"]
  ],
  "max_delay": 2,
  "renew_threshold_days": 5
}
```

**仅签到，不续费**

```json
{
  "accounts": [["user@qq.com", "password"]]
}
```

</details>

### 🧩 配置生成器

用浏览器打开 `config-generator.html`，可视化填写账号与参数，点击「复制」后粘贴到青龙面板的 `RAINYUN_CONFIG` 变量值中。

- 支持导入已有配置（新版 JSON、旧版数组均可）
- 支持「精简模式」，只导出与默认值不同的字段
- 数据仅保存在本地浏览器（localStorage），不会上传

---

## 🎮 使用方法

1. 在青龙面板安装上方依赖
2. 新建环境变量 `RAINYUN_CONFIG`，值为上文 JSON
3. 新建定时任务，命令为：

```bash
python RainYun/RainYun.py
```

4. 建议定时时间设置在有随机延时余量的时段，例如 `30 8 * * *`

运行后日志会依次输出配置信息、账号列表、每个账号的登录 / 签到 / 续费过程，最后输出汇总报告。

---

## 🌐 浏览器模式说明

`clean_browser` 决定浏览器的启动方式，是能否通过 Cap 人机验证的关键。

| 模式 | 取值 | 行为 |
| --- | --- | --- |
| 干净模式（默认） | `true` | 自动启动 Xvfb 虚拟显示（`:99`，1920x1080x24），Chrome 有头运行、使用原生 UA、不注入指纹伪装脚本，仅清理 `cdc_` 标记 |
| 旧模式 | `false` | Chrome 无头运行，按账号确定性生成 UA，注入 `stealth.min.js` 反检测脚本 |

> ⚠️ **Cap 人机验证会检测自动化篡改**：注入 stealth、无头渲染都可能触发 `instr_timeout`（组件 20 秒内未应答）。因此默认使用干净模式，旧模式大概率无法通过验证，仅作为备用。

使用干净模式的前提是系统已安装 `Xvfb`；若启动失败，脚本会回退到无头模式并在日志中警告。

> `stealth_js_path` 默认值为 `../tools/stealth.min.js`，相对主脚本所在目录解析，即项目根目录下的 `tools/stealth.min.js`，与仓库文件位置一致。

---

## 📬 日志与通知

- 日志输出到标准输出，青龙面板可直接查看
- 若青龙面板已配置通知渠道（如 Telegram、Bark、企业微信），脚本会尝试通过 `QLAPI.notify` 推送汇总报告
- 未配置通知时，报告仅打印在日志中

<details>
<summary>点击展开报告示例</summary>

```
============================================================
📊 雨云签到任务执行报告
============================================================

📈 总体统计:
  总账号数: 2
  ✅ 成功: 2
  ❌ 失败: 0

💰 积分统计:
  签到前总积分: 25000
  签到后总积分: 25500
  本次获得: 500 分

📋 各账号详情:
------------------------------------------------------------

【账号 1】 user1@qq.com
  状态: ✅ 成功
  积分: 12000 → 12250 (+250)
  自动续费: ✅ 已启用
    续费: 1 台成功, 0 台跳过, 0 台失败
    服务器 94757: 剩余 2 天，已续费 7 天
    到期时间: 2026-12-21 20:54:53

【账号 2】 user2@qq.com
  状态: ✅ 成功
  积分: 13000 → 13250 (+250)
  自动续费: ⏭️  未启用

============================================================
📅 执行时间: 2026-12-09 09:00:00
============================================================
```

</details>

---

## ❓ 常见问题

<details>
<summary><strong>Q: 日志出现「人机验证组件返回错误: Instrumentation timed out」</strong></summary>

Cap 的 instrumentation 脚本有 20 秒硬超时。常见原因：

1. 未使用干净模式（`clean_browser` 被设为 `false`）
2. 系统未安装 `Xvfb`，Chrome 实际以无头方式启动
3. 机器 CPU 资源紧张，验证脚本被饿死

建议确认 `clean_browser` 为 `true`，且 `apt list --installed | grep xvfb` 有输出。

</details>

<details>
<summary><strong>Q: 提示「未找到 chromedriver: /usr/bin/chromedriver」</strong></summary>

执行：

```bash
apt update && apt install -y chromium chromium-driver xvfb
```

并确认两个包版本一致。

</details>

<details>
<summary><strong>Q: 登录时滑块验证码一直失败</strong></summary>

可适当降低 `similarity_threshold`（如 `0.3`）或提高 `captcha_retry_limit`（`-1` 为无限重试）。若长期失败，通常是雨云调整了验证码样式，需要更新识别逻辑。

</details>

<details>
<summary><strong>Q: 签到显示成功但积分没变</strong></summary>

使用 API 查积分时，后台存在缓存延迟，脚本在签到后固定等待 60 秒再查询。若仍无变化，可稍后手动核对。

</details>

<details>
<summary><strong>Q: 自动续费没有执行</strong></summary>

依次检查：

1. 该账号第 3 项是否为 `true`
2. 第 4 项是否填写了有效 API Key
3. 服务器是否在续费黑名单中
4. 续费后积分是否会低于 `min_points_reserve`

</details>

<details>
<summary><strong>Q: 多账号运行很慢</strong></summary>

主要耗时来自随机延时与 Cap 求解。可调小 `max_delay`，但建议保留一定随机性。

</details>

<details>
<summary><strong>Q: 通知没有收到</strong></summary>

1. 检查青龙面板「配置文件 → config.sh」中的通知变量名是否正确（区分大小写）
2. 确认 Token / Key 是否有效
3. 在青龙面板「系统通知」中手动测试
4. 查看脚本日志是否有「发送通知失败」提示

</details>

---

## 📝 更新日志

<details open>
<summary><strong>当前版本</strong></summary>

- ✅ 适配雨云新版 **Cap 人机验证**，引入干净浏览器模式（Xvfb 有头 + 不注入 stealth）
- ✅ 新增 `clean_browser` 配置项，替代独立的 `CLEAN_BROWSER` 环境变量
- ✅ 配置统一为单一环境变量 `RAINYUN_CONFIG`，移除旧版 `RAINYUN_ACCOUNT`
- ✅ 主脚本重构为单文件 `RainYun/RainYun.py`
- ✅ 新增配置生成器 `config-generator.html`
- ✅ 签到积分识别适配新版页面结构
- ✅ 续费摘要输出格式优化，多服务器逐块展示
- ✅ 修复 Xvfb 进程残留、验证码刷新无等待等问题

</details>

<details>
<summary><strong>历史版本</strong></summary>

- v2.0.0：多账号管理、账号级续费开关、验证码重试配置、积分余额保护、多渠道通知
- v1.0.0：多账号轮询签到，容器环境迁移至青龙面板

</details>

---

## 🙏 致谢

### 项目演进

| 版本 | 作者 | 仓库 | 贡献 |
| --- | --- | --- | --- |
| 原版 | SerendipityR | [Rainyun-Qiandao](https://github.com/SerendipityR-2022/Rainyun-Qiandao) | 初始 Python 版本 |
| 二改 | fatekey | [Rainyun-Qiandao](https://github.com/fatekey/Rainyun-Qiandao) | Docker 化改造 |
| 三改 | Jielumoon | [Rainyun-Qiandao](https://github.com/Jielumoon/Rainyun-Qiandao) | 稳定性优化 + 自动续费 |
| 本版本 | LMTXQ | [Rainyun-QingLong](https://github.com/LMTXQ/Rainyun-QingLong) | 青龙适配 + Cap 验证 + 单文件重构 |

感谢所有为本项目提供帮助和建议的开发者 ❤️

---

## ⚠️ 免责声明

- 本项目仅供 **学习交流** 使用，请勿用于商业用途
- 使用本脚本所产生的 **一切后果** 由使用者自行承担，包括但不限于账号异常、积分变动、服务条款风险
- 作者不对任何损失或法律问题负责，请遵守雨云官网的用户协议

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。

---

<div align="center">

**如果这个项目对你有帮助，请给个 ⭐ Star 支持一下！**

</div>
