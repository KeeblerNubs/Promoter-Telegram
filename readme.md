README.md
# 🎬 Promoter

A Telegram bot that helps you broadcast promotional messages to chats organized in folders. Perfect for channel owners, marketers, and anyone who needs to share content across multiple chats efficiently.

---

## ✨ Features

- **New Promo**: Compose or paste a promo message directly to the bot
- **Use Last Saved**: Quickly reuse the most recent message from your Saved Messages
- **Folder Broadcasting**: Send promos to all chats within a Telegram folder
- **Progress Tracking**: Real-time animated progress during broadcasts
- **Flood Wait Handling**: Automatic delays to prevent Telegram rate limits
- **Media Support**: Handles text, images, videos, and premium emoji entities

---

## 📋 Prerequisites

Before you begin, you'll need:

1. **Python 3.7+** installed on your system
2. A **Telegram account**
3. A **Telegram Bot Token** from @BotFather

---

## 🚀 Setup Instructions

### Step 1: Install Dependencies

```bash
pip install telethon
Step 2: Get Telegram API Credentials
Go to https://my.telegram.org
Log in with your phone number
Click on "API development tools"
Create a new application (if you haven't already)
Copy your API ID and API Hash
Step 3: Generate Session String
Use the included gen_string.py script:

python gen_string.py
Enter your API ID and API Hash when prompted
Enter your phone number (with country code, e.g., +1234567890)
Enter the login code sent to your Telegram
Copy the generated Session String
Step 4: Create Your Bot
Open Telegram and search for @BotFather
Send /newbot and follow the prompts
Copy the Bot Token provided
Step 5: Configure pb.py
Open pb.py and edit the configuration section at the top:

BOT_TOKEN = "YOUR_BOT_TOKEN_HERE"
USER_API_ID = 12345678  # Your API ID (integer, no quotes)
USER_API_HASH = "your_api_hash_here"
USER_SESSION_STRING = "your_session_string_here"
💡 Optional: You can also set these as environment variables:

export BOT_TOKEN="your_token"
export USER_API_ID="12345678"
export USER_API_HASH="your_hash"
export USER_SESSION_STRING="your_string"
Step 6: Create Chat Folders
The bot broadcasts to Telegram Chat Folders. Make sure you've created folders in your Telegram app:

Open Telegram → Settings → Chat Folders
Create a new folder (e.g., "Broadcast List")
Add the chats you want to receive promos
▶️ Running the Bot
python pb.py
You should see:

Starting user client...
Starting bot client...
🎬 PromoCourier is READY!
📖 Bot Commands
Command	Description
/start	Open the main menu
/setpromo	Load the last message from Saved Messages as your promo
/testpromo	Send the current promo to your Saved Messages (for testing)
/send <folder>	Send promo to all chats in a specific folder
🎯 How to Use
Start the bot and tap /start
Choose an option:
✨ New Promo: Send your promo message to the bot (text, image, video, etc.)
🔄 Use Last Saved: Loads the most recent message from your Saved Messages
Tap "📤 Choose Folder and Send"
Select a folder from the list
Watch the progress as your promo is broadcast to all chats in that folder!
⚠️ Important Notes
Rate Limits: The bot includes built-in delays to avoid Telegram flood waits. Don't modify these unless you know what you're doing.
Session Security: Your session string gives full access to your Telegram account. Never share it publicly!
Folder Required: You must create chat folders in Telegram first. The bot cannot create folders for you.
Saved Messages: The "Use Last Saved" option requires you to forward a message to your Saved Messages first.
🛠️ Troubleshooting
Issue	Solution
No folders found	Create chat folders in Telegram Settings → Chat Folders
Saved Messages is empty	Forward a promo message to Saved Messages first
Flood wait	The bot handles this automatically. Just wait for it to resume.
Session expired	Regenerate your session string using gen_string.py
Bot not responding	Check if the bot token is correct and the bot is running
📁 File Structure
promocourier/
├── pb.py              # Main bot script
├── gen_string.py      # Session string generator
├── requirements.txt   # Python dependencies (optional)
└── README.md          # This file
📄 License
This project is provided as-is for personal use. Use responsibly and respect Telegram's Terms of Service.

🙏 Credits
Built with Telethon – A powerful Python Telegram client library.

Happy Broadcasting! 🚀