
import os
import requests
import time

TOKEN = os.getenv("TELEGRAM_TOKEN")

def send_message(chat_id, text):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    requests.post(url, json={
        "chat_id": chat_id,
        "text": text
    })

def main():
    print("D1 H1 Pattern Scanner Started")

    url = f"https://api.telegram.org/bot{TOKEN}/getMe"
    response = requests.get(url)
    print(response.json())

if __name__ == "__main__":
    main()
