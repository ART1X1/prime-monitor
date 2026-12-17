# Мониторинг подписки ПРАЙМ

Учебный проект курса «Программирование на Python для бизнес-аналитики» (ВШБ НИУ ВШЭ, БАЦРФ, 2026/2027).

## Назначение проекта

Проект предназначен для мониторинга подписки ПРАЙМ. Реализованная инфраструктура позволяет задавать отчётные периоды, последовательно обрабатывать исторические даты, сохранять состояние запусков и контролировать ошибки.

## Установка

Необходимы Python 3.12 или новее, Git и uv. Команды ниже приведены для Windows PowerShell.

```powershell
git clone -b feature/project-docs https://github.com/ART1X1/prime-monitor.git
cd prime-monitor
uv sync
```

Для подключения к учебной базе PostgreSQL скопируйте `.env.example` в `.env` и укажите строку подключения, полученную от бота курса по команде `/db`:

```powershell
Copy-Item .env.example .env
```

Не публикуйте `.env`. Для текущих операций с локальным состоянием подключение к PostgreSQL не требуется.

## Запуск

Отчёт за день или неделю:

```powershell
uv run python project_cli.py report --date 2026-08-24 --period day
uv run python project_cli.py report --date 2026-08-24 --period week
```

Для дневного отчёта сравниваются два предшествующих дня, для недельного — две завершённые календарные недели.

Последовательная обработка исторических дат (одна необработанная дата за запуск):

```powershell
uv run python project_cli.py replay --start 2025-01-07 --end 2026-08-31
```

Обработка заданного диапазона:

```powershell
uv run python project_cli.py backfill --start 2025-01-07 --end 2025-01-10 --period day
```

Дашборд состояния обработки:

```powershell
uv run streamlit run dashboard.py
```

## Автоматический запуск в Windows

```powershell
Unblock-File -Path .\run_replay.ps1
Unblock-File -Path .\register_scheduler.ps1
.\register_scheduler.ps1
```

Задача PrimeMonitorReplay запускает replay ежедневно в 09:00 по локальному времени. Разрешена работа от аккумулятора, предусмотрен запуск пропущенной задачи при доступности компьютера и исключён параллельный запуск экземпляров задачи. Для выполнения требуется активный сеанс пользователя; выключенный компьютер задачу не выполнит.

Проверка:

```powershell
Start-ScheduledTask -TaskName "PrimeMonitorReplay"
Start-Sleep -Seconds 10
Get-ScheduledTaskInfo -TaskName "PrimeMonitorReplay"
Get-Content logs/prime-monitor.log -Tail 10
```

Удаление задачи при необходимости:

```powershell
Unregister-ScheduledTask -TaskName "PrimeMonitorReplay" -Confirm:$false
```

## Структура проекта

| Файл | Назначение |
|---|---|
| `project_cli.py` | Командный интерфейс report, replay, backfill |
| `report_periods.py` | Расчёт сравниваемых отчётных периодов |
| `project_state.py` | Локальное состояние обработки и история запусков в SQLite |
| `project_logging.py` | Журналирование событий |
| `dashboard.py` | Интерфейс мониторинга состояния |
| `run_replay.ps1` | Запуск replay из виртуального окружения |
| `register_scheduler.ps1` | Регистрация задачи Windows |
| `src/prime/config.py` | Подключение к учебной базе PostgreSQL |
| `src/prime/metrics.py` | Модуль бизнес-метрик |
| `tests/` | Автоматические тесты |
| `pyproject.toml`, `uv.lock` | Зависимости проекта |

Локальная база `data/monitoring.sqlite` и журнал `logs/prime-monitor.log` создаются при работе приложения и не публикуются в Git.

## Тестирование

```powershell
uv run python -m unittest discover -s tests -v
```

При проверке 16.12.2026 успешно прошли 18 тестов: 5 тестов CLI, 5 тестов состояния и 8 тестов отчётных периодов. Дополнительно проверен запуск replay через планировщик Windows с сохранением результата в SQLite.

## Текущее состояние

На текущем этапе CLI рассчитывает отчётные периоды и регистрирует обработку дат. Интеграция расчёта бизнес-метрик из PostgreSQL с CLI и итоговая проверка дашборда остаются отдельными задачами. Успешный статус запуска сам по себе не подтверждает расчёт бизнес-метрик.
