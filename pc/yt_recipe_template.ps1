# yt_<cmd>.ps1 recipe template (PC: %USERPROFILE%\jarvis-worker\recipes); <cmd> = play_url play_home favorites search pause resume toggle next volume status stop
param([string]$a='')
$env:PYTHONIOENCODING='utf-8'
& py "$env:USERPROFILE\jarvis\yt.py" <cmd> $a 2>&1 | Select-Object -Last 1
