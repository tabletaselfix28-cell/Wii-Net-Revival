@echo off
title Wii FlashCade
cd /d "%~dp0"
pip install -q pillow
python servidor.py
pause
