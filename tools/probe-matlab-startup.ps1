# 探针：MATLAB 启动选项逐项实测（Windows / R2026b）
$ErrorActionPreference = 'Continue'
$matlab = if ($env:MATLAB) { $env:MATLAB } else { 'matlab' }
$art = Join-Path (Split-Path $PSScriptRoot -Parent) 'artifacts\probe'
New-Item -ItemType Directory -Force -Path $art | Out-Null
$results = New-Object System.Collections.ArrayList

function Decode([byte[]]$b) {
  $u = [System.Text.Encoding]::UTF8.GetString($b)
  $g = [System.Text.Encoding]::GetEncoding(936).GetString($b)
  $hasUtf8Replacement = $u.Contains([char]0xFFFD)
  [PSCustomObject]@{ utf8=$u; gbk=$g; utf8_clean=(-not $hasUtf8Replacement) }
}

function Run-Matlab {
  param([string]$Label,[string[]]$A,[int]$TimeoutSec=240)
  $psi = [System.Diagnostics.ProcessStartInfo]::new()
  $psi.FileName = $matlab
  foreach ($x in $A) { [void]$psi.ArgumentList.Add($x) }
  $psi.UseShellExecute = $false
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.CreateNoWindow = $true
  $p = [System.Diagnostics.Process]::new()
  $p.StartInfo = $psi
  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  $started = $p.Start()
  if (-not $started) {
    [void]$results.Add([PSCustomObject]@{ label=$Label; argv=($A -join ' '); error='start_failed' })
    return
  }
  $mo = [System.IO.MemoryStream]::new(); $me = [System.IO.MemoryStream]::new()
  $to = $p.StandardOutput.BaseStream.CopyToAsync($mo)
  $te = $p.StandardError.BaseStream.CopyToAsync($me)
  $timedOut = $false
  if (-not $p.WaitForExit($TimeoutSec * 1000)) { $timedOut = $true; try { $p.Kill($true) } catch {} }
  $sw.Stop()
  try { $to.Wait(5000) | Out-Null } catch {}
  try { $te.Wait(5000) | Out-Null } catch {}
  $so = Decode $mo.ToArray(); $se = Decode $me.ToArray()
  $code = if ($timedOut) { -1 } else { $p.ExitCode }
  $rec = [PSCustomObject]@{
    label=$Label; argv=($A -join ' '); exit_code=$code; timed_out=$timedOut
    elapsed_ms=[int]$sw.ElapsedMilliseconds
    stdout_bytes=$mo.Length; stderr_bytes=$me.Length
    stdout_utf8_clean=$so.utf8_clean
    stdout=$so.utf8; stderr=$se.utf8
    stdout_gbk=$so.gbk
  }
  [void]$results.Add($rec)
  $rec | ConvertTo-Json -Depth 4 -Compress | Out-File -FilePath (Join-Path $art ($Label + '.json')) -Encoding utf8
  Write-Host ("[{0}] exit={1} ms={2} outBytes={3} errBytes={4}" -f $Label,$code,$rec.elapsed_ms,$mo.Length,$me.Length)
}

# ---- 冷启动三次 ----
Run-Matlab 'batch_cold_1' @('-batch','disp(version)')
Run-Matlab 'batch_cold_2' @('-batch','disp(version)')
Run-Matlab 'batch_cold_3' @('-batch','disp(version)')
# ---- 紧接着一次（看磁盘/许可缓存差异）----
Run-Matlab 'batch_warm_1' @('-batch','disp(version)')
# ---- 错误退出码 ----
Run-Matlab 'batch_error' @('-batch','error("probe_boom")')
# ---- 非法 MATLAB 语句 ----
Run-Matlab 'batch_parse_error' @('-batch','this_is_not_valid_matlab(')
# ---- Unicode 往返 ----
Run-Matlab 'batch_unicode' @('-batch','disp("中文往返 OK")')
# ---- logfile vs stdout ----
Run-Matlab 'batch_logfile' @('-batch','disp("LOGLINE_MARKER")','-logfile',(Join-Path $art 'matlab_batch_logfile.log'))
# ---- nodisplay ----
Run-Matlab 'batch_nodisplay' @('-batch','disp(version)','-nodisplay')
# ---- nodisplay + nojvm ----
Run-Matlab 'batch_nojvm' @('-batch','disp(version)','-nodisplay','-nojvm')
# ---- singleCompThread ----
Run-Matlab 'batch_singleCompThread' @('-batch','disp(version)','-singleCompThread')
# ---- -r 加 exit ----
Run-Matlab 'r_with_exit' @('-nodisplay','-r','disp(version); exit')
# ---- -r 不加 exit（应挂住，超时杀）----
Run-Matlab 'r_no_exit' @('-nodisplay','-r','disp(version)') 120
# ---- 错误许可 ----
Run-Matlab 'bogus_license' @('-c','00000-00000-00000-00000','-batch','disp(1)') 120
# ---- -h ----
Run-Matlab 'help_h' @('-h') 60

$results | ConvertTo-Json -Depth 4 | Out-File -FilePath (Join-Path $art 'probe_summary.json') -Encoding utf8
Write-Host '=== PROBE DONE ==='
