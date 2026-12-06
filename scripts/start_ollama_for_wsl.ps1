# Start the already-installed Windows Ollama server temporarily, reachable from WSL.
# This only changes the current PowerShell process/session. It does not change system settings or firewall rules.
$ErrorActionPreference = "Stop"
$ollama = (Get-Command ollama.exe).Source
Get-Process ollama -ErrorAction SilentlyContinue | Stop-Process -Force
$env:OLLAMA_HOST = "0.0.0.0:11434"
Start-Process -FilePath $ollama -ArgumentList "serve" -WindowStyle Hidden
$deadline = [DateTime]::UtcNow.AddSeconds(15)
while ([DateTime]::UtcNow -lt $deadline) {
    try {
        $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2
        break
    } catch {
        [Threading.Thread]::Sleep(200)
    }
}
if (-not $tags) { throw "Ollama API did not start within 15 seconds" }
"Local Ollama listening on 0.0.0.0:11434"
$tags.models | Select-Object name,size
