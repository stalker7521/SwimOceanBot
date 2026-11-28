from io import BytesIO
from tempfile import TemporaryDirectory
from pathlib import Path
import pandas as pd

from datetime import datetime
from telebot.types import ReactionTypeEmoji
from oauth2client.service_account import ServiceAccountCredentials
from dotenv import load_dotenv  # для локальной работы env var
import os, json, gspread, threading, time, logging, db, html, sys, base64

# Принудительная настройка логирования для PyCharm и сервера
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    stream=sys.stdout,  # Выводим в стандартный поток
    force=True  # принудительно перезаписываем настройки логгирования telebot/matplotlib с целью показа
    # логгов в локальной консоли
)

import telebot, matplotlib
import matplotlib.pyplot as plt

matplotlib.use('Agg')  # ДЛЯ СЕРВЕРА
from constants import START_TEXT, HELP_TEXT, LOCAL_TZ

from map_generator import MapBuildError, RouteFinishedError, generate_map_png
from notifications import WeeklyNotifier
from settings import (
    TOKEN, SPREADSHEET_ID, WORKSHEET_NAME, LOCATIONS_SHEET_NAME, SCOPE, START_DATE,
    encrypt_data, decrypt_data, DATA_DIR, ADMIN_IDS
)

load_dotenv()  # для локальной работы env var
db.init_db()  # инициализируем локальную БД
# -----------------------------------------------------------------------
# Определяем const для backup
BACKUP_INTERVAL_DAYS = 1
BACKUP_RETENTION_DAYS = 14
user_column_map = {}

# Время (Unix), начиная с которого все сообщения должны отслеживаться базой SQLite
LEDGER_START_TIMESTAMP = int(datetime(2026, 7, 1, tzinfo=LOCAL_TZ).timestamp())


def create_backup():
    """Функция скачивает таблицу и сохраняет в /data"""
    max_retries = 3  # Количество попыток
    for attempt in range(max_retries):
        try:
            cur_date = datetime.now().strftime('%H:%M:%S')
            print(
                f"[{datetime.now().strftime('%H:%M:%S')}] Начинаю создание бэкапа (Попытка {attempt + 1}/{max_retries})...")
            df_meters = get_df_from_google_sheet(WORKSHEET_NAME)
            df_users = get_df_from_google_sheet("UsersDB")
            # Формируем имя файла с текущей датой
            date_str = datetime.now().strftime("%H-%M_%d-%m-%Y")
            file_name = f"swimocean_backup_{date_str}.xlsx"
            file_path = os.path.join(DATA_DIR, file_name)

            # Сохраняем в Excel
            with pd.ExcelWriter(file_path, engine='openpyxl') as writer:
                df_meters.to_excel(writer, sheet_name='Метры', index=False)
                df_users.to_excel(writer, sheet_name='UsersDB', index=False)
            print(f"Бэкап успешно сохранен: {file_path}")
            return
        except Exception as e:
            print(f"Ошибка при создании бэкапа: {e}")
            if attempt < max_retries - 1:
                print("Жду 10 секунд перед следующей попыткой...")
                time.sleep(10)  # Ждем перед новой попыткой
            else:
                print("Не удалось создать бэкап после всех попыток. Следующий бэкап по расписанию.")


def cleanup_old_backups():
    """Удаляет бэкапы, которые старше BACKUP_RETENTION_DAYS"""
    try:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Проверка старых бэкапов...")
        current_time = time.time()
        # Вычисляем временную отсечку
        cutoff_time = current_time - (BACKUP_RETENTION_DAYS * 24 * 60 * 60)
        deleted_count = 0
        for filename in os.listdir(DATA_DIR):
            if filename.startswith("swimocean_backup_") and filename.endswith(".xlsx"):
                file_path = os.path.join(DATA_DIR, filename)

                # Проверяем время изменения файла
                if os.path.isfile(file_path):
                    file_mtime = os.path.getmtime(file_path)
                    if file_mtime < cutoff_time:
                        os.remove(file_path)
                        print(f"Удален старый бэкап: {filename}")
                        deleted_count += 1

        if deleted_count == 0:
            print("Старых бэкапов для удаления не найдено.")

    except Exception as e:
        print(f"Ошибка при очистке бэкапов: {e}")


def maintenance_job():
    """Фоновый процесс работы с backup"""
    print("Ожидание инициализации сети Amvera(15 секунд)")
    time.sleep(15)  # даем сети время на подключение при старте сервера
    while True:
        create_backup()

        cleanup_old_backups()

        time.sleep(BACKUP_INTERVAL_DAYS * 24 * 60 * 60)


def process_sync_queue():
    """Фоновая отправка накопившихся записей в Google Таблицу"""
    pending_items = db.get_pending_syncs()
    if not pending_items:
        return

    logging.info(f" В очереди синхронизации найдено {len(pending_items)} записей. Начинаю отправку в Google...")
    for item in pending_items:
        queue_id, msg_id, chat_id, user_key, date_str, delta = item

        with google_lock:
            try:
                _apply_sheet_delta(user_key, date_str, delta)
                # Успешно отправлено -> помечаем в SQLite
                db.mark_as_synced(queue_id)
                logging.info(f" Очередь [ID {queue_id}]: успешно синхронизировано {delta}м для {user_key}")
                time.sleep(1)  # Пауза между запросами для мягкой нагрузки на API

            except Exception as e:
                logging.error(
                    f"⚠️ Очередь [ID {queue_id}] не смогла синхронизироваться (Google все еще недоступен): {e}")
                # Если Google все еще недоступен, прерываем цикл до следующей минуты
                break


def queue_worker_job():
    """Поток, который каждую минуту проверяет наличие оффлайн-записей"""
    time.sleep(20)  # Ждем старта сети
    while True:
        try:
            process_sync_queue()
        except Exception as e:
            logging.error(f"Ошибка в queue_worker: {e}")
        time.sleep(60)  # Проверка раз в минуту


# -----------------------------------------------------------------------
# Инициализация бота
if TOKEN is None:
    raise ValueError("Ошибка: Переменная окружения TOKEN не установлена!")
bot = telebot.TeleBot(TOKEN)

# Светофор для защиты от конфликта потоков при работе с Google
google_lock = threading.Lock()
# Один Chromium за раз: параллельные /map съедают RAM
chromium_lock = threading.Lock()


# Функция для подключения к Google Sheets
def get_gsheet_client():
    cred_str_b64 = os.environ.get('CREDS')
    if not cred_str_b64:
        raise ValueError("Переменная окружения CREDS не найдена!")

    try:
        # Декодируем из Base64 в обычную строку с кавычками
        cred_str = base64.b64decode(cred_str_b64).decode('utf-8')
        creds_dict = json.loads(cred_str)
    except Exception as e:
        raise ValueError(f"Ошибка декодирования CREDS: {e}")

    creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, SCOPE)
    client = gspread.authorize(creds)
    return client


def load_users_from_sheet(max_retries=3):
    global user_column_map
    for attempt in range(max_retries):
        with google_lock:
            try:
                client = get_gsheet_client()
                sheet = client.open_by_key(SPREADSHEET_ID).worksheet("UsersDB")
                records = sheet.get_all_records()  # Получаем список словарей

                new_map = {}
                for row in records:
                    enc_tg_id = str(row.get('Telegram_ID', ''))
                    enc_name = str(row.get('Full_Name', ''))

                    if enc_tg_id and enc_name:
                        tg_id = decrypt_data(enc_tg_id)
                        name = decrypt_data(enc_name)
                        if tg_id != "DECRYPTION_ERROR":
                            new_map[tg_id] = name

                user_column_map = new_map
                print(f" База пользователей загружена и расшифрована. Пользователей: {len(user_column_map)}")
                return
            except Exception as e:
                print(f" Ошибка загрузки базы пользователей (попытка {attempt + 1}/{max_retries}): {e}")
        if attempt < max_retries - 1:
            time.sleep(10)  # ждём вне google_lock, чтобы не блокировать остальные запросы к таблице


def get_df_from_google_sheet(sheet_name):
    # доступ к таблице через семафор для защиты от deadlock
    with google_lock:
        client = get_gsheet_client()
        sheet = client.open_by_key(SPREADSHEET_ID).worksheet(sheet_name)
        data = sheet.get_all_values()
        df = pd.DataFrame(data, columns=data[0])[1:]
        return df


def get_statistics_for_period(start_date: str, end_date: str):
    """
    Возвращает статистики за выбранный период
    """
    df = get_df_from_google_sheet(WORKSHEET_NAME)
    df['Date'] = pd.to_datetime(df['Date'], dayfirst=True)
    df = df.set_index('Date')

    for col in df.columns:
        df[col] = df[col].replace('', 0)
        df[col] = df[col].fillna(0)
        df[col] = df[col].astype(float)

    df = df.reset_index()
    start_date = pd.to_datetime(start_date, dayfirst=True)
    end_date = pd.to_datetime(end_date, dayfirst=True)
    period_df = df[df['Date'].between(start_date, end_date)]
    period_df = period_df.set_index('Date')
    period_df = period_df.drop(['Day_distance', 'Cumulative_sum'], axis=1)
    return period_df


def get_sum_for_period(df):
    sum_df = df.sum().to_frame().reset_index()
    sum_df = sum_df.rename(columns={0: 'sum', 'index': 'people'})
    sum_df = sum_df.sort_values(by='sum', ascending=False)
    sum_df = sum_df[sum_df['sum'] > 0]

    min_date = df.index.min().strftime("%d.%m.%Y")
    max_date = df.index.max().strftime("%d.%m.%Y")

    sum_df = sum_df[sum_df['sum'] > 0]
    fig, ax = plt.subplots(figsize=(12, 6))
    fig.subplots_adjust()
    bar_container = ax.bar(x=sum_df['people'],
                           height=sum_df['sum'],
                           width=0.6,
                           color='green'
                           )
    ax.bar_label(bar_container)
    ax.set(ylabel='Метраж',
           title=f'Метры за период {min_date} - {max_date}'
           )
    ax.tick_params(axis='x', labelrotation=90)

    tmp_dir = TemporaryDirectory()
    tmp_dir_path = Path(tmp_dir.name)
    img_path = tmp_dir_path / 'sum.png'
    fig.savefig(img_path, bbox_inches='tight')

    with open(img_path, 'rb') as file:
        img_data = file.read()

    # Создаем BytesIO объект
    img = BytesIO(img_data)
    tmp_dir.cleanup()
    return img


def _apply_sheet_delta(user_key: str, date_str: str, delta: int) -> int:
    """
    Атомарная операция: находит ячейку пользователя за дату,
    прибавляет delta и возвращает новое значение.
    Вызывает исключения при ошибках API для обработки на верхнем уровне.
    """

    # вытаскиваем из словаря Имя пользователя по его tg-id
    full_name = user_column_map.get(user_key)
    if not full_name:
        raise ValueError(f"Пользователь с ключом {user_key} не найден в базе!")

    client = get_gsheet_client()
    sheet = client.open_by_key(SPREADSHEET_ID).worksheet(WORKSHEET_NAME)

    # Ищем строку с указанной датой
    dates = sheet.col_values(1)  # Получаем все даты из столбца A (он с датами)
    col_names = sheet.row_values(1)  # список всех имен пользователей

    if full_name not in col_names:
        raise ValueError(f"Пользователь {full_name} отсутствует в шапке таблицы {WORKSHEET_NAME}!")

    col_index = col_names.index(full_name) + 1
    row_num = dates.index(date_str) + 1  # +1 т.к. нумерация с 1

    # Читаем текущее значение ячейки
    current_val_str = sheet.cell(row_num, col_index).value

    # Превращаем в число
    try:
        current_val = int(current_val_str) if current_val_str else 0
    except ValueError:
        current_val = 0

    # Считаем новую сумму
    new_val = current_val + delta
    # добавляем в последнюю ячейку определенного столбца данные
    sheet.update_cell(row_num, col_index, new_val)
    logging.info(
        f"The cell has been updated: {current_val} -> {new_val} (Delta: {delta}) for user {full_name}")
    return new_val


# Функция для записи данных в Google Sheets с повторными попытками и очередью
def update_sheet_meters(delta, user_key, date, message_id=None, chat_id=None):
    """
    Прибавляет delta с механизмом Retry и сбросом в оффлайн-очередь при отказе.
    Возвращает словарь: {"status": "synced" | "queued" | "error", "total": int | None}
    """
    max_retries = 3
    last_error = None

    for attempt in range(max_retries):

        # доступ к таблице через семафор для защиты от deadlock
        with google_lock:

            try:
                new_total = _apply_sheet_delta(user_key, date, delta)
                return {"status": "synced", "total": new_total}

            except ValueError as ve:
                # Исключение возникает, если пользователя нет в таблице или проблема с его распознаванием по ключу
                logging.error(f"Ошибка валидации данных: {ve}")
                return {"status": "error", "total": None}

            except Exception as e:
                last_error = e
                logging.warning(f"⚠️ Попытка {attempt + 1}/{max_retries} обновить Google Таблицу не удалась: {e}")
                if attempt < max_retries - 1:
                    time.sleep(1.5 * (attempt + 1))  # Пауза: 1.5 сек, 3 сек

    # Если все 3 попытки провалились -> сохраняем в очередь SQLite
    logging.error(f"❌ Google API недоступен после {max_retries} попыток. Сохраняю в оффлайн-очередь: {last_error}")
    if message_id and chat_id:
        db.add_to_sync_queue(message_id, chat_id, user_key, date, delta)
        return {"status": "queued", "total": None}

    return {"status": "error", "total": None}


# Проверка есть ли ID пользователя в общей базе
def get_user_key(message):
    if message.from_user.id:
        user_id = str(message.from_user.id)
        if user_id in user_column_map.keys():
            return user_id
    if message.from_user.username:
        username = message.from_user.username
        if username in user_column_map.keys():
            return username
        return None
    else:
        user_frst_name = message.from_user.first_name
        if user_frst_name in user_column_map.keys():
            return user_frst_name
        else:
            return None


def get_today_local():
    """Сегодняшняя дата клуба (UTC+5), независимо от часового пояса сервера"""
    return datetime.now(LOCAL_TZ).date()


def get_message_date_str(message) -> str:
    """Дата отправки сообщения в формате ДД.ММ.ГГГГ по UTC+5, независимо от часового пояса сервера"""
    return datetime.fromtimestamp(message.date, LOCAL_TZ).strftime("%d.%m.%Y")


def is_date_valid(input_date_str):
    user_date = datetime.strptime(input_date_str, "%d.%m.%Y").date()
    return user_date <= get_today_local()


def plus_message_handling(message):
    return message.text.startswith('+')


def plus_data_message_handing(message):
    return (plus_message_handling(message) and
            message.text.split()[0][1:].isdigit() and
            len(message.text.split()) == 2)


# Объединенный обработчик для всех новых сообщений с плюсом
@bot.message_handler(func=lambda m: hasattr(m, 'text') and m.text and m.text.startswith('+'))
def handle_new_plus_message(message):
    try:
        number = 0
        date = ""

        # ==========================================
        # парсинг и проверка даты
        # ==========================================

        # Формат "+<метры> <дата>"
        if plus_data_message_handing(message):
            number = int(message.text.split()[0][1:])
            date = str(message.text.split()[1])

            is_valid = True
            try:
                is_valid = bool(datetime.strptime(date, "%d.%m.%Y"))
            except ValueError:
                is_valid = False

            if not (is_valid and is_date_valid(date)):
                bot.set_message_reaction(message.chat.id, message.id, [ReactionTypeEmoji("👎")])
                return bot.reply_to(message, 'Дата введена неверно, ознакомьтесь с инструкцией в /help')

        # Формат "+<метры>" (без даты)
        elif plus_message_handling(message) and message.text[1:].isdigit():
            number = int(message.text[1:])
            date = get_message_date_str(message)

        # Формат в корне не верен
        else:
            bot.set_message_reaction(message.chat.id, message.id, [ReactionTypeEmoji("👎")])
            return bot.reply_to(message, 'Команда введена неверно, инструкция в /help')

        # ==========================================
        # Проверка пользователя
        # ==========================================
        user_key = get_user_key(message)
        if not user_key:
            return bot.reply_to(message, "Вас нет в таблице. Обратитесь к администратору.")

        # ==========================================
        # Работа с БД и google Таблицей
        # ==========================================

        # Записываем новое сообщение в локальную базу
        db.save_message(message.message_id, message.chat.id, user_key, date, number)

        # Отправляем метры в Google Таблицу (передаем message_id и chat_id для очереди)
        result = update_sheet_meters(number, user_key, date, message.message_id, message.chat.id)

        # ==========================================
        # Обратная связь пользователю
        # ==========================================

        # Всегда ставим реакцию, так как локально запись уже сохранена (в функции update_sheet_meters)
        bot.set_message_reaction(message.chat.id, message.id, [ReactionTypeEmoji("✍")])

        if result.get("status") == "synced":
            workouts_count = db.get_workouts_count(user_key, date)
            # Если тренировок больше одной - пишем текст
            if workouts_count > 1:
                bot.reply_to(message, f'За день проплыто {result.get("total")} м.')
            logging.info(f'User {user_key} added {number}m for {date}. Total workouts today: {workouts_count}')

        elif result.get("status") == "queued":
            logging.info(f"Метры для {user_key} ({number}м) приняты в оффлайн-очередь.")

        else:
            bot.reply_to(message, "❌ Не удалось сохранить данные. Обратитесь к администратору.")

    except Exception as e:
        logging.error(f'Error handling new message: {e}')


# Обработчик отредактированных сообщений, содержащих записи в формате +<метры> [дата]
@bot.edited_message_handler(func=lambda m: hasattr(m, 'text') and m.text and m.text.startswith('+'))
def handle_edited_plus_message(message):
    try:
        logging.info(
            f'Processing edited message from user {message.from_user.id}: "{message.text}"'
        )
        new_number = 0
        date = ""

        # =======================================
        # Блок 1: парсинг и проверки формата и даты
        # =========================================

        # Формат "+<метры> <дата>"
        if plus_data_message_handing(message):
            new_number = int(message.text.split()[0][1:])
            date = str(message.text.split()[1])
            pattern_of_date = "%d.%m.%Y"
            is_valid = True
            try:
                is_valid = bool(datetime.strptime(date, pattern_of_date))
            except ValueError:
                is_valid = False
            if not (is_valid and is_date_valid(date)):
                bot.set_message_reaction(chat_id=message.chat.id,
                                         message_id=message.id,
                                         reaction=[ReactionTypeEmoji("👎")])
                bot.reply_to(message, 'Дата введена неверно, ознакомьтесь с инструкцией в /help')
                return  # прерываем функцию если дата имеет неверный формат

        # Формат "+<метры>" (без даты)
        elif plus_message_handling(message) and message.text[1:].isdigit():
            new_number = int(message.text[1:])
            # Дату берем так же, как при первоначальном сохранении
            date = get_message_date_str(message)

        # Формат сообщения в корне не верен
        else:
            bot.set_message_reaction(
                chat_id=message.chat.id,
                message_id=message.id,
                reaction=[ReactionTypeEmoji("👎")]
            )
            bot.reply_to(message, 'Команда введена неверно, ознакомьтесь с инструкцией в /help')
            return

        # ==========================================
        # БЛОК 2: проверка пользователя
        # ==========================================
        user_key = get_user_key(message)
        if not user_key:
            bot.reply_to(message, "Вас нет в таблице или вашего ID нет в общей базе. Обратитесь к администратору.")
            return

        # ==========================================
        # БЛОК 3: работа с БД
        # ==========================================

        # Достаем старое значение из нашей sqlite БД
        old_number = db.get_old_meters(message.message_id, message.chat.id)
        was_untracked = False
        if old_number is None:
            if message.date >= LEDGER_START_TIMESTAMP:
                old_number = 0
                was_untracked = True
            else:
                bot.reply_to(message,
                             "Не могу отредактировать это сообщение. Возможно, оно было написано до обновления бота. "
                             "Напишите новые метры отдельным сообщением.")
                return

        # Вычисляем разницу
        delta = new_number - old_number
        if delta == 0:
            # Цифры не поменялись
            return

        # Записываем новое значение в локальную БД
        db.save_message(message.message_id, message.chat.id, user_key, date, new_number)

        # Отправляем разницу и получаем словарь
        result = update_sheet_meters(delta, user_key, date, message.message_id, message.chat.id)
        if result.get("status") in ["synced", "queued"]:
            logging.info(f'User {user_key} edited record: {old_number} -> {new_number} (Delta: {delta})')
            bot.set_message_reaction(chat_id=message.chat.id,
                                     message_id=message.id, reaction=[ReactionTypeEmoji("✍")])

            if was_untracked:
                # Если сообщение раньше не было учтено (была опечатка вроде "+ 100")
                reply_text = f'Записано: {new_number} м.'
            else:
                reply_text = f'Отредактировано: {old_number} ➔ {new_number} м.'

            if result.get("status") == "synced":
                workouts_count = db.get_workouts_count(user_key, date)
                # Пишем текст только если тренировок > 1
                if workouts_count > 1:
                    reply_text += f'\nИтого за день: {result["total"]} м.'
            bot.reply_to(message, reply_text)
        else:
            bot.reply_to(message, "❌ Ошибка при сохранении изменений.")
    except Exception as e:
        logging.error(f'Error handling edited message: {e}')


# Обработчик команды /start
@bot.message_handler(commands=['start'])
def handle_start(message):
    bot.reply_to(message, START_TEXT)


# Обработчик команды /help
@bot.message_handler(commands=['help'])
def handle_help(message):
    bot.reply_to(message, HELP_TEXT)


def get_month_name_and_year(date) -> str:
    month_number = date.month
    year = str(date.year)[-2:]
    months = ['', 'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
              'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь']
    return months[month_number] + "'" + year


def centered(text, width) -> str:
    return f"{str(text):^{width}}"


def create_mobile_table(data, title):
    # Используем компактную горизонтальную таблицу
    lines = [title, ""]
    for row in data:
        month, volume, amount = row
        lst = [centered(month, 11), centered(volume, 8), centered(amount, 4)]
        line = " │ ".join(lst)
        lines.append(line)
        if row == data[0]:  # После заголовка
            lines.append("─" * (len(line) - 1))
    return f"<pre>{chr(10).join(lines)}</pre>"


# Персональная статистика
@bot.message_handler(commands=['stat_my'])
def handle_pstat(message):
    user_key = get_user_key(message)
    if user_key:
        user_name = user_column_map[user_key]
        start_date = pd.to_datetime(START_DATE, dayfirst=True)
        today = pd.to_datetime(get_today_local())

        period_df = get_statistics_for_period(start_date=start_date,
                                              end_date=today)

        sum_by_month = period_df[[user_name]].copy()
        sum_by_month = sum_by_month.groupby(pd.Grouper(freq='ME')).sum()
        sum_by_month = sum_by_month.astype(int)
        count_by_month = period_df[[user_name]].copy()
        count_by_month = count_by_month.replace(0, None).groupby(
            pd.Grouper(freq='ME')
        )
        count_by_month = count_by_month.count()

        merged_df = pd.merge(left=sum_by_month, right=count_by_month, on='Date')
        merged_df = merged_df.reset_index()
        merged_df['Date'] = merged_df['Date'].apply(
            lambda x: get_month_name_and_year(x)
        )

        data = [['Месяц', 'Объём, м', 'Кол-во']]
        data.extend(merged_df.values.tolist())

        # table = f"```\n{create_table(data, user_name)}\n```"
        result = create_mobile_table(data, user_name)
        bot.send_message(message.chat.id, result, parse_mode='HTML')
    else:
        msg = ("Вас нет в таблице или вашего ID нет в общей базе. "
               "Обратитесь к администратору бота")
        bot.reply_to(message, msg)


# Общая статистика
@bot.message_handler(commands=['stat_all'])
def handle_all_stat(message):
    today_date = get_today_local()
    start_date = pd.to_datetime(today_date.replace(day=1))
    today = pd.to_datetime(today_date)
    period_df = get_statistics_for_period(start_date=start_date,
                                          end_date=today)
    img = get_sum_for_period(period_df)
    bot.send_photo(chat_id=message.chat.id,
                   photo=img,
                   caption='Общая статистика за текущий месяц')


@bot.message_handler(commands=['map'])
def handle_map(message):
    status = bot.reply_to(message, "Рисую карту…")
    try:
        meters_df = get_df_from_google_sheet(WORKSHEET_NAME)
        locations_df = get_df_from_google_sheet(LOCATIONS_SHEET_NAME)
        with chromium_lock:
            img, caption = generate_map_png(meters_df, locations_df)
        bot.send_photo(chat_id=message.chat.id, photo=img, caption=caption)
    except RouteFinishedError:
        bot.reply_to(message, "Все отрезки маршрута уже проплыты.")
    except MapBuildError as e:
        logging.error(f"Ошибка построения карты: {e}")
        bot.reply_to(message, "Не удалось собрать карту: нет данных о метрах на сегодня.")
    except Exception as e:
        logging.error(f"Ошибка генерации карты: {e}")
        bot.reply_to(message, "Не удалось нарисовать карту. Попробуйте позже.")
    finally:
        try:
            bot.delete_message(message.chat.id, status.message_id)
        except Exception as e:
            logging.error(f"Не смог удалить статус /map: {e}")


# Запрос копии таблицы с метрами
@bot.message_handler(commands=['get_table'])
def handle_get_table(message):
    user_key = get_user_key(message)
    # Проверяем, есть ли пользователь в базе
    if not user_key:
        bot.reply_to(message, "У вас нет доступа к этой команде. Обратитесь к администратору.")
        return

    try:
        df = get_df_from_google_sheet(WORKSHEET_NAME)

        # Создаем Excel файл в оперативной памяти
        output = BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Метры')

        # Обязательно "перематываем" файл в начало перед отправкой
        output.seek(0)
        # Задаем имя файла, которое увидит пользователь в Telegram
        file_name = f"SwimOcean_Metres_{datetime.now().strftime('%d-%m-%Y')}.xlsx"
        output.name = file_name

        # Отправляем документ
        bot.send_document(message.chat.id, document=output, caption="")

    except Exception as e:
        print(f"Ошибка выгрузки: {e}")
        bot.reply_to(message, "❌ Произошла ошибка при формировании таблицы.")


@bot.message_handler(commands=['getid'])
def handle_getid(message):
    # Проверяем, есть ли ID написавшего в нашем списке админов
    if message.from_user.id not in ADMIN_IDS:
        return

    if not message.reply_to_message:
        # Отвечаем прямо в чат, если админ ошибся с форматом, и удаляем через 5 сек
        bot.reply_to(message, "❌ Команду /getid нужно вызывать ОТВЕТОМ на сообщение.")
        return
    target_user = message.reply_to_message.from_user

    if message.reply_to_message.sender_chat:
        bot.send_message(message.from_user.id, "❌ Это сообщение от имени канала/группы. ID скрыт.")
    else:
        # 1. Безопасно экранируем имена и ники (превращаем < в &lt; и т.д.)
        safe_first_name = html.escape(target_user.first_name or "")
        safe_last_name = html.escape(target_user.last_name or "")
        safe_username = html.escape(target_user.username or "Нет")

        # 2. Используем HTML теги (<b> для жирного, <code> для моноширинного)
        text = (f"👤 <b>Пользователь:</b> {safe_first_name} {safe_last_name}\n"
                f"🆔 <b>ID:</b> <code>{target_user.id}</code>\n"
                f"🔗 <b>Username:</b> @{safe_username}")

        bot.send_message(message.from_user.id, text, parse_mode="HTML")
    # Удаляем сообщение с командой /getid из общего чата
    try:
        bot.delete_message(message.chat.id, message.id)
    except Exception as e:
        logging.error(f"Не смог удалить команду /getid: {e}")


weekly_notifier = WeeklyNotifier(bot, get_df_from_google_sheet, get_statistics_for_period, chromium_lock)


def _run_digest_command(message, publish: bool):
    if message.from_user.id not in ADMIN_IDS:
        return
    command = "/digest_force" if publish else "/digest_preview"
    # chat_id и ID темы нужны для настройки NOTIFY_CHAT_ID и NOTIFY_THREAD_ID
    thread_id = message.message_thread_id if message.is_topic_message else None
    what = "пост о местности (статистика уйдёт по расписанию)" if publish else "уведомления"
    try:
        bot.send_message(
            message.from_user.id,
            f"{command}: готовлю {what}, генерация может занять несколько минут.\n"
            f"chat_id: {message.chat.id}, thread_id: {thread_id}",
        )
    except Exception as e:
        logging.error(f"Не смог написать админу {message.from_user.id}: {e}")
        return
    if message.chat.type != 'private':
        try:
            bot.delete_message(message.chat.id, message.id)
        except Exception as e:
            logging.error(f"Не смог удалить команду {command}: {e}")

    def worker():
        try:
            weekly_notifier.run_manual(message.from_user.id, publish=publish)
        except Exception as e:
            logging.error(f"Ошибка {command}: {e}")
            bot.send_message(message.from_user.id, f"{command} завершилась ошибкой: {e}")

    # LLM может отвечать минутами, поэтому не занимаем поток обработки сообщений
    threading.Thread(target=worker, daemon=True).start()


@bot.message_handler(commands=['digest_preview'])
def handle_digest_preview(message):
    _run_digest_command(message, publish=False)


@bot.message_handler(commands=['digest_force'])
def handle_digest_force(message):
    _run_digest_command(message, publish=True)


# Запуск бота
if __name__ == '__main__':
    print("Bot is starting...")

    # Фоновые потоки (синхронизация очереди) читают user_column_map, поэтому загружаем его первым
    load_users_from_sheet()

    # Поток бэкапов
    backup_thread = threading.Thread(target=maintenance_job, daemon=True)
    backup_thread.start()

    # Поток синхронизации очереди (Outbox Worker)
    sync_thread = threading.Thread(target=queue_worker_job, daemon=True)
    sync_thread.start()

    # Поток еженедельных уведомлений (статистика и пост о местности)
    digest_thread = threading.Thread(target=weekly_notifier.run_forever, daemon=True)
    digest_thread.start()

    # автоматический перезапуск бота при обрыве связи
    bot.infinity_polling(timeout=10, long_polling_timeout=5)
