@echo off
rem ctrip-train-grab launcher (Windows cmd / PowerShell)
rem   run.cmd G7209 2026-12-15                 <- dry run
rem   run.cmd G7209 2026-12-15 --confirm       <- real purchase
python "%~dp0grab.py" %*
