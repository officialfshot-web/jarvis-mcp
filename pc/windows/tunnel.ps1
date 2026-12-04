# Keeps an SSH reverse tunnel open so the Jarvis VM can reach this PC's agent at 127.0.0.1:8766.
# The VM login (user@host) is read from %USERPROFILE%\.jarvis\vm-host, e.g.  jarvis@192.168.1.20
$created = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\JarvisPcTunnel', [ref]$created)
if (-not $created) { exit }   # already running
$dir = Join-Path $env:USERPROFILE '.jarvis'
$log = Join-Path $dir 'tunnel.log'
$vm = (Get-Content (Join-Path $dir 'vm-host') -Raw).Trim()
while ($true) {
  Add-Content $log "$(Get-Date -Format s) connecting to $vm"
  & ssh.exe -N -o BatchMode=yes -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes `
    -R 127.0.0.1:8766:localhost:8766 $vm 2>> $log
  Start-Sleep -Seconds 5
}
