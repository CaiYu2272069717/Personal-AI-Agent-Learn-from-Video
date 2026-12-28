<#
.SYNOPSIS
    拾零（Shiling）Windows 一键打包脚本

.PARAMETER Mode
    onedir（默认，推荐：生成便携目录 + 自动打成 zip，启动快、误报少）
    onefile（生成单个 Shiling.exe）

.PARAMETER Version
    发布版本号，默认 0.4.0

.EXAMPLE
    .\scripts\build_exe.ps1
    .\scripts\build_exe.ps1 -Mode onefile -Version 0.4.0
#>
param(
    [ValidateSet("onedir", "onefile")]
    [string]$Mode = "onedir",
    [string]$Version = "0.4.0"
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Host "[ERROR] 未找到虚拟环境: $Python" -ForegroundColor Red
    Write-Host "请先创建并安装依赖：python -m venv .venv && .venv\Scripts\python.exe -m pip install -r requirements.txt"
    exit 1
}

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  拾零 · Shiling 一键打包 ($Mode / v$Version)" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# 1. 确保 PyInstaller 已安装
& $Python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[1/4] 正在安装 PyInstaller..." -ForegroundColor Yellow
    & $Python -m pip install --upgrade pyinstaller
    if ($LASTEXITCODE -ne 0) { exit 1 }
} else {
    Write-Host "[1/4] PyInstaller 已就绪" -ForegroundColor Green
}

# 2. 生成应用图标
Write-Host "[2/4] 生成拾零应用图标 (.ico)..." -ForegroundColor Yellow
& $Python (Join-Path $Root "scripts\make_icon.py")
if ($LASTEXITCODE -ne 0) { exit 1 }

# 3. 执行 PyInstaller 构建
Write-Host "[3/4] 正在打包 Shiling.exe ($Mode)..." -ForegroundColor Yellow
$env:SHILING_BUILD_MODE = $Mode
if (Test-Path (Join-Path $Root "build")) { Remove-Item -Recurse -Force (Join-Path $Root "build") }
if (Test-Path (Join-Path $Root "dist"))  { Remove-Item -Recurse -Force (Join-Path $Root "dist") }

& $Python -m PyInstaller --noconfirm --clean (Join-Path $Root "shiling.spec")
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] PyInstaller 打包失败" -ForegroundColor Red
    exit 1
}

# 4. 整理发布产物到 release/
$ReleaseDir = Join-Path $Root "release"
New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

Write-Host "[4/4] 整理发布产物..." -ForegroundColor Yellow
if ($Mode -eq "onefile") {
    $SrcExe = Join-Path $Root "dist\Shiling.exe"
    $OutExe = Join-Path $ReleaseDir "Shiling-v$Version-win64.exe"
    Copy-Item -Force $SrcExe $OutExe
    $SizeMB = [math]::Round((Get-Item $OutExe).Length / 1MB, 1)
    Write-Host ""
    Write-Host "打包完成！单文件产物：" -ForegroundColor Green
    Write-Host "  $OutExe ($SizeMB MB)" -ForegroundColor White
} else {
    $DistFolder = Join-Path $Root "dist\Shiling"
    $QuickStart = @"
拾零（Shiling）v$Version Windows 便携版
=====================================

1. 双击 Shiling.exe 启动，程序会自动打开浏览器进入拾零界面（默认端口 18632，若端口被占用会自动顺延）。
2. 首次使用请前往「设置」页面填入你的模型 API Key（支持 OpenAI Chat / OpenAI Responses / Anthropic 协议及自定义请求头）。
3. 你的配置文件（config.local.json）、知识库（library/、data/）和对话记录都会保存在 Shiling.exe 同级目录，完全本地存储。
4. 若需解析本地音视频或提取音频，请确保系统已安装 ffmpeg（或在设置中配置云端接口）。
5. 关闭命令行窗口即可停止服务。
"@
    Set-Content -Path (Join-Path $DistFolder "使用说明.txt") -Value $QuickStart -Encoding UTF8

    $ZipPath = Join-Path $ReleaseDir "Shiling-v$Version-win64-portable.zip"
    if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
    Compress-Archive -Path "$DistFolder\*" -DestinationPath $ZipPath -CompressionLevel Optimal
    $SizeMB = [math]::Round((Get-Item $ZipPath).Length / 1MB, 1)

    Write-Host ""
    Write-Host "打包完成！" -ForegroundColor Green
    Write-Host "  可直接运行目录: $DistFolder\Shiling.exe" -ForegroundColor White
    Write-Host "  GitHub Release 压缩包: $ZipPath ($SizeMB MB)" -ForegroundColor White
}

Write-Host ""
Write-Host "提示：请勿将 release/ 或 .exe 提交到 Git 仓库，请通过 GitHub Releases 上传发布。" -ForegroundColor DarkGray
