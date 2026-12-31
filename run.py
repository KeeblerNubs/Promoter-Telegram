import os
import subprocess
import sys
from pathlib import Path


def load_dotenv() -> None:
    dotenv_path = Path(__file__).with_name(".env")
    if not dotenv_path.exists():
        return

    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip().strip('"').strip("'")
        if key not in os.environ:
            os.environ[key] = value


def validate_required_env() -> None:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    accounts_json = os.getenv("USER_ACCOUNTS_JSON", "").strip()

    single_account_keys = ["USER_API_ID", "USER_API_HASH", "USER_SESSION_STRING"]
    single_account_ready = all(os.getenv(k, "").strip() for k in single_account_keys)
    numbered_account_keys = ["ACCOUNT_1_API_ID", "ACCOUNT_1_API_HASH", "ACCOUNT_1_SESSION"]
    numbered_account_ready = all(os.getenv(k, "").strip() for k in numbered_account_keys)
    account_config_ready = bool(accounts_json) or numbered_account_ready or single_account_ready

    if bot_token and account_config_ready:
        return

    lines = ["❌ Missing required configuration."]
    if not bot_token:
        lines.append("   - BOT_TOKEN is required.")
    if not account_config_ready:
        lines.append(
            "   - Provide ACCOUNT_1_*/ACCOUNT_2_*... (or USER_ACCOUNTS_JSON, or USER_API_ID/USER_API_HASH/USER_SESSION_STRING)."
        )
    lines.append("   - See .env.example and create .env in this folder first.")
    raise SystemExit("\n".join(lines))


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
    try:
        subprocess.check_call([sys.executable, str(promoter)])
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"❌ promoter.py exited with status {exc.returncode}.") from exc


if __name__ == "__main__":
    load_dotenv()
    validate_required_env()
    install_requirements()
    run_bot()
