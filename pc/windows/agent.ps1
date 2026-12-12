# Jarvis PC agent: screenshots, mouse, keyboard and PowerShell for the logged-in desktop.
# Listens on http://localhost:8766/ only; the Jarvis VM reaches it through an SSH reverse tunnel.
# Every request needs  Authorization: Bearer <token from ~\.jarvis\pc-token>.
$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:USERPROFILE '.jarvis'
$token = (Get-Content (Join-Path $dir 'pc-token') -Raw).Trim()
$log = Join-Path $dir 'agent.log'

Add-Type -AssemblyName System.Drawing, System.Windows.Forms
Add-Type @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class JIn {
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll", SetLastError=true)] static extern uint SendInput(uint n, INPUT[] i, int size);
  [StructLayout(LayoutKind.Sequential)] struct INPUT { public uint type; public U u; }
  [StructLayout(LayoutKind.Explicit)] struct U { [FieldOffset(0)] public MI mi; [FieldOffset(0)] public KI ki; }
  [StructLayout(LayoutKind.Sequential)] struct MI { public int dx, dy; public uint data, flags, time; public IntPtr extra; }
  [StructLayout(LayoutKind.Sequential)] struct KI { public ushort vk, scan; public uint flags, time; public IntPtr extra; }
  static void Send(INPUT[] a) { SendInput((uint)a.Length, a, Marshal.SizeOf(typeof(INPUT))); }
  static INPUT M(uint f, uint d) { var i = new INPUT(); i.type = 0; i.u.mi.flags = f; i.u.mi.data = d; return i; }
  static INPUT K(ushort vk, ushort sc, uint f) { var i = new INPUT(); i.type = 1; i.u.ki.vk = vk; i.u.ki.scan = sc; i.u.ki.flags = f; return i; }
  public static void Click(int x, int y, string button, int count) {
    SetCursorPos(x, y);
    System.Threading.Thread.Sleep(40);
    uint d = 0x0002, u = 0x0004;
    if (button == "right") { d = 0x0008; u = 0x0010; } else if (button == "middle") { d = 0x0020; u = 0x0040; }
    for (int c = 0; c < count; c++) { Send(new[] { M(d, 0), M(u, 0) }); System.Threading.Thread.Sleep(50); }
  }
  public static void Scroll(int x, int y, int notches) { SetCursorPos(x, y); Send(new[] { M(0x0800, unchecked((uint)(notches * 120))) }); }
  public static void Type(string s) {
    foreach (char ch in s) {
      if (ch == '\r') continue;
      if (ch == '\n') { Keys(new ushort[] { 0x0D }); continue; }
      Send(new[] { K(0, ch, 0x0004), K(0, ch, 0x0004 | 0x0002) });
      System.Threading.Thread.Sleep(5);
    }
  }
  public static void Keys(ushort[] vks) {
    var l = new List<INPUT>();
    foreach (var v in vks) l.Add(K(v, 0, 0));
    for (int i = vks.Length - 1; i >= 0; i--) l.Add(K(vks[i], 0, 0x0002));
    Send(l.ToArray());
  }
}
'@
[JIn]::SetProcessDPIAware() | Out-Null

$script:scale = 1.0
$vk = @{ ctrl=0x11; control=0x11; shift=0x10; alt=0x12; win=0x5B; windows=0x5B; enter=0x0D; return=0x0D; tab=0x09;
  esc=0x1B; escape=0x1B; backspace=0x08; delete=0x2E; del=0x2E; space=0x20; up=0x26; down=0x28; left=0x25; right=0x27;
  home=0x24; end=0x23; pageup=0x21; pagedown=0x22; insert=0x2D; printscreen=0x2C; capslock=0x14 }
1..12 | ForEach-Object { $vk["f$_"] = 0x6F + $_ }

function Get-Shot([int]$maxWidth = 1280) {
  if ($maxWidth -lt 320) { $maxWidth = 1280 }
  $b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
  $full = New-Object System.Drawing.Bitmap $b.Width, $b.Height
  $g = [System.Drawing.Graphics]::FromImage($full)
  $g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size)
  $g.Dispose()
  $w = [Math]::Min($maxWidth, $b.Width); $h = [int]($b.Height * $w / $b.Width)
  $script:scale = $b.Width / $w
  $small = New-Object System.Drawing.Bitmap $w, $h
  $g = [System.Drawing.Graphics]::FromImage($small)
  $g.InterpolationMode = 'HighQualityBicubic'
  $g.DrawImage($full, 0, 0, $w, $h); $g.Dispose(); $full.Dispose()
  $enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object MimeType -eq 'image/jpeg'
  $p = New-Object System.Drawing.Imaging.EncoderParameters 1
  $p.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter ([System.Drawing.Imaging.Encoder]::Quality), 75L
  $ms = New-Object System.IO.MemoryStream
  $small.Save($ms, $enc, $p); $small.Dispose()
  @{ image_b64 = [Convert]::ToBase64String($ms.ToArray()); width = $w; height = $h }
}

function P([double]$v) { [int][Math]::Round($v * $script:scale) }
# If the caller says which image width its x/y refer to (w), scale from that instead of the last screenshot.
function PX($a, [double]$v) { if ($a.w) { [int][Math]::Round($v * [System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width / [double]$a.w) } else { P $v } }

function Invoke-PS([string]$command, [int]$timeout) {
  $psi = New-Object System.Diagnostics.ProcessStartInfo 'powershell.exe'
  $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes("`$ProgressPreference='SilentlyContinue'`n" + $command))
  $psi.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand $enc"
  $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
  $proc = [System.Diagnostics.Process]::Start($psi)
  $out = $proc.StandardOutput.ReadToEndAsync(); $err = $proc.StandardError.ReadToEndAsync()
  if (-not $proc.WaitForExit($timeout * 1000)) { $proc.Kill(); return @{ error = "timed out after $timeout s" } }
  @{ exit_code = $proc.ExitCode; stdout = $out.Result; stderr = $err.Result }
}

function Handle($path, $a) {
  switch ($path) {
    '/screenshot' { return Get-Shot ([int]$a.width) }
    '/click'  { [JIn]::Click((PX $a $a.x), (PX $a $a.y), [string]$(if ($a.button) { $a.button } else { 'left' }), [int]$(if ($a.clicks) { $a.clicks } else { 1 })); return @{ ok = $true } }
    '/move'   { Add-Type -AssemblyName System.Windows.Forms; $c = [System.Windows.Forms.Cursor]::Position; [void][JIn]::SetCursorPos($c.X + [int]$a.dx, $c.Y + [int]$a.dy); return @{ ok = $true } }
    '/clickhere' { Add-Type -AssemblyName System.Windows.Forms; $c = [System.Windows.Forms.Cursor]::Position; [JIn]::Click($c.X, $c.Y, 'left', 1); return @{ ok = $true } }

    '/scroll' { [JIn]::Scroll((PX $a $a.x), (PX $a $a.y), [int]$a.amount); return @{ ok = $true } }
    '/type'   { [JIn]::Type([string]$a.text); return @{ ok = $true } }
    '/key' {
      $codes = foreach ($k in ([string]$a.keys).ToLower().Split('+')) {
        $k = $k.Trim()
        if ($vk.ContainsKey($k)) { [uint16]$vk[$k] }
        elseif ($k.Length -eq 1) { [uint16][char]$k.ToUpper() }
        else { throw "unknown key '$k'" }
      }
      [JIn]::Keys([uint16[]]$codes); return @{ ok = $true }
    }
    '/run' { return Invoke-PS ([string]$a.command) ([int]$(if ($a.timeout) { $a.timeout } else { 120 })) }
    '/py' { $ProgressPreference='SilentlyContinue'; $k=Get-Content "$env:USERPROFILE\jarvis\pyworker.key" -EA SilentlyContinue; if (-not $k) { return @{ error = 'noworker' } }; try { $r=Invoke-WebRequest -UseBasicParsing -Uri http://127.0.0.1:8769/ -Method POST -Headers @{'X-Key'="$k"} -Body ([string]$a.code) -TimeoutSec ([int]$a.timeout); return @{ exit_code = [int]([string]$r.Headers['X-Exit']); stdout = $r.Content; stderr = '' } } catch { if (-not (Get-NetTCPConnection -LocalPort 8769 -State Listen -EA SilentlyContinue)) { return @{ error = 'noworker' } }; return @{ exit_code = 1; stdout = "error: UI step timed out in the worker: $($_.Exception.Message)"; stderr = '' } } }
    '/ping' { return @{ ok = $true; host = $env:COMPUTERNAME } }
    default { throw "unknown endpoint $path" }
  }
}

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add('http://localhost:8766/')
$listener.Start()
Add-Content $log "$(Get-Date -Format s) agent started"
while ($listener.IsListening) {
  $ctx = $listener.GetContext()
  $req = $ctx.Request; $res = $ctx.Response
  $status = 200
  try {
    if ($req.Headers['Authorization'] -cne "Bearer $token") { $status = 401; $body = @{ error = 'unauthorized' } }
    else {
      $raw = (New-Object System.IO.StreamReader($req.InputStream, [Text.Encoding]::UTF8)).ReadToEnd()
      $a = if ($raw) { $raw | ConvertFrom-Json } else { [pscustomobject]@{} }
      $body = Handle $req.Url.AbsolutePath $a
    }
  } catch { $status = 500; $body = @{ error = $_.Exception.Message } }
  Add-Content $log "$(Get-Date -Format s) $status $($req.Url.AbsolutePath)"
  $bytes = [Text.Encoding]::UTF8.GetBytes(($body | ConvertTo-Json -Compress -Depth 4))
  $res.StatusCode = $status; $res.ContentType = 'application/json'
  try { $res.OutputStream.Write($bytes, 0, $bytes.Length) } catch {}
  $res.Close()
}
