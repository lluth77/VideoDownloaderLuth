@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -U pyinstaller pywebview faster-whisper
python -m PyInstaller --noconfirm --clean --onefile --windowed --name VideoDownloader ^
  --collect-all faster_whisper --collect-all ctranslate2 --collect-all av --collect-all onnxruntime ^
  app.py
echo.
echo Готово: dist\VideoDownloader.exe
pause
