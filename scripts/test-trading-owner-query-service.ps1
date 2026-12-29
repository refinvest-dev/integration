[CmdletBinding()]
param(
    [string]$EnvironmentFile = (Join-Path $PSScriptRoot '../.env.local'),
    [string]$ContextPath = (Join-Path $PSScriptRoot '../../context'),
    [string]$CorePath = (Join-Path $PSScriptRoot '../../api/refinvest'),
    [string]$GoPath = (Join-Path $PSScriptRoot '../../trading-review-api/trading-review-api'),
    [string]$ComputePath = (Join-Path $PSScriptRoot '../../compute-api/refinvest'),
    [string]$WebPath = (Join-Path $PSScriptRoot '../../web/web'),
    [string]$PythonPath = 'python',
    [string]$JavaPath,
    [string]$GoBinary,
    [string]$GoWorkerBinary,
    [ValidateSet('main', 'fixture', 'fleet', 'transport', 'account-list', 'account-list-snapshot', 'book-list', 'book-list-wire', 'account-create', 'book-create', 'book-delete', 'account-delete', 'raw-delete', 'import-session-delete', 'import-validate', 'normalization-worker', 'analysis', 'activation-rehearsal', 'ledger-revision', 'import-retry', 'import-create', 'import-session-get', 'import-session-list', 'account-book-cutover', 'account-book-delete-cutover', 'raw-recovery-cutover', 'import-artifact-upload', 'import-artifact-upload-faults', 'import-artifact-commit-unknown')][string]$CoreMode = 'main',
    [ValidateSet('V1', 'V2')][string]$ResultVersion = 'V1',
    [string]$CoreJar,
    [switch]$RestrictedRoles,
    [switch]$SkipBuild
)
$ErrorActionPreference = 'Stop'
$arguments = @('-B', (Join-Path $PSScriptRoot 'owner_query_e2e.py'), '--environment-file', $EnvironmentFile,
    '--context-path', $ContextPath, '--core-path', $CorePath, '--go-path', $GoPath,
    '--compute-path', $ComputePath, '--web-path', $WebPath, '--core-mode', $CoreMode,
    '--result-version', $ResultVersion)
if ($JavaPath) { $arguments += @('--java', $JavaPath) }
if ($GoBinary) { $arguments += @('--go-binary', $GoBinary) }
if ($GoWorkerBinary) { $arguments += @('--go-worker-binary', $GoWorkerBinary) }
if ($CoreJar) { $arguments += @('--core-jar', $CoreJar) }
if ($RestrictedRoles) { $arguments += '--restricted-roles' }
if ($SkipBuild) { $arguments += '--skip-build' }
& $PythonPath @arguments
if ($LASTEXITCODE -ne 0) { throw 'Owner query service acceptance failed; inspect the run evidence.' }
