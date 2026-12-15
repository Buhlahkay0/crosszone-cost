# From PowerShell, after filling aws/hosts.json and creating four EC2 instances.
# First setup (Docker installed / scripts copied), then verify AZ mapping,
# run a 30-second benchmark for Config 2. THIS WILL RESET TEST DOCKER DB VOLUMES.
$ErrorActionPreference = 'Stop'
$Runner = Join-Path $PSScriptRoot 'aws_runner.py'
$Hosts = Join-Path $PSScriptRoot 'hosts.json'
if (-not (Test-Path $Hosts)) { throw "Create aws/hosts.json from hosts.example.json first." }
python $Runner setup --config $Hosts
if ($LASTEXITCODE -ne 0) { throw 'AWS setup failed' }
python $Runner preflight --config $Hosts
if ($LASTEXITCODE -ne 0) { throw 'AWS preflight failed' }
python $Runner run --config $Hosts --configs 2 --mixes A --repeats 1 --warmup 30 --duration 30 --idle 15 --yes-reset-data
if ($LASTEXITCODE -ne 0) { throw 'AWS smoke test failed' }
Write-Host 'Smoke test complete. EC2 INSTANCES ARE STILL RUNNING AND BILLABLE.'
