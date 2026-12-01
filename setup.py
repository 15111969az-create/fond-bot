import os
print("\n--- НАСТРОЙКА БОТА ---")
print("Вставляйте ключи и нажимайте Enter.\n")

token = input("1. Вставьте токен от BotFather (цифры:буквы): ")
groq = input("2. Вставьте ключ Groq (начинается на gsk_): ")
orouter = input("3. Вставьте ключ OpenRouter (начинается на sk-or). Если нет - просто нажмите Enter: ")

content = f"""BOT_TOKEN={token}
ADMIN_ID=7860236938
PUBLIC_CHANNEL=@fond_krym
PRIVATE_CHANNEL_ID=-1004460485332
PRIMARY_API_KEY={groq}
PRIMARY_BASE_URL=https://api.groq.com/openai/v1
PRIMARY_MODEL=llama-3.3-70b-versatile

FALLBACK_API_KEY={orouter}
FALLBACK_BASE_URL=https://openrouter.ai/api/v1
FALLBACK_MODEL=openai/gpt-4o-mini
"""

with open(".env", "w") as f:
    f.write(content)

print("\n✅ Файл .env успешно создан! Ошибок нет. Теперь запускайте: python -u bot.py")
