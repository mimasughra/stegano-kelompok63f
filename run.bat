@echo off
echo Memasang kebutuhan (hanya lama saat pertama kali)...
pip install -r requirements.txt
echo.
echo Website berjalan di http://127.0.0.1:5000
echo Tekan Ctrl+C untuk menghentikan.
echo.
python api\index.py
pause
