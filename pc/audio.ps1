# Jarvis audio control (no AI): exact volume, mute, list outputs, switch default output, via the Windows Core Audio API.
# Usage: audio.ps1 list | get | set <0-100> | up <n> | down <n> | mute | unmute | output <part of a device name>
# The C# is compiled once into audio-<hash>.dll next to this script; later calls only load it.
param([string]$Cmd = "get", [string]$Arg = "")
$ErrorActionPreference = "Stop"
$src = @'
using System; using System.Runtime.InteropServices; using System.Collections.Generic;
namespace JarvisAudio {
  [StructLayout(LayoutKind.Sequential)] public struct PKey { public Guid fmt; public int pid; }
  [StructLayout(LayoutKind.Explicit)] public struct PropVar { [FieldOffset(0)] public short vt; [FieldOffset(8)] public IntPtr p; [FieldOffset(16)] public long pad; }
  [Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IPropertyStore { int GetCount(out int c); int GetAt(int i, out PKey k); int GetValue(ref PKey k, out PropVar v); }
  [Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IMMDevice {
    int Activate(ref Guid iid, int ctx, IntPtr p, [MarshalAs(UnmanagedType.IUnknown)] out object o);
    int OpenPropertyStore(int access, out IPropertyStore s);
    int GetId([MarshalAs(UnmanagedType.LPWStr)] out string id);
    int GetState(out int st);
  }
  [Guid("0BD7A1BE-7A1A-44DB-8397-CC5392387B5E"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IMMDeviceCollection { int GetCount(out int n); int Item(int i, out IMMDevice d); }
  [Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IMMDeviceEnumerator {
    int EnumAudioEndpoints(int flow, int mask, out IMMDeviceCollection c);
    int GetDefaultAudioEndpoint(int flow, int role, out IMMDevice d);
  }
  [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumerator { }
  [Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IAudioEndpointVolume {
    int RegisterControlChangeNotify(IntPtr n); int UnregisterControlChangeNotify(IntPtr n); int GetChannelCount(out uint c);
    int SetMasterVolumeLevel(float db, ref Guid ctx); int SetMasterVolumeLevelScalar(float v, ref Guid ctx);
    int GetMasterVolumeLevel(out float db); int GetMasterVolumeLevelScalar(out float v);
    int SetChannelVolumeLevel(uint ch, float db, ref Guid ctx); int SetChannelVolumeLevelScalar(uint ch, float v, ref Guid ctx);
    int GetChannelVolumeLevel(uint ch, out float db); int GetChannelVolumeLevelScalar(uint ch, out float v);
    int SetMute([MarshalAs(UnmanagedType.Bool)] bool m, ref Guid ctx); int GetMute([MarshalAs(UnmanagedType.Bool)] out bool m);
  }
  // Undocumented but stable since Windows 7: the only way to change the default output.
  [Guid("F8679F50-850A-41CF-9C72-430F290290C8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IPolicyConfig {
    int GetMixFormat(); int GetDeviceFormat(); int ResetDeviceFormat(); int SetDeviceFormat(); int GetProcessingPeriod();
    int SetProcessingPeriod(); int GetShareMode(); int SetShareMode(); int GetPropertyValue(); int SetPropertyValue();
    int SetDefaultEndpoint([MarshalAs(UnmanagedType.LPWStr)] string id, int role);
  }
  [ComImport, Guid("870AF99C-171D-4F9E-AF0D-E63DF40C2BC9")] class PolicyConfigClient { }

  public class Dev { public string Id, Name; public bool Default; }
  public static class Audio {
    static IMMDeviceEnumerator E() { return (IMMDeviceEnumerator)(new MMDeviceEnumerator()); }
    static string Name(IMMDevice d) {
      IPropertyStore s; d.OpenPropertyStore(0, out s);
      var k = new PKey { fmt = new Guid("a45c254e-df1c-4efd-8020-67d146a850e0"), pid = 14 }; PropVar v; s.GetValue(ref k, out v);
      return v.vt == 31 ? Marshal.PtrToStringUni(v.p) : "?";
    }
    static IAudioEndpointVolume Vol() {
      IMMDevice d; Marshal.ThrowExceptionForHR(E().GetDefaultAudioEndpoint(0, 1, out d));
      var iid = typeof(IAudioEndpointVolume).GUID; object o; Marshal.ThrowExceptionForHR(d.Activate(ref iid, 23, IntPtr.Zero, out o));
      return (IAudioEndpointVolume)o;
    }
    public static List<Dev> Outputs() {
      var e = E(); IMMDevice def; string defId = "";
      if (e.GetDefaultAudioEndpoint(0, 1, out def) == 0) def.GetId(out defId);
      IMMDeviceCollection c; Marshal.ThrowExceptionForHR(e.EnumAudioEndpoints(0, 1, out c)); int n; c.GetCount(out n);
      var r = new List<Dev>();
      for (int i = 0; i < n; i++) { IMMDevice d; c.Item(i, out d); string id; d.GetId(out id); r.Add(new Dev { Id = id, Name = Name(d), Default = id == defId }); }
      return r;
    }
    public static string DefaultName() { IMMDevice d; Marshal.ThrowExceptionForHR(E().GetDefaultAudioEndpoint(0, 1, out d)); return Name(d); }
    public static int Get() { float v; Vol().GetMasterVolumeLevelScalar(out v); return (int)Math.Round(v * 100); }
    public static bool Muted() { bool m; Vol().GetMute(out m); return m; }
    public static void Set(int pct) { var g = Guid.Empty; Marshal.ThrowExceptionForHR(Vol().SetMasterVolumeLevelScalar(Math.Max(0, Math.Min(100, pct)) / 100f, ref g)); }
    public static void Mute(bool m) { var g = Guid.Empty; Marshal.ThrowExceptionForHR(Vol().SetMute(m, ref g)); }
    public static void SetDefault(string id) {
      var p = (IPolicyConfig)(new PolicyConfigClient());
      for (int role = 0; role < 3; role++) Marshal.ThrowExceptionForHR(p.SetDefaultEndpoint(id, role));  // console, multimedia, communications
    }
  }
}
'@
$h = [BitConverter]::ToString([Security.Cryptography.SHA1]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($src))).Replace("-", "").Substring(0, 10)
$dll = Join-Path $PSScriptRoot "audio-$h.dll"
if (Test-Path $dll) { Add-Type -Path $dll } else { Add-Type -TypeDefinition $src -OutputAssembly $dll; Add-Type -Path $dll }
$A = [JarvisAudio.Audio]
function State { "volume $($A::Get())%$(if ($A::Muted()) { ' (muted)' }) on $($A::DefaultName())" }
switch ($Cmd) {
  "get" { State }
  "list" { $A::Outputs() | ForEach-Object { "$(if ($_.Default) { '* ' } else { '  ' })$($_.Name)" } }
  "set" { $A::Mute($false); $A::Set([int]$Arg); State }  # "set to 10%" also means "and I want to hear it"
  "up" { $A::Mute($false); $A::Set($A::Get() + [int]$(if ($Arg) { $Arg } else { 10 })); State }
  "down" { $A::Set($A::Get() - [int]$(if ($Arg) { $Arg } else { 10 })); State }
  "mute" { $A::Mute($true); State }
  "unmute" { $A::Mute($false); State }
  "output" {
    $words = $Arg.ToLower() -split '\s+' | Where-Object { $_ }
    $hits = @($A::Outputs() | Where-Object { $n = $_.Name.ToLower(); -not ($words | Where-Object { -not $n.Contains($_) }) })
    if ($hits.Count -eq 1) { $A::SetDefault($hits[0].Id); State }
    elseif ($hits.Count -eq 0) { "error: no output matches '$Arg'. Outputs: " + (($A::Outputs() | ForEach-Object Name) -join "; ") }
    else { "error: '$Arg' matches $($hits.Count) outputs: " + (($hits | ForEach-Object Name) -join "; ") }
  }
  default { "error: use list, get, set N, up N, down N, mute, unmute, output NAME" }
}
