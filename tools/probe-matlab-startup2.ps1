$ErrorActionPreference='Continue'
$matlab = if ($env:MATLAB) { $env:MATLAB } else { 'matlab' }
$art = Join-Path (Split-Path $PSScriptRoot -Parent) 'artifacts\probe'
$results=New-Object System.Collections.ArrayList
function Decode([byte[]]$b){
  $u=[System.Text.Encoding]::UTF8.GetString($b); $g=[System.Text.Encoding]::GetEncoding(936).GetString($b)
  [PSCustomObject]@{utf8=$u;gbk=$g;utf8clean=(-not $u.Contains([char]0xFFFD))}
}
function Run-Matlab{
  param([string]$Label,[string[]]$A,[int]$TimeoutSec=240)
  $psi=[System.Diagnostics.ProcessStartInfo]::new(); $psi.FileName=$matlab
  foreach($x in $A){[void]$psi.ArgumentList.Add($x)}
  $psi.UseShellExecute=$false; $psi.RedirectStandardOutput=$true; $psi.RedirectStandardError=$true; $psi.CreateNoWindow=$true
  $p=[System.Diagnostics.Process]::new(); $p.StartInfo=$psi
  $sw=[System.Diagnostics.Stopwatch]::StartNew(); [void]$p.Start()
  $mo=[System.IO.MemoryStream]::new(); $me=[System.IO.MemoryStream]::new()
  $to=$p.StandardOutput.BaseStream.CopyToAsync($mo); $te=$p.StandardError.BaseStream.CopyToAsync($me)
  $timedOut=$false
  if(-not $p.WaitForExit($TimeoutSec*1000)){$timedOut=$true;try{$p.Kill($true)}catch{}}
  $sw.Stop()
  $so=Decode $mo.ToArray(); $se=Decode $me.ToArray()
  $code=if($timedOut){-1}else{$p.ExitCode}
  $rec=[PSCustomObject]@{label=$Label;argv=($A -join ' | ');exit_code=$code;timed_out=$timedOut;elapsed_ms=[int]$sw.ElapsedMilliseconds;
    stdout_bytes=$mo.Length;stderr_bytes=$me.Length;stdout_utf8_clean=$so.utf8clean;stdout=$so.utf8;stderr=$se.utf8;stdout_gbk=$so.gbk}
  [void]$results.Add($rec)
  $rec|ConvertTo-Json -Depth 4|Out-File (Join-Path $art ($Label+'.json')) -Encoding utf8
  Write-Host ("[{0}] exit={1} ms={2} out={3} err={4}" -f $Label,$code,$rec.elapsed_ms,$mo.Length,$me.Length)
}
# 1 单引号
Run-Matlab 'p2_singlequote' @('-batch',"disp('SQUOTE_OK')")
# 2 -wait + -nodesktop + -r
Run-Matlab 'p2_r_wait' @('-wait','-nodesktop','-r',"disp(version); exit")
# 3 -r 不带 -wait
Run-Matlab 'p2_r_nowait' @('-nodesktop','-r',"disp('NOWAIT')")
# 4 -nodesktop
Run-Matlab 'p2_nodesktop' @('-batch',"disp(version)",'-nodesktop')
# 5 run .m
$mfile = Join-Path $art 'hello_probe.m'
Set-Content -Path $mfile -Value "disp('HELLO_FROM_MFILE')" -Encoding ascii
Run-Matlab 'p2_run_mfile' @('-batch',"run('$mfile')")
# 6 logfile
$lf=Join-Path $art 'p2_logfile.log'
Run-Matlab 'p2_logfile' @('-batch',"disp('LOGLINE_MARKER')",'-logfile',$lf)
# 7-11 五次计时
1..5 | ForEach-Object { Run-Matlab ("p2_timing_" + $_) @('-batch',"disp(version)") }
$results|ConvertTo-Json -Depth 4|Out-File (Join-Path $art 'probe2_summary.json') -Encoding utf8
Write-Host '=== PROBE2 DONE ==='
