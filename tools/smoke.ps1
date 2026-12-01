$ErrorActionPreference = 'Continue'
# 仓库根默认取**本脚本所在目录的上级**（这样在任意 worktree 里跑，
# 产物 evidence.json 也落在那个 worktree 里，而不是硬编码的主目录）。
$root = if ($env:MATLAB_CLI_SMOKE_ROOT) { $env:MATLAB_CLI_SMOKE_ROOT } else { (Resolve-Path (Join-Path $PSScriptRoot '..')).Path }
$py = 'python'
$env:PYTHONPATH = $root
$out = @()
function MatlabCount {
    $m = @(Get-Process -Name MATLAB -ErrorAction SilentlyContinue)
    return $m.Count
}
function T($label, $argv) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $o = & $py -m matlab_cli @argv 2>&1 | Out-String
    $sw.Stop()
    $code = $LASTEXITCODE
    $script:out += [PSCustomObject]@{ label=$label; argv=($argv -join ' '); exit_code=$code
        wall_ms=[int]$sw.ElapsedMilliseconds; residual_matlab=(MatlabCount); stdout=$o }
    Write-Host ("[{0}] exit={1} wall_ms={2} residual_matlab={3}" -f $label, $code, [int]$sw.ElapsedMilliseconds, (MatlabCount))
}
Write-Host ("baseline MATLAB procs: " + (MatlabCount))
T 'gc_at_start'      @('session','gc')
Write-Host '--- 第一段：无共享会话（冷路径，每个进程自起 MATLAB）---'
T 'list'             @('list','--brief')
T 'doctor'           @('doctor','--repeat','1')
T 'run_number'       @('run','add_numbers','--args','{"a":2,"b":40}')
T 'run_struct'       @('run','stats_summary','--args','{"values":[1,2,3,4,5]}')
T 'run_unicode'      @('run','greet','--args','{"name":"\u4e16\u754c"}')
T 'script'           @('script',"$root\mfunctions\demo_script.m")
T 'err_missing'      @('run','add_numbers','--args','{"a":2}')
T 'err_badjson'      @('run','add_numbers','--args','notjson')
T 'err_unknown'      @('run','nosuchfn','--args','{}')
T 'batch_run'        @('run','add_numbers','--args','{"a":7,"b":5}','--backend','batch')
T 'batch_script'     @('script',"$root\mfunctions\demo_script.m",'--backend','batch')
T 'bench'            @('bench','--calls','20','--repeat','2')
T 'timeout'          @('run','slow_add','--args','{"a":1,"seconds":30}','--timeout','3')
Write-Host '--- 第二段：共享会话路径（自动附着）---'
# 先停掉第一段**自动拉起**的会话（并发上限是 1，不先停就会 SESSION_LIMIT_EXCEEDED）
T 'session_stop_pre' @('session','stop')
T 'session_start'    @('session','start','--detached')
T 'run_attached'     @('run','add_numbers','--args','{"a":1,"b":2}')
T 'run_attached_2'   @('run','add_numbers','--args','{"a":2,"b":3}')
T 'script_attached'  @('script',"$root\mfunctions\demo_script.m")
T 'doctor_attached'  @('doctor')
T 'session_list'     @('session','list')
T 'session_stop'     @('session','stop')
T 'session_gc'       @('session','gc')
$out | ConvertTo-Json -Depth 5 | Out-File "$root\artifacts\evidence.json" -Encoding utf8
Write-Host ("final MATLAB procs: " + (MatlabCount))
Write-Host '=== SMOKE DONE ==='
