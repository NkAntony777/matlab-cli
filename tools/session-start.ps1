$env:PYTHONPATH = Split-Path $PSScriptRoot -Parent
python -m matlab_cli session start
