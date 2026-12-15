# After successful aws/start-smoke.ps1; 2x(Workloads A,C) for one repetition.
# All nine test database Docker volumes are reset at the start of EACH trial.
$ErrorActionPreference = 'Stop'
$Runner = Join-Path $PSScriptRoot 'aws_runner.py'
$Hosts = Join-Path $PSScriptRoot 'hosts.json'
if (-not (Test-Path $Hosts)) { throw "Create aws/hosts.json from hosts.example.json first." }
python $Runner preflight --config $Hosts
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed' }
python $Runner run --config $Hosts --configs 2 3 --mixes A C --repeats 1 --warmup 300 --duration 300 --idle 60 --yes-reset-data
if ($LASTEXITCODE -ne 0) { throw 'AWS config run failed' }
Write-Host 'AWS benchmark complete. STOP/TERMINATE ALL FOUR EC2 INSTANCES to avoid charges.'
