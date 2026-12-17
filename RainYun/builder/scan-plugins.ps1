# RainYun 插件配置生成器 · 一次性扫描脚本
# 作用：扫描 RainYun/plugins/ 下的插件文件夹，把卡片源码写进 plugins-manifest.js（生成器页面自动读取），
#       然后用默认浏览器打开生成器页面。只跑一次就退出，不驻留任何进程。
# 调用：由「启动配置生成器.vbs」隐藏运行；也可在 PowerShell 手动运行排查（-NoOpen 只扫描不开浏览器）。
param([switch]$NoOpen)
$ErrorActionPreference = 'Stop'
$builder = $PSScriptRoot                      # 本脚本所在：主脚本包内 builder/
$pkg = Split-Path -Parent $builder            # 主脚本包目录（RainYun.py 与 plugins/ 所在）
$pluginsDir = Join-Path $pkg 'plugins'

# 与宿主 PluginManager 同一规则：plugins/ 下含 index.py 的一级子文件夹才是插件；
# config-card.js 是它的配置卡片（可选）；_ 与 . 前缀文件夹不扫描（模板 / 草稿）
$plugins = @()
if (Test-Path -LiteralPath $pluginsDir) {
  foreach ($dir in (Get-ChildItem -LiteralPath $pluginsDir -Directory | Where-Object { $_.Name -notlike '.*' -and $_.Name -notlike '_*' } | Sort-Object Name)) {
    if (-not (Test-Path -LiteralPath (Join-Path $dir.FullName 'index.py'))) { continue }
    $cardPath = Join-Path $dir.FullName 'config-card.js'
    $cardSource = $null
    if (Test-Path -LiteralPath $cardPath) { $cardSource = [System.IO.File]::ReadAllText($cardPath) }
    $plugins += @{ name = $dir.Name; hasIndex = $true; card = $null; cardSource = $cardSource }
  }
}

$manifest = @{ ok = $true; scannedAt = (Get-Date -Format 'yyyy-MM-dd HH:mm'); plugins = @($plugins) }
$json = ConvertTo-Json -InputObject $manifest -Depth 4
[System.IO.File]::WriteAllText((Join-Path $builder 'plugins-manifest.js'), 'window.RAINYUN_PLUGINS_MANIFEST = ' + $json + ';', (New-Object System.Text.UTF8Encoding($false)))

if (-not $NoOpen) { Start-Process (Join-Path $builder 'config-generator.html') }
