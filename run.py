import subprocess
import sys
from pathlib import Path


def install_requirements() -> None:
    requirements = Path(__file__).with_name("requirements.txt")
    if not requirements.exists():
        raise SystemExit("❌ requirements.txt not found.")

    print("📦 Installing dependencies from requirements.txt...")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", str(requirements)]
    )


def run_bot() -> None:
    promoter = Path(__file__).with_name("promoter.py")
    if not promoter.exists():
        raise SystemExit("❌ promoter.py not found.")

    print("🚀 Starting Promoter Telegram bot...")
    subprocess.check_call([sys.executable, str(promoter)])


if __name__ == "__main__":
    install_requirements()
    run_bot()
