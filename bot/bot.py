import os
import logging
import tomli
import tomli_w
import secrets
import docker
import signal
import time
from collections import defaultdict
from datetime import datetime, timedelta
from telebot import TeleBot

logging.basicConfig(level=logging.INFO)

# Чтение переменных окружения
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = [int(id.strip()) for id in os.getenv("ADMIN_IDS", "").split(",") if id.strip()]
SERVER_ADDRESS = os.getenv("PROXY_DOMAIN")          # адрес твоего сервера (например, mtp.ach-play.ru)
MASK_DOMAIN = os.getenv("MASK_DOMAIN", "www.google.com")  # домен для маскировки, по умолчанию google
CONFIG_PATH = os.getenv("TELEMT_CONFIG_PATH", "/telemt/telemt.toml")
CONTAINER_NAME = os.getenv("TELEMT_CONTAINER_NAME", "telemt")
RATE_LIMIT_MINUTES = int(os.getenv("RATE_LIMIT_MINUTES", 60))

if not all([BOT_TOKEN, SERVER_ADDRESS, MASK_DOMAIN]):
    raise ValueError("BOT_TOKEN, PROXY_DOMAIN and MASK_DOMAIN must be set")

bot = TeleBot(BOT_TOKEN)
docker_client = docker.from_env()

# Хранилище времени последнего запроса для каждого пользователя
last_request = defaultdict(lambda: datetime.min)

def generate_secret() -> str:
    """Генерирует 16 байт случайных данных в hex (32 символа)"""
    return secrets.token_hex(16)

def domain_to_hex(domain: str) -> str:
    """Кодирует домен в hex (без префикса 0x)"""
    return domain.encode('utf-8').hex()

def build_ee_secret(secret_hex: str, domain_hex: str) -> str:
    """Собирает полный секрет для режима Fake TLS: ee + ключ + домен в hex"""
    return "ee" + secret_hex + domain_hex

def add_user_to_config(secret: str):
    """
    Добавляет нового пользователя в TOML-конфиг Telemt.
    Возвращает имя пользователя (username), под которым он сохранён.
    """
    with open(CONFIG_PATH, "rb") as f:
        config = tomli.load(f)

    if "access" not in config:
        config["access"] = {}
    if "users" not in config["access"]:
        config["access"]["users"] = {}

    username = f"user_{secrets.token_hex(4)}"
    config["access"]["users"][username] = secret

    with open(CONFIG_PATH, "wb") as f:
        tomli_w.dump(config, f)

    return username

def reload_telemt():
    """Посылает сигнал SIGHUP контейнеру Telemt для перезагрузки конфига"""
    try:
        container = docker_client.containers.get(CONTAINER_NAME)
        container.kill(signal=signal.SIGHUP)
        logging.info("Sent SIGHUP to telemt")
        time.sleep(1)  # даём время на перезагрузку
        return True
    except Exception as e:
        logging.error(f"Failed to reload telemt: {e}")
        return False

def get_user_display(user):
    """Формирует читаемое описание пользователя (имя, юзернейм, ID)"""
    parts = []
    if user.first_name:
        parts.append(user.first_name)
    if user.last_name:
        parts.append(user.last_name)
    full_name = " ".join(parts) if parts else "No name"
    username = f"@{user.username}" if user.username else "no username"
    return f"{full_name} ({username}, ID: {user.id})"

def notify_admins(link: str, user_info: str):
    """Отправляет уведомление всем администраторам о новом пользователе"""
    if not ADMIN_IDS:
        return
    text = f"🔔 Новый запрос прокси\nПользователь: {user_info}\nСсылка: {link}"
    for admin_id in ADMIN_IDS:
        try:
            bot.send_message(admin_id, text)
        except Exception as e:
            logging.error(f"Failed to notify admin {admin_id}: {e}")

# --- Обработчики команд ---

@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    text = (
        "Привет! Я бот для получения ссылки на Telegram-прокси.\n"
        "Просто отправь команду /new, и я пришлю тебе персональную ссылку.\n"
        f"Ограничение: не чаще 1 раза в {RATE_LIMIT_MINUTES} минут."
    )
    bot.reply_to(message, text)

@bot.message_handler(commands=['new'])
def new_proxy(message):
    user_id = message.from_user.id
    now = datetime.now()

    # Проверка rate limit
    if now - last_request[user_id] < timedelta(minutes=RATE_LIMIT_MINUTES):
        remaining = timedelta(minutes=RATE_LIMIT_MINUTES) - (now - last_request[user_id])
        minutes = remaining.seconds // 60
        seconds = remaining.seconds % 60
        bot.reply_to(
            message,
            f"Слишком частые запросы. Попробуйте через {minutes} мин {seconds} сек."
        )
        return

    secret_hex = generate_secret()          # 32 hex символа
    try:
        username = add_user_to_config(secret_hex)
    except Exception as e:
        bot.reply_to(message, f"Ошибка при обновлении конфига: {e}")
        return

    if not reload_telemt():
        bot.reply_to(message, "Прокси настроен, но не удалось перезагрузить Telemt. Администратор уведомлён.")
        # всё равно продолжаем, возможно, перезагрузка не требуется, но предупредим

    # Формируем ссылку для режима Fake TLS (префикс ee + секрет + домен в hex)
    domain_hex = domain_to_hex(MASK_DOMAIN)               # кодируем маскировочный домен
    ee_secret = build_ee_secret(secret_hex, domain_hex)
    link = f"tg://proxy?server={SERVER_ADDRESS}&port=443&secret={ee_secret}"   # server = твой адрес

    bot.reply_to(message, f"Ваша новая ссылка на прокси:\n{link}")

    # Уведомляем администраторов
    user_info = get_user_display(message.from_user)
    notify_admins(link, user_info)

    # Обновляем время последнего запроса
    last_request[user_id] = now

# Команда для администратора (статистика)
@bot.message_handler(commands=['stats'])
def stats(message):
    if message.from_user.id not in ADMIN_IDS:
        return
    with open(CONFIG_PATH, "rb") as f:
        config = tomli.load(f)
    users = config.get("access", {}).get("users", {})
    bot.reply_to(message, f"Всего пользователей в конфиге: {len(users)}")

if __name__ == "__main__":
    logging.info("Bot started (public mode with admin notifications, Fake TLS ee‑links)")
    bot.infinity_polling()
