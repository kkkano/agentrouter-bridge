$ErrorActionPreference = 'Stop'
$bridgePath = Join-Path $PSScriptRoot 'bin\codex-gemini.py'
$scopedVariables = @('AGENTROUTER_OPENCODE_API_KEY', 'HTTPS_PROXY', 'HTTP_PROXY')
$previous = @{}
foreach ($name in $scopedVariables) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}

$key = $env:AGENTROUTER_API_KEY
$secureKey = $null
if ([string]::IsNullOrWhiteSpace($key)) {
    $secureKey = Read-Host 'AgentRouter API key' -AsSecureString
    $key = [Net.NetworkCredential]::new('', $secureKey).Password
}

try {
    if ([string]::IsNullOrWhiteSpace($key)) {
        throw 'An AgentRouter API key is required.'
    }
    $env:AGENTROUTER_OPENCODE_API_KEY = $key.Trim()
    if (-not $env:HTTPS_PROXY) {
        $endpoint = [uri]'https://agentrouter.org'
        $proxy = [Net.WebRequest]::GetSystemWebProxy().GetProxy($endpoint)
        if ($proxy -and $proxy -ne $endpoint) {
            $env:HTTPS_PROXY = $proxy.AbsoluteUri
            if (-not $env:HTTP_PROXY) {
                $env:HTTP_PROXY = $proxy.AbsoluteUri
            }
        }
    }
    & python.exe $bridgePath @args
    $exitCode = $LASTEXITCODE
} finally {
    if ($secureKey) {
        $secureKey.Dispose()
    }
    foreach ($name in $scopedVariables) {
        if ($null -eq $previous[$name]) {
            Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
        }
    }
}
exit $exitCode
