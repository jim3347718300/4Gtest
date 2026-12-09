#requires -Version 5.1
<#
.SYNOPSIS
    构建 4Gtest Windows x64 onedir 程序与 Inno Setup 安装包。

.DESCRIPTION
    默认使用 PATH 中的 python（64 位，3.11+）。构建前会检查/安装
    packaging\requirements-build.txt 中的固定版本构建依赖，然后执行：
      1. PyInstaller -> dist\4Gtest\4Gtest.exe
      2. 校验必须存在的运行时文件，禁止数据库/日志/照片/gui.ini/.bat 混入
      3. Inno Setup 6 -> dist\4Gtest-Setup-1.38.exe
      4. 生成 dist\SHA256SUMS.txt

.PARAMETER Python
    用于构建的 Python 解释器路径，默认 "python"。

.PARAMETER SkipDependencyInstall
    跳过 pip install，仅校验依赖已存在（离线构建时使用）。

.PARAMETER SkipInstaller
    只构建 dist\4Gtest，不编译安装包。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1
#>
[CmdletBinding()]
param(
    [string]$Python = "python",
    [switch]$SkipDependencyInstall,
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$Version = "1.38"
$Version4 = "1.38.0.0"
$AppName = "4Gtest"

$Root = Split-Path -Parent $PSScriptRoot
$Packaging = $PSScriptRoot
$Dist = Join-Path $Root "dist"
$Build = Join-Path $Root "build"
$AppDir = Join-Path $Dist $AppName
$ExePath = Join-Path $AppDir "4Gtest.exe"
$SetupPath = Join-Path $Dist "4Gtest-Setup-$Version.exe"

Set-Location -LiteralPath $Root

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )
    Write-Host "==> $Label" -ForegroundColor Cyan
    # PowerShell 5.1 会把原生程序写到 stderr 的正常日志当成 ErrorRecord；
    # PyInstaller 的 INFO 走 stderr，临时关闭 Stop 才能用退出码判断成败。
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Command
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($LASTEXITCODE -ne 0) {
        throw "$Label 失败（退出码 $LASTEXITCODE）"
    }
}

Write-Host "4Gtest $Version Windows x64 构建" -ForegroundColor Green
Write-Host "项目目录：$Root"
Write-Host "Python   ：$Python"

# ---------------------------------------------------------------------------
# 1. 环境检查与依赖
# ---------------------------------------------------------------------------
& $Python -c "import sys, platform; assert sys.version_info[:2] >= (3, 11), sys.version; assert sys.maxsize > 2**32, '需要 64 位 Python'; print('Python', sys.version.split()[0], platform.architecture()[0])"
if ($LASTEXITCODE -ne 0) {
    throw "Python 检查失败：需要 64 位 Python 3.11+。"
}

& $Python -c "import PyQt5, pypdfium2, PyInstaller; print('deps-ok')" 2>$null
if ($LASTEXITCODE -ne 0) {
    if ($SkipDependencyInstall) {
        throw "构建依赖不完整，且指定了 -SkipDependencyInstall。请先执行：$Python -m pip install -r packaging\requirements-build.txt"
    }
    Invoke-Checked "安装构建依赖" {
        & $Python -m pip install -r (Join-Path $Packaging "requirements-build.txt")
    }
}

# ---------------------------------------------------------------------------
# 2. 清理并构建 onedir
# ---------------------------------------------------------------------------
if (Test-Path -LiteralPath $Build) {
    Write-Host "==> 清理 build" -ForegroundColor Cyan
    Remove-Item -LiteralPath $Build -Recurse -Force
}
if (Test-Path -LiteralPath $Dist) {
    Write-Host "==> 清理 dist" -ForegroundColor Cyan
    Remove-Item -LiteralPath $Dist -Recurse -Force
}

Invoke-Checked "PyInstaller onedir 打包" {
    & $Python -m PyInstaller --noconfirm --clean (Join-Path $Packaging "4gtest.spec")
}

if (-not (Test-Path -LiteralPath $ExePath)) {
    throw "未生成主程序：$ExePath"
}

# ---------------------------------------------------------------------------
# 3. 产物完整性 / 禁止项检查
# ---------------------------------------------------------------------------
Write-Host "==> 校验运行时文件" -ForegroundColor Cyan
$required = @(
    "4Gtest.exe",
    "_internal\db\schema.sql",
    "_internal\tools\platform-tools\adb.exe",
    "_internal\tools\platform-tools\AdbWinApi.dll",
    "_internal\tools\platform-tools\AdbWinUsbApi.dll",
    "_internal\apk\cellprobe-1.4.0.apk",
    "_internal\pypdfium2_raw\pdfium.dll",
    "_internal\PyQt5\Qt5\plugins\platforms\qwindows.dll",
    "_internal\docs\EULA.txt",
    "_internal\docs\README-Windows.md",
    "_internal\docs\INNO_CHINESE_LICENSE.txt"
)
$missing = @()
foreach ($relative in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $AppDir $relative))) {
        $missing += $relative
    }
}
if ($missing.Count -gt 0) {
    throw "打包产物缺少文件：`n$($missing -join "`n")"
}

$pythonDll = Get-ChildItem -LiteralPath $AppDir -Recurse -File -Filter "python3*.dll" | Select-Object -First 1
if ($null -eq $pythonDll) {
    throw "打包产物缺少 Python 运行时 DLL（python3*.dll）。"
}
$vcRuntime = Get-ChildItem -LiteralPath $AppDir -Recurse -File | Where-Object {
    $_.Name -like "vcruntime140*.dll" -or $_.Name -like "msvcp140*.dll"
} | Select-Object -First 1
if ($null -eq $vcRuntime) {
    Write-Warning "未发现 VC++ 运行时 DLL；请确认目标机已安装 VC++ 2015-2022 x64 运行库，或在 spec 中补充。"
}

$forbiddenPaths = @(
    "survey_data.db",
    "gui.ini",
    "logs",
    "photos",
    "backups"
)
$foundForbidden = @()
foreach ($relative in $forbiddenPaths) {
    $path = Join-Path $AppDir $relative
    if (Test-Path -LiteralPath $path) {
        $foundForbidden += $relative
    }
}
$forbiddenFiles = Get-ChildItem -LiteralPath $AppDir -Recurse -File | Where-Object {
    $_.Extension -in @(".db", ".db-wal", ".db-shm", ".4gproj", ".bat", ".ini") -or
    $_.Name -like "survey_data.db*" -or
    $_.Name -eq "gui.ini"
}
if ($foundForbidden.Count -gt 0 -or @($forbiddenFiles).Count -gt 0) {
    $details = @($foundForbidden) + @($forbiddenFiles | ForEach-Object { $_.FullName.Substring($AppDir.Length + 1) })
    throw "打包产物包含禁止项（数据库/日志/照片/配置/批处理）：`n$($details -join "`n")"
}

$appBytes = (Get-ChildItem -LiteralPath $AppDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Host ("应用目录校验通过：{0:N1} MB" -f ($appBytes / 1MB)) -ForegroundColor Green

# ---------------------------------------------------------------------------
# 4. Inno Setup 安装包
# ---------------------------------------------------------------------------
if (-not $SkipInstaller) {
    $isccCandidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    $iscc = $null
    foreach ($candidate in $isccCandidates) {
        if (Test-Path -LiteralPath $candidate) {
            $iscc = $candidate
            break
        }
    }
    if ($null -eq $iscc) {
        $command = Get-Command iscc -ErrorAction SilentlyContinue
        if ($null -ne $command) {
            $iscc = $command.Source
        }
    }
    if ($null -eq $iscc) {
        throw "未找到 Inno Setup 6 的 ISCC.exe。请安装 Inno Setup 6，或使用 -SkipInstaller 只构建应用目录。"
    }

    Write-Host "==> 编译 Inno Setup 安装包" -ForegroundColor Cyan
    & $iscc "/DAppVersion=$Version" "/DAppVersion4=$Version4" (Join-Path $Packaging "4gtest_installer.iss")
    $isccExit = $LASTEXITCODE
    # Inno Setup 6.7.x 在部分环境中成功编译后仍返回 1；以产物是否存在为准。
    if (-not (Test-Path -LiteralPath $SetupPath)) {
        throw "Inno Setup 编译失败（退出码 $isccExit），未生成安装包：$SetupPath"
    }
    if ($isccExit -ne 0) {
        Write-Warning "ISCC 返回退出码 $isccExit，但安装包已成功生成，继续校验产物。"
    }
}

# ---------------------------------------------------------------------------
# 5. 校验和与摘要
# ---------------------------------------------------------------------------
$hashTargets = @($ExePath)
if (Test-Path -LiteralPath $SetupPath) {
    $hashTargets += $SetupPath
}
$hashes = foreach ($target in $hashTargets) {
    $hash = Get-FileHash -LiteralPath $target -Algorithm SHA256
    "$($hash.Hash.ToLower())  $(Split-Path -Leaf $target)"
}
$hashes | Set-Content -LiteralPath (Join-Path $Dist "SHA256SUMS.txt") -Encoding ascii

Write-Host ""
Write-Host "构建完成" -ForegroundColor Green
Write-Host "应用目录：$AppDir"
Write-Host "主程序  ：$ExePath"
if (Test-Path -LiteralPath $SetupPath) {
    Write-Host "安装包  ：$SetupPath"
}
Write-Host "校验和  ：$(Join-Path $Dist 'SHA256SUMS.txt')"
