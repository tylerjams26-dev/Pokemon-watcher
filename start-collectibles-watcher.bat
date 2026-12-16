@echo off
rem Starts the One Piece / Pop Mart / retiring LEGO watcher and opens new or restocked items in your browser.
cd /d "%~dp0"
set PYTHONUTF8=1
title Collectibles Watcher (One Piece, Pop Mart, LEGO)
where py >nul 2>nul && (py -3 collectibles_watcher.py --loop 120 --open) || (python collectibles_watcher.py --loop 120 --open)
pause
