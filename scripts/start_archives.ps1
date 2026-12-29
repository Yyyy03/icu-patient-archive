#Requires -Version 5.1
param([switch]$StatusOnly, [switch]$NoPause, [switch]$AuditICU, [switch]$WithCaseNumbers)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
if ($AuditICU) {
    $auditArgs = @('scripts/audit_icu_coverage.py')
    if ($WithCaseNumbers) { $auditArgs += '--identified' }
    & python -X utf8 @auditArgs
    exit $LASTEXITCODE
}
$folder = 'output\deepseek_review\parallel'
$service = 'PatientArchive-Continuous'
$daily = 'PatientArchive-DeepSeek-Daily0800'
$word = 'ICU-WordMirror'
function Get-ArchiveTask($name) {
    Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction Stop
}
function Get-Stamp($file) {
    if (Test-Path -LiteralPath $file) { return (Get-Item -LiteralPath $file -Force).LastWriteTimeUtc.Ticks }
    return 0
}
function Wait-ArchiveChange($file,$previous,$task) {
    for ($i=0;$i -lt 40;$i++) {
        if ((Get-Stamp $file) -gt $previous) { return }
        Start-Sleep -Seconds 1
    }
    throw "等待 $task 更新超时，请查看计划任务和报告，不要重复启动。"
}
function Start-ArchiveTask($name) {
    $state=(Get-ArchiveTask $name).State
    if ($state -eq 'Ready') {
        Start-ScheduledTask -TaskPath '\' -TaskName $name
        Write-Host "已请求启动 $name"
    } elseif ($state -in 'Running','Queued') {
        Write-Host "$name 正在运行或排队，沿用现有任务。"
    } else { throw "$name 当前状态为 $state，请检查计划任务。" }
}
$mutex = [Threading.Mutex]::new($false,'Local\ICUArchiveLauncher')
$locked=$false
try {
    $locked=$mutex.WaitOne(0)
    if (!$locked) { throw '已有启动窗口正在处理，请勿重复点击。' }
    Write-Host '重症病例建档  |  清洗、生成、审核、入库、Word 同步' -ForegroundColor Cyan
    $heartbeat="$folder\latest.json"
    $signal="$folder\daily.json"
    $mirror=Join-Path $HOME '.icu-word-sync\latest.json'
    foreach ($name in @($service,$daily,$word)) {
        $task=Get-ArchiveTask $name
        $action=@($task.Actions)
        $entry=if ($name -eq $word) {'mirror_db_word.py'} else {'parallel_archive_service.py'}
        if ($action.Count -ne 1 -or $action[0].WorkingDirectory.TrimEnd('\') -ne $PWD.Path -or
            !$action[0].Arguments.Contains($entry) -or
            ($action[0].Arguments.Contains('--daily-signal') -ne ($name -eq $daily)) -or
            ($name -eq $word -and !$action[0].Arguments.Contains('--apply'))) {
            throw "$name 的启动配置与当前项目不匹配，请检查计划任务的操作和起始目录。"
        }
        Write-Host "$name  $($task.State)"
        if (!$StatusOnly -and $task.State -notin 'Ready','Running','Queued') {throw "$name 未就绪。"}
    }
    if (!$StatusOnly) {
        foreach ($file in @('.env.daily.local','config.json','scripts\parallel_archive_service.py','scripts\mirror_db_word.py')) {
            if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少 $file" }
        }
        if (Test-Path -LiteralPath "$folder\drain.flag") {throw '当前处于维护模式，未启动，请先确认手动任务已结束。'}
        if ((Get-ArchiveTask $service).State -eq 'Ready') {
            foreach ($file in @('output\deepseek_review\daily_job.lock','output\daily_db_backfill\run.lock')) {
                if (Test-Path -LiteralPath $file) {
                    $stream=[IO.File]::Open((Resolve-Path -LiteralPath $file).Path,'Open','ReadWrite','ReadWrite')
                    try { $stream.Lock(0,1); $stream.Unlock(0,1) }
                    catch { throw '建档锁被占用，请等待现有任务结束。' }
                    finally { $stream.Dispose() }
                }
            }
        }
        Start-ArchiveTask $service
        $prev=Get-Stamp $signal
        Start-ArchiveTask $daily
        Wait-ArchiveChange $signal $prev $daily
        Wait-ArchiveChange $heartbeat (Get-Stamp $heartbeat) $service
        if ((Get-ArchiveTask $service).State -ne 'Running') {throw '建档服务未保持运行。'}
        $prev=Get-Stamp $mirror
        Start-ArchiveTask $word
        Wait-ArchiveChange $mirror $prev $word
    }
    $s=Get-Content -LiteralPath $heartbeat -Raw -Encoding UTF8 | ConvertFrom-Json
    Write-Host "最近心跳 $($s.heartbeat)  数据截止 $($s.through)"
    if ((Get-ArchiveTask $service).State -ne 'Running' -or
        ((Get-Date).ToUniversalTime() - (Get-Item -LiteralPath $heartbeat -Force).LastWriteTimeUtc).TotalSeconds -gt 90) {
        Write-Warning '服务未运行或心跳超过 90 秒，以下为上次报告，不能确认当前处理正常。'
        if (!$StatusOnly) { throw '未确认运行状态。' }
    }
    if ($s.planning) {Write-Host '正在刷新处理队列。'}
    foreach ($lane in 'daily','history','first') {
        $label=@{daily='每日增量';history='历史补齐';first='首次建档'}[$lane]
        Write-Host ("{0}  处理中 {1}  排队 {2}  本轮已发布并验证 {3}" -f $label,$s.active.$lane,$s.queued.$lane,([int]$s.counts.$lane.published_verified))
    }
    if (Test-Path -LiteralPath $mirror) {
        $m=Get-Content -LiteralPath $mirror -Raw -Encoding UTF8 | ConvertFrom-Json
        Write-Host "Word 最近报告  已更新 $([int]$m.counts.updated)  剩余扫描 $($m.remaining)"
    }
    if ($StatusOnly -and (Test-Path -LiteralPath "$folder\drain.flag")) { Write-Warning '维护模式已开启，服务将不再调度新任务。' }
    if (!$StatusOnly) { Write-Host '已确认后台心跳和同步报告更新。关闭窗口不影响后台处理。' -ForegroundColor Green }
} catch {
    Write-Host "检查未通过。$($_.Exception.Message)" -ForegroundColor Red
    exit 1
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
