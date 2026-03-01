# CalDAV → Google Calendar Sync

Скрипт для односторонней синхронизации событий из CalDAV-календаря (DingTalk / iDing) в Google Calendar.

## Что делает

- Забирает события из CalDAV/iCal-подписки (DingTalk) по HTTP с Basic-авторизацией
- Фильтрует только события на ближайшие 7 дней
- Создаёт новые события в Google Calendar, обновляет изменённые и удаляет те, которых больше нет в источнике
- Хранит маппинг `CalDAV UID → Google Event ID` в локальном файле `sync_state.json`
- Поддерживает режим watch — повторяет синхронизацию с заданным интервалом

## Требования

- Python 3.10+
- Google Cloud проект с включённым Google Calendar API и OAuth 2.0 credentials (Desktop app)

## Установка

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Настройка

1. Скопируйте `.env.example` → `.env` и заполните:
   - `CALDAV_URL`, `CALDAV_USERNAME`, `CALDAV_PASSWORD` — данные CalDAV/iCal подписки
   - `GOOGLE_CALENDAR_ID` — ID Google-календаря (`primary` для основного)

2. Положите файл `credentials.json` (OAuth 2.0 Client ID, тип Desktop) в корень проекта. Получить его можно в [Google Cloud Console](https://console.cloud.google.com) → APIs & Services → Credentials.

3. При первом запуске откроется браузер для авторизации в Google. Токен сохранится в `token.json`.

## Использование

```bash
# Разовая синхронизация CalDAV → Google
python sync.py

# Watch-режим: синхронизация каждые 5 минут
python sync.py --watch

# Watch-режим с кастомным интервалом (60 секунд)
python sync.py --watch --interval 60
```

## Структура файлов

| Файл | Описание |
|---|---|
| `sync.py` | Основной скрипт синхронизации |
| `.env` | Конфигурация (не коммитить!) |
| `.env.example` | Шаблон конфигурации |
| `credentials.json` | OAuth 2.0 credentials от Google (не коммитить!) |
| `token.json` | Сохранённый токен авторизации Google (не коммитить!) |
| `sync_state.json` | Маппинг CalDAV UID → Google Event ID (создаётся автоматически) |
| `requirements.txt` | Python-зависимости |
