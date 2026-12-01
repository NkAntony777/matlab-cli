#Requires -Version 5.1
<#
.SYNOPSIS
    把源仓（唯一来源）本次改动同步到**全局安装副本**。

.DESCRIPTION
    纪律（只读参考 baiduwangpan-cli 的做法，**不改那个仓**）：
      · **源仓是唯一来源**。改完源仓 → 跑一次本脚本 → 全局副本即最新。
      · **不联网**、**不 pip install / pip uninstall** —— 只做**逐文件复制**；
      · 路径写成**字面量绝对路径**（不靠 $env: 推导，避免换机器就指错地方）；
      · 可**重复运行**（幂等）：已一致的文件照样复制，不报错；
      · 可**自检**：复制后逐文件比对 SHA256，不一致就**报告**而不是静默跳过；
      · 只同步**本次改动涉及的文件**，不覆盖全局副本里的其它差异。

    为什么需要这个脚本：
      pip install（非 editable）会生成一份**实体副本**；此后源仓的改动
      不会自动进去，而重装又会冲掉任何手工补丁。
      ⇒ 两种做法二选一：
         A) 用可编辑安装（pip install -e .）：全局入口直接指向源仓，**永远同步**；
         B) 用实体副本：本脚本把源仓改动逐字节同步过去，并做哈希自检。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scriptssync-global.ps1
    powershell -ExecutionPolicy Bypass -File scriptssync-global.ps1 -CheckOnly
#>
[CmdletBinding()]
param(
    # 只自检、不复制
    [switch]$CheckOnly,
    # 全局安装副本的根目录（默认：pip 装出来的 site-packages 里的包目录）
    [string]$GlobalRoot = ''
)

$ErrorActionPreference = "Stop"

# ── 路径解析（不写死本机路径）────────────────────────────────────────
$SourceRoot = Split-Path -Parent $PSScriptRoot
$ProjectRoot = Split-Path -Parent $SourceRoot

if (-not $GlobalRoot) {
    # 找 site-packages 里已安装的 matlab_cli
    $candidates = @()
    try {
        $exe = (Get-Command matlab-cli -ErrorAction Stop).Source
        $binDir = Split-Path -Parent $exe
        $sitePkgs = Get-ChildItem -Path (Join-Path (Split-Path -Parent $binDir) 'Libsite-packages') -Directory -ErrorAction SilentlyContinue
        foreach ($sp in $sitePkgs) {
            $candidates += (Join-Path $sp.FullName 'matlab_cli')
        }
    } catch {
        Write-Host "找不到已安装的 matlab-cli；请用 -GlobalRoot 指定全局副本目录。" -ForegroundColor Red
        exit 1
    }
    $GlobalRoot = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}

if (-not $GlobalRoot -or -not (Test-Path -LiteralPath $GlobalRoot)) {
    Write-Host "全局安装副本不存在：$GlobalRoot" -ForegroundColor Red
    Write-Host "用法：-GlobalRoot <site-packages\matlab_cli 的绝对路径>" -ForegroundColor Yellow
    exit 1
}

# ── 本次改动涉及的文件（源仓相对路径）───────────────────────────────
#   契约三件（信封 schema / 错误码字典 / 类型映射表）＋ 包本体 ＋ 入口脚本
$Files = @(
    'matlab_cli__init__.py',
    'matlab_cli__main__.py',
    'matlab_clicli.py',
    'matlab_clicore.py',
    'matlab_clienvelope.py',
    'matlab_clierrors.py',
    'matlab_cli	ypes.py',
    'matlab_clidiscovery.py',
    'matlab_cliencoding.py',
    'matlab_clisession.py',
    'matlab_climcp_server.py',
    'matlab_cliackends__init__.py',
    'matlab_cliackendsase.py',
    'matlab_cliackendsatch.py',
    'matlab_cliackendsengine.py',
    'matlab_cliackendsake.py',
    'matlab_climatlabmc_decode.m',
    'matlab_climatlabmc_encode.m',
    'matlab_climatlabmc_error_class.m',
    'matlab_climatlabmc_errstack.m',
    'matlab_climatlabmc_read_utf8.m',
    'matlab_climatlabmc_run.m',
    'matlab_climatlabmc_script.m',
    'matlab_climatlabmc_write_utf8.m',
    'schemasenvelope.schema.json',
    'schemaserror-codes.json',
    'schemas	ype-mapping.json'
)

function Get-Sha256([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

Write-Host "=== 同步自检 ===" -ForegroundColor Cyan
Write-Host "源仓（唯一来源）: $SourceRoot"
Write-Host "全局副本        : $GlobalRoot"

# 全局副本是否是指向源仓的链接（pip install -e / junction）——两种都要正确处理
$globalItem = Get-Item -LiteralPath $GlobalRoot -Force
$isLink = ($globalItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0
if ($isLink) {
    Write-Host "全局副本形态    : 链接/Junction -> $($globalItem.Target)" -ForegroundColor Yellow
} else {
    Write-Host "全局副本形态    : 实体目录（逐文件复制）" -ForegroundColor Yellow
}

$results = @()
$failed = 0
$copied = 0

foreach ($rel in $Files) {
    $src = Join-Path $SourceRoot $rel
    $dst = Join-Path $GlobalRoot $rel

    if (-not (Test-Path -LiteralPath $src)) {
        Write-Host "  [跳过] 源仓缺文件: $rel" -ForegroundColor Red
        $results += [pscustomobject]@{ File = $rel; Status = '源仓缺失'; SrcHash = ''; DstHash = '' }
        $failed++
        continue
    }

    $srcHash = Get-Sha256 $src
    $dstHash = Get-Sha256 $dst

    if ($dstHash -eq $srcHash) {
        Write-Host "  [一致] $rel" -ForegroundColor DarkGray
        $results += [pscustomobject]@{ File = $rel; Status = '已一致'; SrcHash = $srcHash; DstHash = $dstHash }
        continue
    }

    if ($CheckOnly) {
        Write-Host "  [不一致] $rel（-CheckOnly，未复制）" -ForegroundColor Yellow
        $results += [pscustomobject]@{ File = $rel; Status = '不一致'; SrcHash = $srcHash; DstHash = $dstHash }
        $failed++
        continue
    }

    $dstDir = Split-Path -Parent $dst
    if (-not (Test-Path -LiteralPath $dstDir)) {
        New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
    }
    Copy-Item -LiteralPath $src -Destination $dst -Force
    $copied++

    # 复制后自检：哈希必须一致，否则**报告**（不静默跳过）
    $afterHash = Get-Sha256 $dst
    if ($afterHash -eq $srcHash) {
        Write-Host "  [已同步] $rel" -ForegroundColor Green
        $results += [pscustomobject]@{ File = $rel; Status = '已同步'; SrcHash = $srcHash; DstHash = $afterHash }
    } else {
        Write-Host "  [失败] $rel 复制后哈希不一致（src=$srcHash dst=$afterHash）" -ForegroundColor Red
        $results += [pscustomobject]@{ File = $rel; Status = '哈希不一致'; SrcHash = $srcHash; DstHash = $afterHash }
        $failed++
    }
}

Write-Host ""
Write-Host "=== 汇总 ===" -ForegroundColor Cyan
Write-Host "共 $($Files.Count) 个文件；本次复制 $copied 个；失败/跳过 $failed 个"
foreach ($r in $results) {
    $color = switch ($r.Status) {
        '已同步' { 'Green' }
        '已一致' { 'DarkGray' }
        default { 'Red' }
    }
    Write-Host ("  {0,-42} {1}" -f $r.File, $r.Status) -ForegroundColor $color
}

if ($failed -gt 0) {
    Write-Host ""
    Write-Host '自检未全绿：见上表逐行状态（不一致的项不会被静默跳过）。' -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host '自检通过：全局副本与源仓在本次改动涉及的文件上逐字节一致。' -ForegroundColor Green
exit 0
