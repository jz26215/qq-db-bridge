# 一键启动：MuMu 双沙箱 QQ 小号 ↔ Antigravity 极速两级猫娘路由
# 特性：
# 1. 自动探测 MuMu 12 实例 ADB 端口
# 2. 若容器内 Linux QQ 尚未启动，自动挂载 /dev/shm 并拉起 Xvfb :98 + Linux QQ
# 3. 支持大号全权限私聊 + 白名单隔离群聊/客态私聊（C2C_ONLY=0，可用 /group off 随时静音群聊）
# 4. 本地 GPU qwen3.5:4b 极速分流 + 一层 helium-medium 猫娘陪伴 + 二层 neon-medium 干活 + 三层 neon-xhigh 审查专用

$ErrorActionPreference = "Continue"
$Host.UI.RawUI.WindowTitle = "QQ 猫娘智能体桥接 (qq-agy-router)"
$RouterRoot = $PSScriptRoot

# 启动前自动清理残留的旧实例与旧 -NoExit 黑框，确保全机永远只有唯一一个 QQ 路由窗口
try {
    $myParentPid = (Get-CimInstance Win32_Process -Filter "ProcessId=$PID" -ErrorAction SilentlyContinue).ParentProcessId
    $oldProcs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='powershell.exe'" -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and (
            ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'main\.py') -or
            ($_.Name -eq 'powershell.exe' -and $_.CommandLine -match 'start_qq_agent\.ps1')
        )
    }
    foreach ($p in $oldProcs) {
        if ($p.Name -eq 'powershell.exe' -and $p.ParentProcessId -and $p.ParentProcessId -ne $myParentPid) {
            $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
            if ($parent -and $parent.Name -eq 'cmd.exe' -and $parent.CommandLine -match 'QQ') {
                Stop-Process -Id $parent.ProcessId -Force -ErrorAction SilentlyContinue
            }
        }
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
} catch {}

$mgr = if ($env:MUMU_MANAGER) { $env:MUMU_MANAGER } else { "D:\MUMU模拟器\MuMu Player 12\nx_main\MuMuManager.exe" }
$adb = if ($env:MUMU_ADB) { $env:MUMU_ADB } else { "D:\MUMU模拟器\MuMu Player 12\nx_device\12.0\shell\adb.exe" }
$serial = if ($env:MUMU_DEFAULT_ADB_SERIAL) { $env:MUMU_DEFAULT_ADB_SERIAL } else { "127.0.0.1:16384" }

$env:MUMU_INSTANCE_INDEX = "0"
if (Test-Path $mgr) {
    try {
        $info = & $mgr info -v all | ConvertFrom-Json
        $inst0 = $info.PSObject.Properties["0"].Value
        if ($inst0 -and $inst0.is_android_started -and $inst0.adb_port) {
            $serial = "$($inst0.adb_host_ip):$($inst0.adb_port)"
        }
    } catch {}
}

Write-Host "[boot] 连接 MuMu ADB: $serial ..." -ForegroundColor Cyan
& $adb connect $serial 2>&1 | Out-Null

$bootScript = Join-Path $RouterRoot "scripts\start_linux_qq.sh"
$daemonScript = Join-Path $RouterRoot "scripts\qq_bridge_daemon.py"
$readerScript = Join-Path $RouterRoot "scripts\qq_db_reader6.py"
$commonScript = Join-Path $RouterRoot "scripts\qq_x11_common.sh"
$sendScript = Join-Path $RouterRoot "scripts\qqsend.sh"
$sendImgScript = Join-Path $RouterRoot "scripts\qqsend_img.sh"
$sendFileScript = Join-Path $RouterRoot "scripts\qqsend_file.sh"
$rootfs = if ($env:MUMU_UBUNTU_ROOTFS) { $env:MUMU_UBUNTU_ROOTFS } else { "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/ubuntu/rootfs" }
Write-Host "[boot] 同步并拉起 MuMu 容器内 Linux QQ 与事件推送守护进程 ..." -ForegroundColor Cyan

$pushList = @(
    @($daemonScript, "/data/local/tmp/qq_bridge_daemon.py"),
    @($readerScript, "/data/local/tmp/qq_db_reader6.py"),
    @($commonScript, "/data/local/tmp/qq_x11_common.sh"),
    @($sendScript, "/data/local/tmp/qqsend.sh"),
    @($sendImgScript, "/data/local/tmp/qqsend_img.sh"),
    @($sendFileScript, "/data/local/tmp/qqsend_file.sh"),
    @($bootScript, "/data/local/tmp/start_linux_qq.sh")
)
foreach ($pair in $pushList) {
    & $adb -s $serial push $pair[0] $pair[1] 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[boot-warn] adb push 失败 (code=$LASTEXITCODE): $($pair[0]) -> $($pair[1])" -ForegroundColor Yellow
    }
}
$localKeyFile = Join-Path $RouterRoot "state\qq_db.key"
if (Test-Path $localKeyFile) {
    & $adb -s $serial push $localKeyFile "/data/local/tmp/qq_db.key" 2>&1 | Out-Null
    if ($LASTEXITCODE -eq 0) {
        & $adb -s $serial shell "su -c 'cp /data/local/tmp/qq_db.key $rootfs/root/.qq_db_key; chmod 600 $rootfs/root/.qq_db_key; rm -f /data/local/tmp/qq_db.key'" 2>&1 | Out-Null
    }
}
& $adb -s $serial shell "su -c 'cp /data/local/tmp/qq_bridge_daemon.py $rootfs/root/qq_tools/qq_bridge_daemon.py; cp /data/local/tmp/qq_db_reader6.py $rootfs/root/qq_tools/qq_db_reader6.py; cp /data/local/tmp/qq_x11_common.sh $rootfs/root/qq_tools/qq_x11_common.sh; cp /data/local/tmp/qqsend.sh $rootfs/root/qq_tools/qqsend.sh; cp /data/local/tmp/qqsend_img.sh $rootfs/root/qq_tools/qqsend_img.sh; cp /data/local/tmp/qqsend_file.sh $rootfs/root/qq_tools/qqsend_file.sh; chmod 755 $rootfs/root/qq_tools/qq_bridge_daemon.py $rootfs/root/qq_tools/qq_db_reader6.py $rootfs/root/qq_tools/qq_x11_common.sh $rootfs/root/qq_tools/qqsend.sh $rootfs/root/qq_tools/qqsend_img.sh $rootfs/root/qq_tools/qqsend_file.sh; sh /data/local/tmp/start_linux_qq.sh'"
& $adb -s $serial forward tcp:18765 tcp:18765 2>&1 | Out-Null

$env:READER_MODE = "mumu-chroot"
$env:SENDER_MODE = "mumu-chroot"
$env:USE_DAEMON_PUSH = "1"
$env:QQ_BRIDGE_PORT = "18765"
$env:SENDER_ASYNC_VERIFY = "1"
# 0 = 同时支持大号私聊 + 白名单隔离群聊（可在大号私聊用 /group off 随时静音群聊）
$env:C2C_ONLY = "0"
$env:QQ_ALLOW_UINS = "1000000000"
$env:QQ_DEFAULT_CHAT_NAME = "大号"
$env:POLL_INTERVAL_SEC = "0.5"
$env:DEBOUNCE_SEC = "0.9"
$env:DEBOUNCE_MAX_SEC = "4.0"

$env:FAST_LOCAL_TRIAGE = "1"
$env:OLLAMA_URL = "http://127.0.0.1:11434"
$env:OLLAMA_MODEL = "qwen3.5:4b"

$env:AGY_TIER1_MODEL = "gemini-helium-medium"
$env:AGY_TIER1_EFFORT = "medium"
$env:AGY_GROUP_CHAT_MODEL = "gemini-helium-low"
$env:AGY_GROUP_CHAT_EFFORT = "low"
$env:AGY_TIER2_MODEL = "gemini-4-neon-medium"
$env:AGY_TIER2_EFFORT = "medium"
$env:AGY_TIER3_MODEL = "gemini-4-neon-xhigh"
$env:AGY_TIER3_EFFORT = "xhigh"
$env:AGY_TIMEOUT_SEC = "120"
$env:AGY_IDLE_TIMEOUT_SEC = "360"
$env:AGY_MAX_TOTAL_SEC = "1200"
$env:AGY_HEARTBEAT_SEC = "90"
$env:AGY_WORKDIR = if ($env:AGY_WORKDIR) { $env:AGY_WORKDIR } else { $RouterRoot }
$env:AGY_SKIP_PERMISSIONS = "1"

Set-Location $RouterRoot
python main.py
