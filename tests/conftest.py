import os
import sys

from cryptography.fernet import Fernet

# settings.py требует эти переменные при импорте; .env их не перезапишет
os.environ.setdefault("SPREADSHEET_ID", "test-spreadsheet")
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
